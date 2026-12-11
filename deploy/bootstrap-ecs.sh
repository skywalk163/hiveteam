#!/usr/bin/env bash
# 蜂巢（Hive）ECS 落地单 · 一条命令把「仓库同步 + 前提校验 + golive + 验收」串起来
#
# 定位：golive.sh 负责「起栈」，本脚本负责「在人只能敲一条命令的场合把前提摆好」。
#   * 不改 golive.sh 的任何行为，只做：同步仓库 → 校验 .env/依赖/端口 → 调 golive.sh → 验收 → 留回滚点
#   * 幂等：重复执行只做 fetch + reset + compose up -d，不删卷
#   * 绝不伪造密钥：缺 RELAY_OWNER_PUBKEY / BUZZ_RELAY_PRIVATE_KEY 就停下报错，不生成身份钥
#   * 不打印任何口令：只报「有没有」，不回显值
#
# 用法（在 ECS 上，root 或 sudo）：
#   bash deploy/bootstrap-ecs.sh --domain hiveteam.quye.com --email ops@quye.com
#   bash deploy/bootstrap-ecs.sh --domain hiveteam.quye.com --email ops@quye.com --dry-run
#   bash deploy/bootstrap-ecs.sh --down                # 停栈（保留卷）
#   bash deploy/bootstrap-ecs.sh --rollback            # 回到上次执行前的 commit 并停栈
#   bash deploy/bootstrap-ecs.sh --rollback <sha>      # 回到指定 commit 并停栈
#
# 退出码：0 全绿；1 前提不满足；2 参数错误；3 同步失败；4 golive 失败；5 验收失败。

set -Eeuo pipefail

SELF_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SELF_DIR/.." && pwd)

DOMAIN=""
ACME_EMAIL=""
REF="main"
REMOTE="origin"
DIR=""
ENV_FILE=""
LOG_DIR="/var/log"
DRY_RUN=0
DO_DOWN=0
DO_ROLLBACK=0
ROLLBACK_SHA=""
SKIP_HEALTHCHECK=0
WITH_DASHBOARD_API=1

TS() { date -u +%H:%M:%S; }
log()  { printf '[bootstrap %s] %s\n' "$(TS)" "$*"; }
step() { printf '\n[bootstrap %s] === %s ===\n' "$(TS)" "$*"; }
ok()   { printf '[bootstrap %s]   PASS  %s\n' "$(TS)" "$*"; }
warn() { printf '[bootstrap %s]   WARN  %s\n' "$(TS)" "$*" >&2; }
fail() { printf '[bootstrap %s]   FAIL  %s\n' "$(TS)" "$*" >&2; }
die()  { local c="$1"; shift; fail "$*"; exit "$c"; }

usage() {
    sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --domain)        DOMAIN="${2:-}"; shift 2 ;;
        --email)         ACME_EMAIL="${2:-}"; shift 2 ;;
        --ref)           REF="${2:-}"; shift 2 ;;
        --remote)        REMOTE="${2:-}"; shift 2 ;;
        --dir)           DIR="${2:-}"; shift 2 ;;
        --env-file)      ENV_FILE="${2:-}"; shift 2 ;;
        --log-dir)       LOG_DIR="${2:-}"; shift 2 ;;
        --no-dashboard-api) WITH_DASHBOARD_API=0; shift ;;
        --skip-healthcheck) SKIP_HEALTHCHECK=1; shift ;;
        --dry-run)       DRY_RUN=1; shift ;;
        --down)          DO_DOWN=1; shift ;;
        --rollback)      DO_ROLLBACK=1; ROLLBACK_SHA="${2:-}"; [ "${2:-}" != "" ] && shift; shift ;;
        -h|--help)       usage 0 ;;
        *)               warn "未知参数：$1"; usage 2 ;;
    esac
done

DIR="${DIR:-$REPO_ROOT}"
STATE_FILE="$DIR/.bootstrap-state"

# ---------------------------------------------------------------- 前提校验 --
need_root() {
    if [ "$(id -u)" -ne 0 ]; then
        die 1 "需要 root（或用 sudo 执行）：当前 uid=$(id -u)"
    fi
}

have() { command -v "$1" >/dev/null 2>&1; }

check_tools() {
    local missing=()
    for t in git docker curl; do have "$t" || missing+=("$t"); done
    if [ ${#missing[@]} -gt 0 ]; then
        die 1 "缺命令：${missing[*]}（先 apt-get install -y ${missing[*]}）"
    fi
    docker compose version >/dev/null 2>&1 || die 1 "缺 docker compose v2（docker compose version 失败）"
    ok "工具齐全：git / docker / docker compose v2 / curl"
}

check_env_file() {
    local f="$1"
    [ -f "$f" ] || die 1 "缺环境文件：$f（首次部署先 cp deploy/.env.example $f 并填真实值；本脚本不生成身份密钥）"
    local k v missing=()
    for k in BUZZ_DOMAIN RELAY_URL BUZZ_MEDIA_BASE_URL POSTGRES_PASSWORD REDIS_PASSWORD \
             BUZZ_S3_ACCESS_KEY BUZZ_S3_SECRET_KEY RELAY_OWNER_PUBKEY BUZZ_RELAY_PRIVATE_KEY; do
        v=$(grep -E "^${k}=" "$f" | tail -n1 | cut -d= -f2- || true)
        if [ -z "$v" ] || printf '%s' "$v" | grep -q 'CHANGE_ME'; then
            missing+=("$k")
        fi
    done
    if [ ${#missing[@]} -gt 0 ]; then
        die 1 "环境文件 $f 里这些键还是空/占位：${missing[*]}"
    fi
    # 只在缺失时才提示，不回显口令
    ok "环境文件就绪：$f（键齐全，值未回显）"
    if [ -n "$DOMAIN" ]; then
        local d; d=$(grep -E '^BUZZ_DOMAIN=' "$f" | tail -n1 | cut -d= -f2-)
        if [ "$d" != "$DOMAIN" ]; then
            warn "BUZZ_DOMAIN=$d 与 --domain $DOMAIN 不一致；golive 以 .env 为准，请确认"
        fi
    fi
}

port_owners() {
    # 有 ss 用 ss，没有就用 /proc 粗判；只用于提示，不作为硬门禁（golive 自己会判）
    if have ss; then
        ss -lntp 2>/dev/null | awk '$4 ~ /:(80|443)$/ {print $4, $6}' || true
    fi
}

check_ports() {
    local owners; owners=$(port_owners)
    if [ -z "$owners" ]; then
        ok "80/443 当前无监听（或将由 Caddy 接管）"
        return
    fi
    if printf '%s' "$owners" | grep -q caddy; then
        ok "80/443 已由 caddy 监听（复用即可）"
    else
        warn "80/443 被非 caddy 进程占用，golive 可能失败："
        printf '%s\n' "$owners" >&2
        warn "处理：先停掉占用者（如 apt 装的 nginx：systemctl stop nginx）再重跑"
    fi
}

# ---------------------------------------------------------------- 仓库同步 --
sync_repo() {
    if [ ! -d "$DIR/.git" ]; then
        log "目标目录无 git 仓库，按 --dir 克隆：$DIR"
        [ "$DRY_RUN" -eq 1 ] && { ok "[dry-run] git clone --depth 1 -b $REF <repo> $DIR"; return; }
        mkdir -p "$(dirname "$DIR")"
        git clone --depth 1 -b "$REF" "$(git -C "$REPO_ROOT" remote get-url "$REMOTE" 2>/dev/null || echo "$REPO_ROOT")" "$DIR" \
            || die 3 "克隆失败：$DIR"
        return
    fi
    local before; before=$(git -C "$DIR" rev-parse HEAD)
    printf '%s\n' "$before" > "$STATE_FILE.prev"
    log "同步前 HEAD=$before"
    [ "$DRY_RUN" -eq 1 ] && { ok "[dry-run] git fetch $REMOTE && git reset --hard $REMOTE/$REF"; return; }
    git -C "$DIR" fetch --prune "$REMOTE" || die 3 "git fetch 失败（网络/凭据）"
    git -C "$DIR" reset --hard "$REMOTE/$REF" || die 3 "git reset 失败"
    ok "仓库已同步到 $REMOTE/$REF @ $(git -C "$DIR" rev-parse --short HEAD)"
}

# ---------------------------------------------------------------- 下线/回滚 --
do_down() {
    step "下线（保留卷）"
    [ "$DRY_RUN" -eq 1 ] && { ok "[dry-run] bash deploy/golive.sh --down"; return; }
    bash "$DIR/deploy/golive.sh" --down || die 4 "golive --down 失败"
    ok "栈已停，数据卷保留"
}

do_rollback() {
    step "回滚"
    local target="$ROLLBACK_SHA"
    if [ -z "$target" ] && [ -f "$STATE_FILE.prev" ]; then
        target=$(cat "$STATE_FILE.prev")
    fi
    [ -n "$target" ] || die 2 "--rollback 需要 commit，或先跑过一次以生成 $STATE_FILE.prev"
    if [ "$DRY_RUN" -eq 1 ]; then
        ok "[dry-run] git reset --hard $target && golive --down"
        return
    fi
    git -C "$DIR" reset --hard "$target" || die 3 "回滚 reset 失败：$target"
    ok "代码已回到 $target"
    bash "$DIR/deploy/golive.sh" --down || warn "golive --down 非零退出，请手动确认容器状态"
    log "回滚完成。重新上线：bash deploy/bootstrap-ecs.sh --domain $DOMAIN --email $ACME_EMAIL"
}

# ---------------------------------------------------------------- 上线主流程
main() {
    step "0/5 参数与身份"
    log "目标目录=$DIR  ref=$REF  环境文件=${ENV_FILE:-<未指定>}"
    [ "$DRY_RUN" -eq 1 ] || need_root
    [ -n "$DOMAIN" ] || die 2 "缺 --domain"

    if [ "$DO_ROLLBACK" -eq 1 ]; then do_rollback; exit 0; fi
    if [ "$DO_DOWN" -eq 1 ]; then do_down; exit 0; fi

    step "1/5 工具与端口"
    check_tools
    check_ports

    step "2/5 仓库同步"
    sync_repo
    local envf="${ENV_FILE:-$DIR/deploy/.env}"

    step "3/5 环境文件校验"
    check_env_file "$envf"

    step "4/5 golive（含看板 API = $WITH_DASHBOARD_API）"
    local args=(--domain "$DOMAIN" --email "$ACME_EMAIL" --env-file "$envf")
    if [ "$WITH_DASHBOARD_API" -eq 1 ]; then args+=(--with-dashboard-api); fi
    if [ "$DRY_RUN" -eq 1 ]; then args+=(--dry-run); fi
    mkdir -p "$LOG_DIR"
    local logf="$LOG_DIR/hiveteam-bootstrap-$(date -u +%Y%m%dT%H%M%SZ).log"
    log "golive 日志：$logf"
    if ! bash "$DIR/deploy/golive.sh" "${args[@]}" 2>&1 | tee "$logf"; then
        fail "golive 失败；回滚：bash deploy/bootstrap-ecs.sh --rollback（日志见 $logf）"
        exit 4
    fi
    ok "golive 完成"

    step "5/5 验收"
    if [ "$SKIP_HEALTHCHECK" -eq 0 ] && [ -x "$DIR/deploy/healthcheck.sh" ]; then
        if ! bash "$DIR/deploy/healthcheck.sh" 2>&1 | tee -a "$logf"; then
            fail "healthcheck 失败；回滚：bash deploy/bootstrap-ecs.sh --rollback（日志见 $logf）"
            exit 5
        fi
    else
        warn "跳过 healthcheck（--skip-healthcheck 或脚本不可执行）"
    fi

    printf '\n[bootstrap %s] === 结果 ===\n' "$(TS)"
    ok "线上：https://$DOMAIN/（看板） 与 wss://$DOMAIN（relay）"
    log "从本机复验（只读，不需要 SSH）："
    log "  python scripts/e2e_public_check.py --domain $DOMAIN"
    log "  python scripts/e2e_playwright.py  --domain $DOMAIN"
    log "回滚：bash deploy/bootstrap-ecs.sh --rollback   （代码回到执行前 commit 并停栈）"
    log "日志：$logf"
}

main "$@"
