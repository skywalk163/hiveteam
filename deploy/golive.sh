#!/usr/bin/env bash
# 蜂巢（Hive）公开栈 · 一键上线 / 一键下线
#
# 把 D4（relay 全栈）+ D5（Caddy TLS 反代）+ P3（OPC 看板）的部署过程收敛成一条命令：
# 给定域名与 ACME 邮箱，脚本完成「前置校验 → 起三层 compose → 等 healthy →
# 验 _liveness / 证书 / NIP-11 / 看板 → 打印结果摘要」，任何一步失败立刻停并给回滚提示。
#
# 设计约束（与卡面 T-0675 一致）：
#   * 幂等：重复执行只做 `compose up -d`，不删卷、不 down -v；只有 --purge 才清数据；
#   * 不写凭据：口令一律来自 --env-file，脚本只读不落盘、不回显、不打印；
#   * 失败即停：每步有明确错误信息 + 回滚命令，不硬凑 PASS；
#   * 只动子域：域名由 --domain 决定，脚本不会去碰 quye.com 主域上的既有 nginx。
#
# 用法速查：
#   bash deploy/golive.sh --help
#   bash deploy/golive.sh --domain hiveteam.quye.com --email ops@quye.com --dry-run
#   sudo bash deploy/golive.sh --domain hiveteam.quye.com --email ops@quye.com
#   sudo bash deploy/golive.sh --down              # 停栈，保留卷（数据不丢）
#   sudo bash deploy/golive.sh --down --purge      # 连卷一起删（不可逆，需二次确认）
#
# 退出码：0 全绿；1 前置校验失败；2 参数/用法错误；3 起栈失败；4 健康等待超时；
#         5 验收失败（某项 PASS 不了）。

set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)

DOMAIN=""
ACME_EMAIL=""
ENV_FILE=""
DASHBOARD_DIR=""
API_UPSTREAM=""
EXPECT_IP=""
TIMEOUT=300
DRY_RUN=0
DO_DOWN=0
PURGE=0
SKIP_DNS=0
SKIP_DASHBOARD=0
WITH_API=0
SHOW_LOGS=0
ASSUME_YES=0

# 必填的环境变量（缺一个就起不来，早失败好过起一半）
REQUIRED_KEYS="BUZZ_DOMAIN RELAY_URL BUZZ_MEDIA_BASE_URL POSTGRES_PASSWORD REDIS_PASSWORD BUZZ_S3_ACCESS_KEY BUZZ_S3_SECRET_KEY"
DASHBOARD_API_PORT=8099

# ---------------------------------------------------------------- 输出原语 --
TS() { date -u +%H:%M:%S; }
log()  { printf '[golive %s] %s\n' "$(TS)" "$*"; }
step() { printf '\n[golive %s] === %s ===\n' "$(TS)" "$*"; }
ok()   { printf '[golive %s]   PASS  %s\n' "$(TS)" "$*"; }
warn() { printf '[golive %s]   WARN  %s\n' "$(TS)" "$*" >&2; }
fail() { printf '[golive %s]   FAIL  %s\n' "$(TS)" "$*" >&2; }

# die <退出码> <结论> [提示...]
die() {
    local code="$1"; shift
    local why="$1"; shift || true
    printf '\n[golive %s] ✗ 中止：%s\n' "$(TS)" "$why" >&2
    local hint
    for hint in "$@"; do printf '            → %s\n' "$hint" >&2; done
    if [ "$DO_DOWN" -eq 0 ]; then
        printf '            → 回滚（保留数据）：sudo bash %s --down\n' "$SCRIPT_DIR/golive.sh" >&2
    fi
    printf '            → 看日志：sudo bash %s --logs\n' "$SCRIPT_DIR/golive.sh" >&2
    exit "$code"
}

usage() {
    cat <<'USAGE'
蜂巢公开栈一键上线（golive.sh）

用法：
  bash deploy/golive.sh --domain <域名> --email <ACME邮箱> [选项]
  bash deploy/golive.sh --down [--purge]
  bash deploy/golive.sh --logs

必填：
  --domain <域名>        对外域名，形如 hiveteam.quye.com（只操作子域，不动主域）
  --email <邮箱>         ACME 账户邮箱（Let's Encrypt 到期通知；写在运行时环境，不入库）

选项：
  --env-file <路径>      环境文件，默认 deploy/.env；必须存在且权限 600（含口令）
  --dashboard-dir <路径> 看板静态目录，默认 <仓库>/web（挂进 Caddy 的 /srv/dashboard）
  --api-upstream <h:p>   看板 API 上游，默认 dashboard-api:8099（无则 /api/* 返回 502）
  --expect-ip <IP>       期望的 A 记录地址；不给则尝试自动探测本机公网 IP 后比对
  --timeout <秒>         等待 healthy 的上限，默认 300
  --skip-dns             跳过 DNS 比对（内网演练 / 域名尚未生效时）
  --skip-dashboard       跳过看板验收（看板卡未落地时）
  --with-dashboard-api   叠加 compose.dashboard.yml，把看板只读 API 也起起来
                         （默认只挂静态页；看板 API 的启动参数可用 .env 的
                          DASHBOARD_API_CMD 覆盖，见 docs/p3-部署运维.md）
  --dry-run              只做只读前置校验并打印将要执行的命令，不改任何东西
  --down                 停栈：docker compose down，保留命名卷（数据不丢）
  --purge                配合 --down 连卷一起删（不可逆，会再次要求确认）
  --logs                 打印各服务最近 80 行日志后退出
  -y, --yes              不交互（--purge 等破坏性动作仍需显式加 --purge）
  -h, --help             本帮助

流程（失败即停，每步给回滚提示）：
  1 前置校验：docker/compose 版本、env 文件权限与必填项、RELAY_URL 与域名逐字一致、
    A 记录、80/443 占用、镜像可拉
  2 起栈：compose.yml + compose.ecs.yml + compose.tls.yml（+ 有 dashboard_api.py 时加
    compose.dashboard.yml），up -d，不删卷
  3 等 healthy：relay / postgres / redis / minio / caddy（含看板 API）
  4 验收：本机与公网 _liveness、证书有效期、HTTP→HTTPS 跳转、NIP-11、看板页与 /api/summary
  5 摘要：逐项 PASS/WARN/FAIL，给出后续命令

幂等说明：
  重复执行安全 —— `up -d` 只重建变更的服务，命名卷（buzz-git-data / buzz-pg-data /
  buzz-redis-data / buzz-minio-data / buzz-caddy-data）全部保留；只有 --purge 才会删。

示例：
  # 首次上线（ECS 上，root 或 docker 组用户）
  sudo bash deploy/golive.sh --domain hiveteam.quye.com --email ops@quye.com

  # 改完 Caddyfile / .env 后重放（不丢数据）
  sudo bash deploy/golive.sh --domain hiveteam.quye.com --email ops@quye.com

  # 演练：只校验不落地
  bash deploy/golive.sh --domain hiveteam.quye.com --email ops@quye.com --dry-run
USAGE
}

# ---------------------------------------------------------------- 参数解析 --
need_value() {
    [ "$#" -ge 2 ] && [ -n "$2" ] || die 2 "参数 $1 缺少取值" "用 --help 看用法"
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --domain)        need_value "$@"; DOMAIN="$2"; shift 2 ;;
        --domain=*)      DOMAIN="${1#*=}"; shift ;;
        --email)         need_value "$@"; ACME_EMAIL="$2"; shift 2 ;;
        --email=*)       ACME_EMAIL="${1#*=}"; shift ;;
        --env-file)      need_value "$@"; ENV_FILE="$2"; shift 2 ;;
        --env-file=*)    ENV_FILE="${1#*=}"; shift ;;
        --dashboard-dir) need_value "$@"; DASHBOARD_DIR="$2"; shift 2 ;;
        --dashboard-dir=*) DASHBOARD_DIR="${1#*=}"; shift ;;
        --api-upstream)  need_value "$@"; API_UPSTREAM="$2"; shift 2 ;;
        --api-upstream=*) API_UPSTREAM="${1#*=}"; shift ;;
        --expect-ip)     need_value "$@"; EXPECT_IP="$2"; shift 2 ;;
        --expect-ip=*)   EXPECT_IP="${1#*=}"; shift ;;
        --timeout)       need_value "$@"; TIMEOUT="$2"; shift 2 ;;
        --timeout=*)     TIMEOUT="${1#*=}"; shift ;;
        --skip-dns)      SKIP_DNS=1; shift ;;
        --skip-dashboard) SKIP_DASHBOARD=1; shift ;;
        --with-dashboard-api) WITH_API=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        --down)          DO_DOWN=1; shift ;;
        --purge)         PURGE=1; shift ;;
        --logs)          SHOW_LOGS=1; shift ;;
        -y|--yes)        ASSUME_YES=1; shift ;;
        -h|--help)       usage; exit 0 ;;
        *)               printf '未知参数：%s\n\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

ENV_FILE=${ENV_FILE:-$SCRIPT_DIR/.env}
DASHBOARD_DIR=${DASHBOARD_DIR:-$REPO_ROOT/web}

# ---------------------------------------------------------------- compose ----
COMPOSE_FILES=(
    -f "$SCRIPT_DIR/compose.yml"
    -f "$SCRIPT_DIR/compose.ecs.yml"
    -f "$SCRIPT_DIR/compose.tls.yml"
)

dashboard_api_present() { [ -f "$REPO_ROOT/scripts/dashboard_api.py" ]; }

if [ "$WITH_API" -eq 1 ]; then
    if dashboard_api_present && [ -f "$SCRIPT_DIR/compose.dashboard.yml" ]; then
        COMPOSE_FILES+=(-f "$SCRIPT_DIR/compose.dashboard.yml")
    else
        printf '[golive]   WARN  --with-dashboard-api 指定了，但 scripts/dashboard_api.py ' >&2
        printf '或 deploy/compose.dashboard.yml 不存在，忽略该层\n' >&2
        WITH_API=0
    fi
fi

compose() {
    docker compose --project-name buzz-prod --env-file "$ENV_FILE" "${COMPOSE_FILES[@]}" "$@"
}

print_compose_cmd() {
    printf '  docker compose --project-name buzz-prod --env-file %s \\\n' "$ENV_FILE"
    local i=0
    while [ "$i" -lt "${#COMPOSE_FILES[@]}" ]; do
        printf '    %s %s \\\n' "${COMPOSE_FILES[$i]}" "${COMPOSE_FILES[$((i + 1))]}"
        i=$((i + 2))
    done
}

# ---------------------------------------------------------------- 环境文件 --
# 只解析 KEY=VALUE，绝不 source（env 文件里可能有 $ 与空格，source 会执行命令）
env_get() {
    local key="$1" line k v
    [ -f "$ENV_FILE" ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            ''|\#*) continue ;;
        esac
        k=${line%%=*}
        case "$k" in
            "$key") v=${line#*=}; v=${v%$'\r'}
                    v=${v%\"}; v=${v#\"}; v=${v%\'}; v=${v#\'}
                    printf '%s' "$v"; return 0 ;;
        esac
    done < "$ENV_FILE"
    return 1
}

env_has_placeholder() {
    local line
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            \#*|'') continue ;;
        esac
        case "${line#*=}" in
            *CHANGE_ME*) printf '%s\n' "${line%%=*}"; return 0 ;;
        esac
    done < "$ENV_FILE"
    return 1
}

check_env_perms() {
    local mode
    if mode=$(stat -c '%a' "$ENV_FILE" 2>/dev/null); then :; else
        mode=$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null || printf '600')
    fi
    case "$mode" in
        600|400) return 0 ;;
        *) die 1 "$ENV_FILE 权限为 $mode，里面有口令，必须是 600" \
               "chmod 600 $ENV_FILE 后重跑" ;;
    esac
}

# ---------------------------------------------------------------- 外部探测 --
have() { command -v "$1" >/dev/null 2>&1; }

http_code() {
    # http_code <url> [curl 额外参数...] —— 连接失败时 curl 自己会打印 000，不要重复拼
    local url="$1"; shift || true
    local out
    out=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" "$url" 2>/dev/null) || true
    [ -n "$out" ] || out=000
    printf '%s' "$out"
}

resolve_domain() {
    local d="$1"
    if have getent;      then getent hosts "$d" 2>/dev/null | awk 'NR==1{print $1}'; return 0; fi
    if have drill;       then drill +short "$d" A 2>/dev/null | awk 'NR==1{print $1}'; return 0; fi
    if have host;        then host -t A "$d" 2>/dev/null | awk '/has address/{print $4; exit}'; return 0; fi
    if have nslookup;    then nslookup "$d" 2>/dev/null | awk '/^Address: /{print $2; exit}'; return 0; fi
    return 0
}

public_ip() {
    local ip=""
    for u in https://api.ipify.org https://ifconfig.me/ip https://ip.sb; do
        ip=$(curl -s -m 6 "$u" 2>/dev/null | tr -d '[:space:]' || true)
        case "$ip" in
            ''|*[!0-9.abcdef:ABCDEF]*) ip="" ;;
            *) printf '%s' "$ip"; return 0 ;;
        esac
    done
    printf ''
}

port_busy() {
    local p="$1"
    if have ss; then
        ss -ltn 2>/dev/null | awk -v p=":$p" '$4 ~ p"$" {found=1} END{exit found?0:1}'
        return $?
    fi
    if have netstat; then
        netstat -ltn 2>/dev/null | awk -v p=".$p" '$4 ~ p"$" {found=1} END{exit found?0:1}'
        return $?
    fi
    return 1
}

our_container_running() {
    docker ps --filter 'label=com.docker.compose.project=buzz-prod' \
              --format '{{.Names}}' 2>/dev/null | grep -q .
}

# ---------------------------------------------------------------- 子命令 -----
do_logs() {
    have docker || die 2 "找不到 docker" "先装 Docker 26+ 与 Compose v2"
    log "各服务最近 80 行（relay / caddy / postgres / minio / dashboard-api）"
    compose logs --tail 80 --no-color 2>&1 || die 3 "docker compose logs 失败"
    exit 0
}

do_down() {
    have docker || die 2 "找不到 docker" "先装 Docker 26+ 与 Compose v2"
    [ -f "$ENV_FILE" ] || die 1 "找不到环境文件 $ENV_FILE" "用 --env-file 指定，或先 cp .env.example .env"
    if [ "$PURGE" -eq 1 ]; then
        if [ "$ASSUME_YES" -ne 1 ]; then
            printf '⚠ --purge 会删除全部命名卷（Postgres / Redis / MinIO / Caddy 证书），不可逆。\n'
            printf '  确认请输入 yes：'
            answer=""
            read -r answer || answer=""
            [ "$answer" = "yes" ] || die 2 "已取消（未输入 yes）"
        fi
        log "--purge：down -v（删卷，数据不可恢复）"
        compose down -v --remove-orphans || die 3 "docker compose down -v 失败"
    else
        log "--down：停栈并删除容器，命名卷保留（数据不丢）"
        compose down --remove-orphans || die 3 "docker compose down 失败"
    fi
    log "已下线。重新上线：bash $SCRIPT_DIR/golive.sh --domain <域名> --email <邮箱>"
    exit 0
}

# ---------------------------------------------------------------- 1 前置校验
preflight() {
    step "1/5 前置校验（只读，不改任何东西）"

    have docker || die 1 "找不到 docker 命令" "Ubuntu: apt install -y docker.io docker-compose-v2"
    docker info >/dev/null 2>&1 || die 1 "docker daemon 不可用（权限不足或未启动）" \
        "以 root / docker 组用户运行；或 systemctl start docker"

    local cv
    cv=$(docker compose version --short 2>/dev/null || true)
    [ -n "$cv" ] || die 1 "docker compose v2 不可用" "apt install docker-compose-v2（或 docker-compose-plugin）"
    cv=${cv#v}
    # !reset / !override 需要 Compose v2.24.4+
    if [ "$(printf '%s\n' 2.24.4 "$cv" | sort -V | head -1)" != "2.24.4" ]; then
        die 1 "Compose 版本 $cv 低于 2.24.4，compose.tls.yml 的 !reset 会失效（8443 仍暴露）" \
            "升级 compose 插件；或按 docs/p3-部署运维.md §坑5 手工摘掉 relay 的 8443 映射"
    fi
    ok "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null || printf '?') / compose $cv"

    [ -f "$ENV_FILE" ] || die 1 "找不到环境文件 $ENV_FILE" \
        "cp $SCRIPT_DIR/.env.example $SCRIPT_DIR/.env 后填口令（chmod 600）"
    check_env_perms
    ok "环境文件 $ENV_FILE（权限 600）"

    local key missing="" ph
    for key in $REQUIRED_KEYS; do
        [ -n "$(env_get "$key" || true)" ] || missing="$missing $key"
    done
    [ -z "$missing" ] || die 1 "环境文件缺必填项：$missing" \
        "对照 $SCRIPT_DIR/.env.example 补齐；口令用 openssl rand -hex 24 生成"
    if ph=$(env_has_placeholder); then
        die 1 "环境文件里还有未替换的占位值：$ph" \
            "把所有 CHANGE_ME_* 换成真实值（口令用 openssl rand -hex 24）"
    fi
    ok "必填项齐全，无 CHANGE_ME 残留"

    local env_domain env_relay env_media env_cors
    env_domain=$(env_get BUZZ_DOMAIN)
    env_relay=$(env_get RELAY_URL)
    env_media=$(env_get BUZZ_MEDIA_BASE_URL)
    env_cors=$(env_get BUZZ_CORS_ORIGINS || true)

    [ "$env_domain" = "$DOMAIN" ] || die 1 "参数 --domain=$DOMAIN 与 .env 的 BUZZ_DOMAIN=$env_domain 不一致" \
        "改 .env 的 BUZZ_DOMAIN，或按 .env 的值传 --domain（Caddy 站点按 BUZZ_DOMAIN 匹配）"
    ok "BUZZ_DOMAIN = $DOMAIN"

    # 这是 D7 复验踩过的真坑：relay 对 RELAY_URL 与 NIP-42 的 relay 标签做精确相等比较
    [ "$env_relay" = "wss://$DOMAIN" ] || die 1 "RELAY_URL=$env_relay，必须逐字等于 wss://$DOMAIN" \
        "relay 侧 RELAY_URL 与客户端 NIP-42 的 [\"relay\", …] 标签精确比较，差一个 scheme 就 relay_url_mismatch" \
        "改 .env：RELAY_URL=wss://$DOMAIN，然后重跑本脚本（会自动重建 relay）"
    ok "RELAY_URL = $env_relay（与 NIP-42 标签口径一致）"

    [ "$env_media" = "https://$DOMAIN/media" ] || warn "BUZZ_MEDIA_BASE_URL=$env_media（建议 https://$DOMAIN/media）"
    case "$env_cors" in
        *"https://$DOMAIN"*) ok "BUZZ_CORS_ORIGINS 含 https://$DOMAIN" ;;
        *) warn "BUZZ_CORS_ORIGINS=$env_cors 未含 https://$DOMAIN，看板同域不受影响，跨域客户端会被拒" ;;
    esac

    # DNS
    if [ "$SKIP_DNS" -eq 1 ]; then
        warn "已按 --skip-dns 跳过 A 记录比对"
    else
        local resolved want
        resolved=$(resolve_domain "$DOMAIN")
        if [ -z "$resolved" ]; then
            die 1 "$DOMAIN 解析不到 A 记录（DNS 未生效？）" \
                "到域名控制台加 A 记录指向本机公网 IP；内网演练可加 --skip-dns"
        fi
        want=${EXPECT_IP:-$(public_ip || true)}
        if [ -z "$want" ]; then
            warn "解析到 $resolved；但探测不到本机公网 IP，无法比对（可加 --expect-ip）"
        elif [ "$resolved" = "$want" ]; then
            ok "$DOMAIN → $resolved（与本机公网 IP 一致）"
        else
            die 1 "$DOMAIN 解析到 $resolved，本机公网 IP 是 $want —— 证书 HTTP-01 会失败" \
                "改 A 记录指向 $want（或等 DNS 生效，TTL 常见 600s）；演练可加 --skip-dns"
        fi
    fi

    # 80/443 占用：本栈自己的 caddy 在跑属正常
    local p busy=0
    for p in 80 443; do
        if port_busy "$p"; then
            busy=1
            if our_container_running; then
                warn "端口 $p 已被占用（本栈容器，重复执行属正常）"
            else
                die 1 "端口 $p 被别的进程占用" \
                    "ss -ltnp | grep :$p 看是谁；若是不相干的 nginx/官网，先改绑或停掉再上线"
            fi
        fi
    done
    [ "$busy" -eq 0 ] && ok "80 / 443 空闲"

    # 镜像可拉（只看本地有没有，不主动 pull；拉了太慢由 up 阶段做）
    local imgs
    imgs=$(compose config --images 2>/dev/null || true)
    if [ -n "$imgs" ]; then
        local miss="" img
        while IFS= read -r img; do
            [ -z "$img" ] && continue
            # 注意 < /dev/null：不重定向的话 docker 会把 while 的 stdin 吃掉，漏掉最后一行
            docker image inspect "$img" >/dev/null 2>&1 < /dev/null || miss="$miss $img"
        done <<< "$imgs"
        if [ -n "$miss" ]; then
            warn "以下镜像本地没有，up 阶段会拉取（国内可能很慢）："
            for img in $miss; do printf '            - %s\n' "$img" >&2; done
            warn "拉不动见 docs/p3-部署运维.md §坑1（podman save / scp / docker load 搬运）"
        else
            ok "compose 引用的镜像本地都在"
        fi
    fi

    if [ "$WITH_API" -eq 1 ]; then
        ok "看板 API：叠加 compose.dashboard.yml（upstream ${API_UPSTREAM:-dashboard-api:$DASHBOARD_API_PORT}）"
    elif dashboard_api_present; then
        warn "检测到 scripts/dashboard_api.py，但未加 --with-dashboard-api：本次只出静态页（/api/* = 502）"
    else
        warn "没有 scripts/dashboard_api.py，看板只出静态页（/api/* 会 502，属预期）"
    fi
    [ -d "$DASHBOARD_DIR" ] || warn "看板静态目录 $DASHBOARD_DIR 不存在，/dashboard 会 404（T-0672 落地后自动生效）"
}

# ---------------------------------------------------------------- 2 起栈 -----
stamp_dashboard() {
    # T-0807：构建戳由脚本注入，页面仍是单文件；commit 取当前 HEAD。
    local stamper="$REPO_ROOT/scripts/stamp_build.py" sha
    [ -f "$stamper" ] || { warn "没有 scripts/stamp_build.py，跳过构建戳（/api/version 会是 unknown）"; return 0; }
    sha=$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || true)
    if [ -z "$sha" ]; then
        warn "取不到 git HEAD，跳过构建戳（发布校验会因 unknown 判红）"
        return 0
    fi
    if python3 "$stamper" --commit "$sha"; then
        ok "看板已盖构建戳：${sha:0:12}（web/dashboard.html + web/build-info.json）"
    else
        die 3 "构建戳注入失败" "手工跑：python3 scripts/stamp_build.py --commit $sha"
    fi
}

release_gate() {
    # T-0807：reload 之后核对线上到底是不是这版；不一致直接非零退出。
    local verifier="$REPO_ROOT/scripts/release_verify.sh" sha
    [ -f "$verifier" ] || { warn "没有 scripts/release_verify.sh，跳过发布校验"; return 0; }
    sha=$(git -C "$REPO_ROOT" rev-parse --short=12 HEAD 2>/dev/null || true)
    if [ -z "$sha" ]; then
        warn "取不到 git HEAD，跳过发布校验"
        return 0
    fi
    if bash "$verifier" --base "https://$DOMAIN" --expect-commit "$sha"; then
        ok "发布校验通过：线上就是 $sha"
        return 0
    fi
    fail "发布校验未通过：期望 $sha，线上不是这一版（详见上面的 release_verify 输出）"
    return 1
}

bring_up() {
    step "2/5 起栈（幂等：up -d，不删卷）"
    local envs=(ACME_EMAIL="$ACME_EMAIL")
    envs+=(DASHBOARD_API_UPSTREAM="${API_UPSTREAM:-dashboard-api:$DASHBOARD_API_PORT}")
    envs+=(DASHBOARD_ROOT="$DASHBOARD_DIR")

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '  将执行（环境：ACME_EMAIL=<已设置> DASHBOARD_API_UPSTREAM=%s）：\n' \
               "${API_UPSTREAM:-dashboard-api:$DASHBOARD_API_PORT}"
        printf '    python3 scripts/stamp_build.py --commit <HEAD>   # 给看板盖构建戳（T-0807）\n'
        print_compose_cmd
        printf '    up -d --remove-orphans\n'
        return 0
    fi

    stamp_dashboard

    if ! env "${envs[@]}" compose up -d --remove-orphans; then
        die 3 "compose up 失败" \
            "先看日志：bash $SCRIPT_DIR/golive.sh --logs" \
            "常见原因：镜像拉不到（§坑1）、PG 版本太老（§坑2）、磁盘不足（§坑7）"
    fi
    ok "容器已启动（数据卷保留：buzz-git-data / buzz-pg-data / buzz-redis-data / buzz-minio-data / buzz-caddy-data）"
}

# ---------------------------------------------------------------- 3 等健康 ---
container_health() {
    # 输出 healthy / unhealthy / starting / exited / none
    local svc="$1" cid state health
    cid=$(compose ps -q "$svc" 2>/dev/null || true)
    [ -n "$cid" ] || { printf 'missing'; return 0; }
    state=$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || printf 'unknown')
    health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
             "$cid" 2>/dev/null || printf 'none')
    case "$state" in
        running)  printf '%s' "$health" ;;
        exited)   printf 'exited' ;;
        *)        printf '%s' "$state" ;;
    esac
}

wait_healthy() {
    step "3/5 等待 healthy（上限 ${TIMEOUT}s）"
    if [ "$DRY_RUN" -eq 1 ]; then
        printf '  将轮询：relay / postgres / redis / minio 达到 healthy，caddy 达到 running\n'
        return 0
    fi
    local services="relay postgres redis minio caddy"
    [ "$WITH_API" -eq 1 ] && services="$services dashboard-api"

    local waited=0 svc st pending
    while [ "$waited" -lt "$TIMEOUT" ]; do
        pending=""
        for svc in $services; do
            st=$(container_health "$svc")
            case "$svc:$st" in
                *:healthy|*:running|*:none) : ;;
                *) pending="$pending $svc($st)" ;;
            esac
        done
        if [ -z "$pending" ]; then
            ok "服务就绪：$services"
            return 0
        fi
        sleep 5
        waited=$((waited + 5))
        [ $((waited % 30)) -eq 0 ] && log "等待中 ${waited}s：$pending"
    done
    local detail="" s
    for s in $services; do detail="$detail $s=$(container_health "$s")"; done
    die 4 "等待 healthy 超时（${TIMEOUT}s）：$pending" \
        "当前状态：$detail" \
        "看日志：bash $SCRIPT_DIR/golive.sh --logs" \
        "常见原因：PG 迁移失败（§坑2）、relay 起不来因为 RELAY_URL/口令不对、磁盘满"
}

# ---------------------------------------------------------------- 4 验收 -----
check_liveness() {
    local base="$1" label="$2" extra="${3:-}"
    local code
    if [ -n "$extra" ]; then
        code=$(http_code "$base/_liveness" $extra)
    else
        code=$(http_code "$base/_liveness")
    fi
    if [ "$code" = "200" ]; then ok "$label /_liveness = 200"; return 0; fi
    fail "$label /_liveness = $code（期望 200）"
    return 1
}

check_cert() {
    local domain="$1"
    command -v openssl >/dev/null 2>&1 || { warn "没有 openssl，跳过证书检查"; return 0; }
    local out not_after subject
    out=$(printf '' | openssl s_client -connect "127.0.0.1:443" -servername "$domain" -showcerts 2>/dev/null \
          | openssl x509 -noout -subject -enddate 2>/dev/null || true)
    if [ -z "$out" ]; then
        fail "TLS 握手失败（127.0.0.1:443，SNI=$domain）"
        return 1
    fi
    subject=$(printf '%s\n' "$out" | sed -n 's/^subject=//p')
    not_after=$(printf '%s\n' "$out" | sed -n 's/^notAfter=//p')
    case "$subject" in
        *"$domain"*) ok "证书 subject 含 $domain，到期 $not_after" ;;
        *) fail "证书 subject=$subject 不匹配 $domain"; return 1 ;;
    esac
    if printf '' | openssl s_client -connect "127.0.0.1:443" -servername "$domain" 2>/dev/null \
         | openssl x509 -noout -checkend 1209600 >/dev/null 2>&1; then
        ok "证书 14 天内不会过期"
    else
        fail "证书将在 14 天内过期（续期失败？）"
        return 1
    fi
}

check_nip11() {
    local domain="$1" body
    body=$(curl -s -m 15 -H 'Accept: application/nostr+json' "https://$domain/" 2>/dev/null || true)
    case "$body" in
        '{"'*|'{'*) : ;;
        *) fail "NIP-11 文档不是 JSON（前 40 字节：$(printf '%s' "$body" | cut -c1-40)）"; return 1 ;;
    esac
    case "$body" in
        *'"name"'*) ok "NIP-11 文档可解析（含 name 字段）" ;;
        *) fail "NIP-11 文档缺 name 字段"; return 1 ;;
    esac
    case "$body" in
        *"no community is configured"*)
            fail "relay 报 no community is configured —— Host 头没带域名"
            return 1 ;;
    esac
}

check_redirect() {
    local domain="$1" code
    code=$(http_code "http://$domain/" --max-time 10)
    case "$code" in
        301|308) ok "http:// → https:// 跳转（$code）" ;;
        000)     warn "80 端口不可达（安全组未放行？会影响 ACME 续期）" ;;
        *)       warn "http:// 返回 $code（期望 301/308；HTTP-01 续期可能失败）" ;;
    esac
}

check_dashboard() {
    local domain="$1" code api
    code=$(http_code "https://$domain/dashboard")
    case "$code" in
        200) ok "看板页 /dashboard = 200" ;;
        404) fail "看板页 /dashboard = 404（web/ 未挂载或缺 dashboard.html）"; return 1 ;;
        *)   fail "看板页 /dashboard = $code"; return 1 ;;
    esac
    api=$(http_code "https://$domain/api/summary")
    case "$api" in
        200) ok "看板 API /api/summary = 200" ;;
        502) warn "/api/summary = 502（看板 API 未起，属 T-0676/T-0677 范畴）" ;;
        *)   warn "/api/summary = $api" ;;
    esac
    return 0
}

verify_stack() {
    step "4/5 验收（失败即停）"
    local domain="$DOMAIN" failed=0

    if [ "$DRY_RUN" -eq 1 ]; then
        printf '  将验收：\n'
        printf '    - 本机 https://127.0.0.1 --resolve %s:443:127.0.0.1 /_liveness = 200\n' "$domain"
        printf '    - 公网 https://%s/_liveness = 200\n' "$domain"
        printf '    - 证书 subject 含 %s 且 14 天内不过期\n' "$domain"
        printf '    - http://%s/ 跳到 https（301/308）\n' "$domain"
        printf '    - NIP-11（Accept: application/nostr+json）是 JSON\n'
        [ "$SKIP_DASHBOARD" -eq 1 ] || printf '    - /dashboard = 200，/api/summary 200 或 502\n'
        return 0
    fi

    check_liveness "https://127.0.0.1" "本机（经 Caddy）" \
        "--resolve $domain:443:127.0.0.1 -k" || failed=1
    check_liveness "https://$domain" "公网" || failed=1
    check_cert "$domain" || failed=1
    check_redirect "$domain" || true
    check_nip11 "$domain" || failed=1
    if [ "$SKIP_DASHBOARD" -eq 0 ]; then
        check_dashboard "$domain" || failed=1
        if [ "$failed" -eq 0 ]; then
            release_gate || failed=1
        else
            warn "看板验收已失败，跳过发布校验（先修看板再看版本）"
        fi
    else
        warn "已按 --skip-dashboard 跳过看板验收与发布校验"
    fi

    # 明文 8443 不应对外（只有 WARN：安全组层面不归本脚本管）
    if [ "$(http_code "http://$domain:8443/_liveness" --max-time 5)" = "200" ]; then
        warn "对外 8443 仍可达 —— 安全组应关掉入站 8443（compose.tls.yml 已摘映射）"
    else
        ok "对外 8443 不可达（符合预期）"
    fi

    [ "$failed" -eq 0 ] || die 5 "验收未通过（见上面 FAIL 项）" \
        "逐项对照 docs/p3-部署运维.md §排查：证书 → §坑4；NIP-11 → §坑3；看板 → §坑6"
}

summary() {
    step "5/5 结果摘要"
    cat <<EOF
  域名            https://$DOMAIN
  ACME 邮箱       ${ACME_EMAIL:-<未设置>}
  环境文件        $ENV_FILE
  看板静态        $DASHBOARD_DIR → Caddy /srv/dashboard（/dashboard）
  看板 API        ${API_UPSTREAM:-dashboard-api:$DASHBOARD_API_PORT}（/api/*）
  容器            $( [ "$DRY_RUN" -eq 1 ] && printf '<dry-run 未启动>' || compose ps --status running --format '{{.Name}}' 2>/dev/null | tr '\n' ' ' )
  数据卷          buzz-git-data / buzz-pg-data / buzz-redis-data / buzz-minio-data / buzz-caddy-data（均保留）

  下一步：
    日常巡检   bash $SCRIPT_DIR/healthcheck.sh --domain $DOMAIN
    看全量日志 bash $SCRIPT_DIR/golive.sh --logs
    停栈       bash $SCRIPT_DIR/golive.sh --down
    重放       bash $SCRIPT_DIR/golive.sh --domain $DOMAIN --email $ACME_EMAIL
EOF
}

# ---------------------------------------------------------------- 主流程 -----
main() {
    [ "$SHOW_LOGS" -eq 1 ] && do_logs
    [ "$DO_DOWN" -eq 1 ] && do_down

    [ -n "$DOMAIN" ] || { printf '缺少 --domain <域名>\n\n' >&2; usage >&2; exit 2; }
    [ -n "$ACME_EMAIL" ] || { printf '缺少 --email <ACME 邮箱>\n\n' >&2; usage >&2; exit 2; }
    case "$ACME_EMAIL" in
        *@*.*) : ;;
        *) die 2 "--email '$ACME_EMAIL' 不像邮箱" "ACME 账户邮箱必须可收信，如 ops@quye.com" ;;
    esac
    case "$DOMAIN" in
        http*|*/*) die 2 "--domain 只写域名，不要 scheme 与路径（收到：$DOMAIN）" "例：--domain hiveteam.quye.com" ;;
    esac
    case "$TIMEOUT" in
        ''|*[!0-9]*) die 2 "--timeout 必须是整数秒（收到：$TIMEOUT）" ;;
    esac

    printf '蜂巢公开栈上线 · %s · %s%s\n' "$DOMAIN" "$(TS)" "$( [ "$DRY_RUN" -eq 1 ] && printf ' · DRY-RUN')"

    preflight
    bring_up
    wait_healthy
    verify_stack
    summary

    if [ "$DRY_RUN" -eq 1 ]; then
        log "DRY-RUN 完成：前置校验全过，未改任何东西。去掉 --dry-run 即真上线。"
    else
        log "上线完成：https://$DOMAIN（看板 https://$DOMAIN/dashboard）"
    fi
}

main "$@"
