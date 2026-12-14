#!/usr/bin/env bash
# 蜂巢公开栈 · 健康巡检（给 cron / 现场值班用）
#
# 一条命令看清「relay / 证书 / 看板」三件事是否正常，异常给可读结论，不写任何东西。
#
# 用法：
#   bash deploy/healthcheck.sh --domain hiveteam.quye.com            # 人看
#   bash deploy/healthcheck.sh --domain hiveteam.quye.com --quiet    # cron 用，只输出异常
#   bash deploy/healthcheck.sh --domain hiveteam.quye.com --json     # 机器读
#   bash deploy/healthcheck.sh --local-only --domain hiveteam.quye.com  # 只查本机，不查公网
#
# cron 示例（每 5 分钟，异常才记 syslog）：
#   */5 * * * * /home/ubuntu/hiveteam/deploy/healthcheck.sh --domain hiveteam.quye.com --quiet \
#               --status-file /home/ubuntu/dashboard-p3/status.json \
#               || logger -t hiveteam-health "看板/relay 异常，详见上一条输出"
#
# 数据面新鲜度由 scripts/healthcheck.py 判（离线可跑、不联网）：
#   python3 scripts/healthcheck.py --status-file <status.json> --json
#
# 退出码：0 全绿（允许 WARN）；1 有 FAIL；2 参数错误。
# 本脚本只读：不重启容器、不写文件、不落盘密钥。

set -uo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)

DOMAIN=""
ENV_FILE=""
STATUS_FILE="${HIVE_STATUS_FILE:-}"
QUIET=0
JSON=0
LOCAL_ONLY=0
REMOTE_ONLY=0
WITH_CONTAINERS=1
SKIP_DASHBOARD=0
CERT_WARN_DAYS=14

PASS_N=0
WARN_N=0
FAIL_N=0
RESULTS=()   # 形如 "PASS|liveness-public|200"

usage() {
    cat <<'USAGE'
蜂巢公开栈健康巡检（healthcheck.sh）

用法：
  bash deploy/healthcheck.sh --domain <域名> [选项]

必填：
  --domain <域名>          巡检目标，形如 hiveteam.quye.com

选项：
  --env-file <路径>        环境文件，默认 deploy/.env（用来取 Caddy 端口等，缺省也不报错）
  --status-file <路径>     看板快照（原始卡列表）；给了就判数据面新鲜度（走 scripts/healthcheck.py）
  --quiet                  只输出 WARN/FAIL 与结论（cron 友好）
  --json                   输出 JSON 数组 + 汇总，便于接监控
  --local-only             跳过公网域名检查，只查本机容器与 127.0.0.1
  --remote-only            反过来：从别的机器巡检时跳过「本机 127.0.0.1」那一项
                           （否则必然 FAIL —— 本机没有那台 ECS 的 Caddy）
  --no-containers          跳过 docker 容器状态检查（在别的机器上巡检时用）
  --skip-dashboard         跳过看板检查
  --cert-days <N>          证书剩余天数告警阈值，默认 14
  -h, --help               本帮助

检查项：
  1 容器状态        relay / postgres / redis / minio healthy，caddy running
  2 本机 relay      经 Caddy 打 127.0.0.1:443 的 /_liveness（SNI 用域名）
  3 公网 relay      https://<域名>/_liveness
  4 证书            subject 含域名、剩余有效期 ≥ 阈值
  5 跳转            http://<域名>/ → 301/308
  6 NIP-11          Accept: application/nostr+json 返回 JSON
  7 看板            /dashboard = 200；/api/summary = 200（502 记 WARN）
  8 数据面新鲜度     给了 --status-file 才判：快照龄期 ≤10 分钟 PASS、≤30 分钟 WARN、更久 FAIL
  9 磁盘            根分区可用空间 < 2G 记 WARN

退出码：0 无 FAIL；1 有 FAIL；2 参数错误。
USAGE
}

log() { printf '[health %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

record() {
    # record <PASS|WARN|FAIL> <项名> <细节>
    local level="$1" name="$2" detail="${3:-}"
    case "$level" in
        PASS) PASS_N=$((PASS_N + 1)) ;;
        WARN) WARN_N=$((WARN_N + 1)) ;;
        FAIL) FAIL_N=$((FAIL_N + 1)) ;;
    esac
    RESULTS+=("$level|$name|$detail")
    if [ "$JSON" -eq 0 ]; then
        if [ "$QUIET" -eq 1 ] && [ "$level" = "PASS" ]; then return 0; fi
        printf '  %-4s %-18s %s\n' "$level" "$name" "$detail"
    fi
}

die_usage() {
    printf '%s\n\n' "$1" >&2
    usage >&2
    exit 2
}

# ---------------------------------------------------------------- 参数 ------
while [ "$#" -gt 0 ]; do
    case "$1" in
        --domain)        [ -n "${2:-}" ] || die_usage "--domain 需要取值"; DOMAIN="$2"; shift 2 ;;
        --domain=*)      DOMAIN="${1#*=}"; shift ;;
        --env-file)      [ -n "${2:-}" ] || die_usage "--env-file 需要取值"; ENV_FILE="$2"; shift 2 ;;
        --env-file=*)    ENV_FILE="${1#*=}"; shift ;;
        --status-file)   [ -n "${2:-}" ] || die_usage "--status-file 需要取值"; STATUS_FILE="$2"; shift 2 ;;
        --status-file=*) STATUS_FILE="${1#*=}"; shift ;;
        --quiet)         QUIET=1; shift ;;
        --json)          JSON=1; shift ;;
        --local-only)    LOCAL_ONLY=1; shift ;;
        --remote-only)   REMOTE_ONLY=1; shift ;;
        --no-containers) WITH_CONTAINERS=0; shift ;;
        --skip-dashboard) SKIP_DASHBOARD=1; shift ;;
        --cert-days)     [ -n "${2:-}" ] || die_usage "--cert-days 需要取值"; CERT_WARN_DAYS="$2"; shift 2 ;;
        --cert-days=*)   CERT_WARN_DAYS="${1#*=}"; shift ;;
        -h|--help)       usage; exit 0 ;;
        *)               die_usage "未知参数：$1" ;;
    esac
done

[ -n "$DOMAIN" ] || die_usage "缺少 --domain <域名>"
case "$DOMAIN" in
    http*|*/*) die_usage "--domain 只写域名（不要 scheme / 路径）：$DOMAIN" ;;
esac
case "$CERT_WARN_DAYS" in
    ''|*[!0-9]*) die_usage "--cert-days 必须是整数：$CERT_WARN_DAYS" ;;
esac

ENV_FILE=${ENV_FILE:-$SCRIPT_DIR/.env}
COMPOSE_FILES=(
    -f "$SCRIPT_DIR/compose.yml"
    -f "$SCRIPT_DIR/compose.ecs.yml"
    -f "$SCRIPT_DIR/compose.tls.yml"
)
[ -f "$SCRIPT_DIR/compose.dashboard.yml" ] && COMPOSE_FILES+=(-f "$SCRIPT_DIR/compose.dashboard.yml")

have() { command -v "$1" >/dev/null 2>&1; }

compose() {
    if [ -f "$ENV_FILE" ]; then
        docker compose --project-name buzz-prod --env-file "$ENV_FILE" "${COMPOSE_FILES[@]}" "$@" 2>/dev/null
    else
        docker compose --project-name buzz-prod "${COMPOSE_FILES[@]}" "$@" 2>/dev/null
    fi
}

http_code() {
    # 连接失败时 curl 自己会打印 000（退出码非 0），这里只兜「一个字都没输出」的情况。
    local url="$1"; shift || true
    local out
    out=$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" "$url" 2>/dev/null) || true
    [ -n "$out" ] || out=000
    printf '%s' "$out"
}

# ---------------------------------------------------------------- 各项检查 --
check_containers() {
    [ "$WITH_CONTAINERS" -eq 1 ] || { log "已跳过容器检查（--no-containers）"; return 0; }
    if ! have docker; then
        record WARN "containers" "没有 docker 命令，跳过（远端巡检可加 --no-containers）"
        return 0
    fi
    if ! docker info >/dev/null 2>&1; then
        record WARN "containers" "docker daemon 不可达（权限/未启动），跳过"
        return 0
    fi

    local svc cid state health bad="" total=0
    for svc in relay postgres redis minio caddy; do
        cid=$(compose ps -q "$svc" || true)
        if [ -z "$cid" ]; then
            bad="$bad $svc(缺失)"
            continue
        fi
        total=$((total + 1))
        state=$(docker inspect -f '{{.State.Status}}' "$cid" 2>/dev/null || printf 'unknown')
        health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
                 "$cid" 2>/dev/null || printf 'none')
        case "$svc:$state:$health" in
            *:running:healthy|*:running:none) : ;;
            *:running:starting) bad="$bad $svc(启动中)" ;;
            *) bad="$bad $svc($state/$health)" ;;
        esac
    done

    if [ "$total" -eq 0 ]; then
        record FAIL "containers" "一个服务都没起（栈没上线？）"
    elif [ -z "$bad" ]; then
        record PASS "containers" "relay/postgres/redis/minio healthy，caddy running"
    else
        record FAIL "containers" "异常：$bad"
    fi
}

check_liveness_local() {
    [ "$REMOTE_ONLY" -eq 0 ] || { log "已跳过本机 127.0.0.1 检查（--remote-only）"; return 0; }
    local code
    code=$(http_code "https://127.0.0.1/_liveness" --resolve "$DOMAIN:443:127.0.0.1" -k)
    case "$code" in
        200) record PASS "liveness-local" "经 Caddy 127.0.0.1:443 → 200" ;;
        000) record FAIL "liveness-local" "连不上本机 443（Caddy 没起？端口没映射？）" ;;
        *)   record FAIL "liveness-local" "HTTP $code（期望 200）" ;;
    esac
}

check_liveness_public() {
    [ "$LOCAL_ONLY" -eq 0 ] || { log "已跳过公网检查（--local-only）"; return 0; }
    local code
    code=$(http_code "https://$DOMAIN/_liveness" --max-time 12)
    case "$code" in
        200) record PASS "liveness-public" "https://$DOMAIN/_liveness → 200" ;;
        000) record FAIL "liveness-public" "连不上（DNS / 安全组 / 栈没起）" ;;
        *)   record FAIL "liveness-public" "HTTP $code（期望 200）" ;;
    esac
}

check_cert() {
    [ "$LOCAL_ONLY" -eq 0 ] || { log "已跳过证书检查（--local-only）"; return 0; }
    if ! have openssl; then
        record WARN "cert" "没有 openssl，跳过"
        return 0
    fi
    local pem not_after subject
    pem=$(printf '' | openssl s_client -connect "$DOMAIN:443" -servername "$DOMAIN" 2>/dev/null || true)
    if ! printf '%s' "$pem" | grep -q 'BEGIN CERTIFICATE'; then
        record FAIL "cert" "TLS 握手拿不到证书（$DOMAIN:443）"
        return 0
    fi
    subject=$(printf '%s' "$pem" | openssl x509 -noout -subject 2>/dev/null | sed -n 's/^subject=//p')
    not_after=$(printf '%s' "$pem" | openssl x509 -noout -enddate 2>/dev/null | sed -n 's/^notAfter=//p')
    case "$subject" in
        *"$DOMAIN"*) : ;;
        *) record FAIL "cert" "证书 subject=$subject 不匹配 $DOMAIN"; return 0 ;;
    esac
    if printf '%s' "$pem" | openssl x509 -noout -checkend $((CERT_WARN_DAYS * 86400)) >/dev/null 2>&1; then
        record PASS "cert" "subject 匹配，到期 $not_after"
    else
        record FAIL "cert" "证书 ${CERT_WARN_DAYS} 天内过期（到期 $not_after），续期失败"
    fi
}

check_redirect() {
    [ "$LOCAL_ONLY" -eq 0 ] || return 0
    local code
    code=$(http_code "http://$DOMAIN/" --max-time 8)
    case "$code" in
        301|308) record PASS "redirect" "http → https（$code）" ;;
        000)     record WARN "redirect" "80 不可达（安全组？会影响 ACME 续期）" ;;
        *)       record WARN "redirect" "HTTP $code（期望 301/308）" ;;
    esac
}

check_nip11() {
    [ "$LOCAL_ONLY" -eq 0 ] || return 0
    local body
    if ! have curl; then record WARN "nip11" "没有 curl，跳过"; return 0; fi
    body=$(curl -s -m 12 -H 'Accept: application/nostr+json' "https://$DOMAIN/" 2>/dev/null || true)
    case "$body" in
        *"no community is configured"*)
            record FAIL "nip11" "relay 报 no community is configured（Host 头/域名不匹配）" ;;
        '{'*'"name"'*)
            record PASS "nip11" "NIP-11 文档可解析" ;;
        ''|*'Bad Gateway'*|*'502'*)
            record FAIL "nip11" "拿不到 NIP-11（反代到 relay 失败？）" ;;
        *) record FAIL "nip11" "不是 JSON（前 40 字节：$(printf '%s' "$body" | cut -c1-40)）" ;;
    esac
}

check_dashboard() {
    [ "$SKIP_DASHBOARD" -eq 0 ] || { log "已跳过看板检查（--skip-dashboard）"; return 0; }
    local page api
    page=$(http_code "https://$DOMAIN/dashboard")
    case "$page" in
        200) record PASS "dashboard" "/dashboard → 200" ;;
        404) record FAIL "dashboard" "/dashboard → 404（web/ 没挂载或缺 dashboard.html）" ;;
        000) record FAIL "dashboard" "连不上（同 liveness-public 的原因）" ;;
        *)   record FAIL "dashboard" "/dashboard → $page" ;;
    esac
    api=$(http_code "https://$DOMAIN/api/summary")
    case "$api" in
        200) record PASS "dashboard-api" "/api/summary → 200" ;;
        502) record WARN "dashboard-api" "/api/summary → 502（看板 API 未起，T-0676 范畴）" ;;
        *)   record WARN "dashboard-api" "/api/summary → $api" ;;
    esac
}

check_freshness() {
    # 数据面新鲜度：只判「这份快照有多老」，判逻辑在 scripts/healthcheck.py（离线可跑、可单测）。
    [ "$SKIP_DASHBOARD" -eq 0 ] || { log "已跳过新鲜度检查（--skip-dashboard）"; return 0; }
    if [ -z "$STATUS_FILE" ]; then
        record WARN "freshness" "未给 --status-file/HIVE_STATUS_FILE，跳过（旧快照只能靠人眼发现）"
        return 0
    fi
    if [ ! -f "$STATUS_FILE" ]; then
        record FAIL "freshness" "快照文件不存在：$STATUS_FILE（出数链断了）"
        return 0
    fi
    if ! have python3; then
        record WARN "freshness" "没有 python3，跳过（脚本在 ECS 上一般是 3.8）"
        return 0
    fi
    local out code detail
    out=$(python3 "$REPO_ROOT/scripts/healthcheck.py" --status-file "$STATUS_FILE" --json 2>/dev/null)
    code=$?
    detail=$(printf '%s' "$out" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("age=%.0fs total=%d ready=%d %s"%(d["data_age_s"],d["cards_total"],d["cards_ready"],"; ".join(d["reasons"])))' 2>/dev/null || printf '%s' "$out" | cut -c1-80)
    case "$code" in
        0) record PASS "freshness" "$detail" ;;
        1) record WARN "freshness" "$detail" ;;
        *) record FAIL "freshness" "$detail" ;;
    esac
}

check_disk() {
    local avail
    avail=$(df -Pk / 2>/dev/null | awk 'NR==2{print $4}' || true)
    case "$avail" in
        ''|*[!0-9]*) record WARN "disk" "读不到根分区可用空间"; return 0 ;;
    esac
    if [ "$avail" -lt 2097152 ]; then
        record WARN "disk" "根分区可用 $((avail / 1024))MB（< 2G，镜像/日志可能写满）"
    else
        record PASS "disk" "根分区可用 $((avail / 1024 / 1024))G"
    fi
}

# ---------------------------------------------------------------- 输出 ------
emit_json() {
    local first=1 row level name detail
    printf '{"domain":"%s","pass":%d,"warn":%d,"fail":%d,"checks":[' \
           "$DOMAIN" "$PASS_N" "$WARN_N" "$FAIL_N"
    for row in "${RESULTS[@]}"; do
        level=${row%%|*}
        name=${row#*|}; name=${name%%|*}
        detail=${row##*|}
        [ "$first" -eq 1 ] || printf ','
        first=0
        detail=${detail//\"/\'}
        printf '{"level":"%s","name":"%s","detail":"%s"}' "$level" "$name" "$detail"
    done
    printf ']}\n'
}

verdict() {
    if [ "$FAIL_N" -gt 0 ]; then
        printf '结论：%d 项异常' "$FAIL_N"
        [ "$WARN_N" -gt 0 ] && printf '、%d 项告警' "$WARN_N"
        printf ' —— 先看上面 FAIL 项，排查清单见 docs/p3-部署运维.md\n'
        return 1
    fi
    if [ "$WARN_N" -gt 0 ]; then
        printf '结论：服务在跑，但有 %d 项告警（不致命，留意）\n' "$WARN_N"
    else
        printf '结论：全部正常（relay / 证书 / 看板）\n'
    fi
    return 0
}

main() {
    if [ "$JSON" -eq 0 ]; then
        printf '蜂巢健康巡检 · %s · %s\n' "$DOMAIN" "$(date -u '+%Y-%m-%d %H:%M:%SZ')"
    fi

    check_containers
    check_liveness_local
    check_liveness_public
    check_cert
    check_redirect
    check_nip11
    check_dashboard
    check_freshness
    check_disk

    if [ "$JSON" -eq 1 ]; then
        emit_json
        [ "$FAIL_N" -eq 0 ]
        return $?
    fi

    printf '\n'
    if verdict; then exit 0; else exit 1; fi
}

main "$@"
