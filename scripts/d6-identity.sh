#!/bin/sh
# D6 身份体系：人 / agent / bridge 三类独立密钥的生成、取用与 relay 认证验证。
#
# 用法：
#   sh scripts/d6-identity.sh                 # 生成（复用已有）三类密钥 + 认证验证
#   sh scripts/d6-identity.sh --no-publish    # 只做 NIP-42 认证，不发事件
#
# 纪律（与 D1 一致）：
#   - 密钥存 $HOME/.hiveteam/keys/（目录 700 / 文件 600），绝不入库；
#   - 仓库内只用 .git/info/exclude 忽略证据目录 .d6/，不写根 .gitignore；
#   - 脚本与文档不含任何私钥明文；bridge / 后续脚本通过环境变量取密钥：
#       D6_HUMAN_KEY   / D6_HUMAN_KEY_FILE
#       D6_AGENT_KEY   / D6_AGENT_KEY_FILE
#       D6_BRIDGE_KEY  / D6_BRIDGE_KEY_FILE
#     值支持 64 位 hex 或 nsec1；_FILE 优先。
#
# relay：
#   公开 relay 就绪后设 D6_RELAY_WS=wss://quye.com 与 D6_RELAY_TAG=wss://quye.com。
#   当前 fb98 上 8443 回环不通，默认走本地 TCP 代理（d6_ws_proxy.py）把 Host
#   重写成 192.168.0.88:8443 后转发到容器 IP；D6_RELAY_CONTAINER_IP 可覆盖。
#
# 输出：.d6/identity.json（本地忽略，不入库），含每类身份的 pubkey / npub /
#       NIP-42 认证结果 / 签名事件 id；不含任何私钥。
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
EVIDENCE_DIR=${D6_EVIDENCE_DIR:-$REPO_ROOT/.d6}
KEY_DIR=${D6_KEY_DIR:-$HOME/.hiveteam/keys}
PYTHON=${PYTHON:-python3}

mkdir -p "$EVIDENCE_DIR" "$KEY_DIR" || exit 1
chmod 700 "$KEY_DIR" 2>/dev/null || true
chmod 700 "$EVIDENCE_DIR" 2>/dev/null || true

log() { printf '[d6] %s\n' "$*" >&2; }
die() { printf '[d6] ERROR: %s\n' "$*" >&2; exit 1; }

# ---- 1. 三类身份密钥（存在即复用，不覆盖） -------------------------------- #
gen_key() {
    role=$1
    file="$KEY_DIR/d6-$role.key"
    if [ ! -s "$file" ]; then
        ( umask 077; openssl rand -hex 32 > "$file" ) || die "生成 $role 密钥失败"
        log "已生成 $role 密钥（仅本机，不入库）"
    fi
    chmod 600 "$file"
}

# 供 bridge / 其它脚本 source 后按角色取密钥（不打印）
key_for() {
    role=$1
    uc=$(printf '%s' "$role" | tr '[:lower:]' '[:upper:]')
    eval "envval=\${D6_${uc}_KEY:-}"
    eval "fileval=\${D6_${uc}_KEY_FILE:-}"
    if [ -n "$fileval" ]; then
        [ -r "$fileval" ] || die "密钥文件不可读：D6_${uc}_KEY_FILE"
        tr -d '\r\n ' < "$fileval"
    elif [ -n "$envval" ]; then
        printf '%s' "$envval" | tr -d '\r\n '
    else
        [ -s "$KEY_DIR/d6-$role.key" ] || die "缺 $role 密钥，先跑本脚本生成"
        tr -d '\r\n ' < "$KEY_DIR/d6-$role.key"
    fi
}

for r in human agent bridge; do gen_key "$r"; done

# ---- 2. relay 传输：WS 代理（fb98 8443 回环不通时） ----------------------- #
WS_PROXY_PID=""
cleanup() {
    [ -n "$WS_PROXY_PID" ] && kill "$WS_PROXY_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

CONTAINER_IP=${D6_RELAY_CONTAINER_IP:-10.89.1.114}
HOST_HEADER=${D6_RELAY_HOST_HEADER:-192.168.0.88:8443}
RELAY_WS=${D6_RELAY_WS:-}
RELAY_TAG=${D6_RELAY_TAG:-ws://192.168.0.88:8443}

if [ -z "$RELAY_WS" ]; then
    PORT=19844
    "$PYTHON" "$SCRIPT_DIR/d6_ws_proxy.py" --listen "127.0.0.1:$PORT" \
        --upstream "$CONTAINER_IP:3000" --host-header "$HOST_HEADER" \
        > "$EVIDENCE_DIR/ws-proxy.log" 2>&1 &
    WS_PROXY_PID=$!
    i=0
    while [ "$i" -lt 40 ]; do
        grep -q 'listening' "$EVIDENCE_DIR/ws-proxy.log" 2>/dev/null && break
        kill -0 "$WS_PROXY_PID" 2>/dev/null || die "WS 代理启动失败"
        i=$((i + 1)); sleep 0.25
    done
    RELAY_WS="ws://127.0.0.1:$PORT/"
    log "WS 代理就绪：$RELAY_WS -> $CONTAINER_IP:3000 (Host: $HOST_HEADER)"
else
    RELAY_TAG=${D6_RELAY_TAG:-$RELAY_WS}
    log "使用显式 relay：$RELAY_WS (tag: $RELAY_TAG)"
fi

# ---- 3. 每类身份做 NIP-42 认证 ------------------------------------------- #
TMP_AUTH="$EVIDENCE_DIR/auth.$$.json"
: > "$TMP_AUTH"
AUTH_ALL_OK=1
for r in human agent bridge; do
    key_file="$KEY_DIR/d6-$r.key"
    log "NIP-42 认证：$r"
    D6_RELAY_WS="$RELAY_WS" D6_RELAY_TAG="$RELAY_TAG" \
        "$PYTHON" "$SCRIPT_DIR/d6_nip42_auth.py" "$key_file" "$r" \
        > "$EVIDENCE_DIR/auth-$r.json" 2>"$EVIDENCE_DIR/auth-$r.err"
    rc=$?
    cat "$EVIDENCE_DIR/auth-$r.json" >> "$TMP_AUTH" 2>/dev/null || true
    printf '\n' >> "$TMP_AUTH"
    if [ "$rc" -ne 0 ]; then
        log "$r 认证失败（rc=$rc）：$(cat "$EVIDENCE_DIR/auth-$r.json" 2>/dev/null)"
        AUTH_ALL_OK=0
    else
        log "$r 认证成功：$(cat "$EVIDENCE_DIR/auth-$r.json")"
    fi
done

# ---- 4. 用 buzz-cli 发签名事件，验证 relay 接受（按事件类型选密钥） -------- #
BIN=${D6_BUZZ_BIN:-/home/workbuddy/buzz/target/release/buzz}
[ -x "$BIN" ] || BIN=$(command -v buzz 2>/dev/null || true)
PUBLISH_OK=1
if [ "${1:-}" != "--no-publish" ] && [ -n "$BIN" ]; then
    for r in human agent bridge; do
        key=$(key_for "$r")
        # 事件映射：人签 created/approved，agent 签 claimed，bridge 签 landed
        case "$r" in
            human)  t="hive.identity.created";;
            agent)  t="hive.identity.claimed";;
            bridge) t="hive.identity.landed";;
        esac
        content="hiveteam D6 identity proof: $r $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
        out="$EVIDENCE_DIR/publish-$r.json"
        err="$EVIDENCE_DIR/publish-$r.err"
        BUZZ_PRIVATE_KEY="$key" \
        HTTP_PROXY="http://127.0.0.1:19844" http_proxy="http://127.0.0.1:19844" \
        NO_PROXY= no_proxy= \
            "$BIN" raw publish --kind 1 --content "$content" --relay "http://192.168.0.88:8443" \
            > "$out" 2> "$err"
        rc=$?
        if [ "$rc" -ne 0 ]; then
            log "$r 事件发布失败（rc=$rc）：$(sed -n '1,5p' "$err")"
            PUBLISH_OK=0
        else
            log "$r 事件发布成功：$(head -c 300 "$out")"
        fi
    done
else
    log "跳过事件发布（--no-publish 或找不到 buzz-cli）"
fi

# ---- 5. 汇总（不含私钥） -------------------------------------------------- #
"$PYTHON" - "$TMP_AUTH" "$EVIDENCE_DIR/identity.json" "$RELAY_WS" "$RELAY_TAG" <<'PY'
import datetime, json, os, sys
src, out, relay_ws, relay_tag = sys.argv[1:5]
rows = []
with open(src, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            pass
data = {
    "step": "d6_identity",
    "checked_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "relay_ws": relay_ws,
    "relay_tag": relay_tag,
    "identities": rows,
    "all_nip42_ok": all(bool(r.get("nip42_ok")) for r in rows) and len(rows) == 3,
    "note": "private keys never written to repo; see $HOME/.hiveteam/keys/",
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
print(json.dumps(data, ensure_ascii=False))
PY

[ "$AUTH_ALL_OK" -eq 1 ] && [ "$PUBLISH_OK" -eq 1 ] || exit 1
exit 0
