#!/bin/sh
# D1-3：用独立测试密钥向本地 relay 发一条签名事件（kind 1），再用 REQ/query 读回并比对事件 id。
# 用法：sh scripts/d1_event_roundtrip.sh
# 证据：.d1/event.json（sent_id == read_id 才退出 0）
#
# 密钥：默认 $HOME/.hiveteam/keys/d1-test.key（目录 700、文件 600），已存在则复用，绝不入库。
# relay：默认 http://192.168.0.88:8443；本机自访问 8443 超时时，自动改为
#        容器 IP + Host 重写代理（见 scripts/d1_relay_proxy.py），可用 BUZZ_RELAY_URL 覆盖。
set -u
. "$(dirname "$0")/d1_common.sh"
d1_evidence_init

SRC=$(d1_buzz_src) || d1_die "找不到 Buzz 源码：设置 BUZZ_SRC"
BIN=${BUZZ_BIN:-}
if [ -z "$BIN" ]; then
    BIN=$(cat "$D1_EVIDENCE_DIR/cli_path" 2>/dev/null || true)
fi
if [ -z "$BIN" ]; then
    BIN="$SRC/target/release/buzz"
fi
[ -x "$BIN" ] || d1_die "找不到 buzz-cli 可执行文件：$BIN（先跑 scripts/d1_cli_build.sh）"

# ---- 独立测试密钥 -------------------------------------------------------- #
KEY_DIR=${D1_KEY_DIR:-$HOME/.hiveteam/keys}
KEY_FILE="$KEY_DIR/d1-test.key"
mkdir -p "$KEY_DIR" || d1_die "无法创建密钥目录 $KEY_DIR"
chmod 700 "$KEY_DIR"
if [ ! -s "$KEY_FILE" ]; then
    ( umask 077; openssl rand -hex 32 > "$KEY_FILE" ) || d1_die "生成密钥失败"
    d1_log "已生成测试密钥 $KEY_FILE（600，仅本机）"
fi
chmod 600 "$KEY_FILE"
KEY=$(tr -d '\r\n ' < "$KEY_FILE")
case "$KEY" in
    ""|*[!0-9a-fA-F]*) d1_die "$KEY_FILE 不是 64 位 hex 私钥" ;;
esac
[ ${#KEY} -eq 64 ] || d1_die "$KEY_FILE 长度异常：${#KEY}（期望 64）"

# ---- relay 连通性 -------------------------------------------------------- #
RELAY_URL=${BUZZ_RELAY_URL:-}
PROXY_PID=""
TRANSPORT="direct"
cleanup() {
    if [ -n "$PROXY_PID" ]; then
        kill "$PROXY_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

if [ -n "${BUZZ_RELAY_URL:-}" ]; then
    RELAY_URL=$BUZZ_RELAY_URL
    TRANSPORT="direct (BUZZ_RELAY_URL)"
    d1_log "使用显式 BUZZ_RELAY_URL=$RELAY_URL"
else
    RELAY_URL="$D1_RELAY_URL"
    if d1_relay_direct_ok; then
        d1_log "relay 直连可用：$RELAY_URL"
    else
        IP=$(d1_relay_container_ip) || d1_env_die "直连 $RELAY_URL 不通，且取不到 relay 容器 IP（D1_PODMAN=${D1_PODMAN:-auto}）：设 D1_RELAY_CONTAINER_IP=<容器IP>，或换一台能看到 relay 容器的机器跑"
        # relay 对 HTTP 接口做 NIP-98 校验，签名的 `u` 标签必须是 relay 眼里的
        # http://192.168.0.88:8443/events，所以 CLI 的 BUZZ_RELAY_URL 不能改成
        # 127.0.0.1:<port>（那样签名 URL 对不上，会被 401 URL mismatch 打回）。
        # 做法：保持 relay URL 不变，用 HTTP 正向代理把流量引到容器 IP:3000 并重写 Host。
        # 端口由内核分配：fb98 的 18443 被 lightmem-kernel 占着，它还会对 /health
        # 回 200、对 /query 回 401，固定端口会让 CLI 打到假的 relay 上。
        PORT=${D1_PROXY_PORT:-0}
        PORT_FILE="$D1_EVIDENCE_DIR/proxy_port"
        rm -f "$PORT_FILE"
        d1_log "直连 $RELAY_URL 超时（fb98 已知坑），改走本地正向代理 -> $IP:3000（Host: $D1_RELAY_HOST_HEADER）"
        python3 "$D1_SCRIPT_DIR/d1_relay_proxy.py" \
            --listen "127.0.0.1:$PORT" \
            --port-file "$PORT_FILE" \
            --upstream "$IP:3000" \
            --host-header "$D1_RELAY_HOST_HEADER" \
            > "$D1_EVIDENCE_DIR/proxy.log" 2>&1 &
        PROXY_PID=$!
        i=0
        while [ "$i" -lt 80 ]; do
            [ -s "$PORT_FILE" ] && break
            kill -0 "$PROXY_PID" 2>/dev/null || break
            i=$((i + 1))
            sleep 0.25
        done
        PORT=$(tr -d ' \r\n' < "$PORT_FILE" 2>/dev/null || true)
        [ -n "$PORT" ] || { tail -20 "$D1_EVIDENCE_DIR/proxy.log" >&2 || true; d1_die "relay 代理没能起来（$PORT_FILE 为空）"; }
        TRANSPORT="forward-proxy 127.0.0.1:$PORT -> $IP:3000 (Host: $D1_RELAY_HOST_HEADER)"
        HTTP_PROXY="http://127.0.0.1:$PORT"
        http_proxy=$HTTP_PROXY
        NO_PROXY=
        no_proxy=
        export HTTP_PROXY http_proxy NO_PROXY no_proxy
        i=0
        while [ "$i" -lt 40 ]; do
            [ "$(curl -s -m 5 -x "$HTTP_PROXY" -o /dev/null -w '%{http_code}' "$RELAY_URL/health" 2>/dev/null)" = 200 ] && break
            i=$((i + 1))
            sleep 0.25
        done
        if [ "$(curl -s -m 5 -x "$HTTP_PROXY" -o /dev/null -w '%{http_code}' "$RELAY_URL/health" 2>/dev/null)" != 200 ]; then
            tail -20 "$D1_EVIDENCE_DIR/proxy.log" >&2 || true
            d1_die "relay 代理未就绪（经 $HTTP_PROXY 访问 $RELAY_URL/health 非 200）"
        fi
        d1_log "relay 正向代理就绪：$TRANSPORT，$RELAY_URL/health=200"
    fi
fi

# ---- 发一条签名事件 ------------------------------------------------------ #
CONTENT="hiveteam D1 roundtrip $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
PUB_OUT="$D1_EVIDENCE_DIR/publish.json"
PUB_ERR="$D1_EVIDENCE_DIR/publish.err"
sent_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ')

d1_log "raw publish kind=1 via $RELAY_URL"
BUZZ_PRIVATE_KEY="$KEY" BUZZ_RELAY_URL="$RELAY_URL" \
    "$BIN" raw publish --kind 1 --content "$CONTENT" > "$PUB_OUT" 2> "$PUB_ERR"
pub_rc=$?
if [ "$pub_rc" -ne 0 ]; then
    d1_log "publish 失败（rc=$pub_rc）："
    sed -n '1,20p' "$PUB_ERR" >&2 || true
    sed -n '1,20p' "$PUB_OUT" >&2 || true
    exit "$pub_rc"
fi

SENT_ID=$(python3 - "$PUB_OUT" <<'PY'
import json, re, sys
raw = open(sys.argv[1], encoding="utf-8").read()
try:
    data = json.loads(raw)
except Exception:
    sys.exit(0)
found = []
def walk(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("id", "event_id") and isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value):
                found.append(value)
            walk(value)
    elif isinstance(node, list):
        for item in node:
            walk(item)
walk(data)
print(found[0].lower() if found else "")
PY
)
case "$SENT_ID" in
    [0-9a-f][0-9a-f]*) ;;
    *) d1_log "publish 输出里没有事件 id："; sed -n '1,20p' "$PUB_OUT" >&2; exit 1 ;;
esac
d1_log "已发送事件 id=$SENT_ID"

# ---- 读回并比对 ---------------------------------------------------------- #
QRY_OUT="$D1_EVIDENCE_DIR/query.json"
QRY_ERR="$D1_EVIDENCE_DIR/query.err"
BUZZ_PRIVATE_KEY="$KEY" BUZZ_RELAY_URL="$RELAY_URL" \
    "$BIN" raw query "{\"ids\":[\"$SENT_ID\"]}" > "$QRY_OUT" 2> "$QRY_ERR"
qry_rc=$?
if [ "$qry_rc" -ne 0 ]; then
    d1_log "query 读回失败（rc=$qry_rc）："
    sed -n '1,20p' "$QRY_ERR" >&2 || true
    exit "$qry_rc"
fi

D1_SENT_ID="$SENT_ID" D1_RELAY_URL="$RELAY_URL" D1_TRANSPORT="$TRANSPORT" \
D1_CONTENT="$CONTENT" D1_SENT_AT="$sent_at" D1_KEY_FILE="$KEY_FILE" \
python3 - "$QRY_OUT" "$D1_EVIDENCE_DIR/event.json" <<'PY'
import datetime, json, os, sys

query_path, out_path = sys.argv[1], sys.argv[2]
sent_id = os.environ["D1_SENT_ID"]
try:
    payload = json.load(open(query_path, encoding="utf-8"))
except Exception as exc:
    print("query 输出不是 JSON: %s" % exc, file=sys.stderr)
    sys.exit(1)

events = payload if isinstance(payload, list) else []
read = None
for event in events:
    if isinstance(event, dict) and str(event.get("id", "")).lower() == sent_id:
        read = event
        break

read_id = (read or {}).get("id", "")
match = bool(read_id) and str(read_id).lower() == sent_id
data = {
    "step": "d1_event_roundtrip",
    "ok": match,
    "relay_url": os.environ["D1_RELAY_URL"],
    "transport": os.environ["D1_TRANSPORT"],
    "kind": 1,
    "content": os.environ["D1_CONTENT"],
    "sent_id": sent_id,
    "read_id": read_id,
    "match": match,
    "read_event_count": len(events),
    "pubkey": (read or {}).get("pubkey", ""),
    "created_at": (read or {}).get("created_at"),
    "signature_present": bool((read or {}).get("sig")),
    "sent_at": os.environ["D1_SENT_AT"],
    "key_file": os.environ["D1_KEY_FILE"],
    "checked_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
print(json.dumps(data, ensure_ascii=False))
sys.exit(0 if match else 1)
PY
rc=$?

if [ "$rc" -eq 0 ]; then
    d1_log "往返成功：sent_id == read_id（$SENT_ID）"
else
    d1_log "往返失败：sent_id=$SENT_ID 未按 id 读回（见 .d1/event.json）"
    sed -n '1,10p' "$QRY_OUT" >&2 || true
fi
exit "$rc"
