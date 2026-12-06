#!/bin/sh
# T-0651 验收的一部分：让 D3 的 bridge 用**真密钥签名**发事件到本地 fake relay，
# 再用 D2 的校验器逐条验（id 重算 + BIP340 + schema + 标签 + 幂等键）。
#
# 为什么不用 d3_smoke.sh 的产物：smoke 结束就删临时目录，且它只数条数，不验签名。
# 数据源优先真实 hive 仓（HIVE_DIR，默认 fb98 的协调仓），没有就退化成两张假卡——
# 两种情况下走的是同一条 bridge 代码路径。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PY=${PYTHON_BIN:-python3}
HIVE=${HIVE_DIR:-/home/skywalk/dswork/hive}
TMP=$(mktemp -d "${TMPDIR:-/tmp}/d1d3probe.XXXXXX")
RPID=""
cleanup() {
  [ -n "$RPID" ] && kill "$RPID" 2>/dev/null
  rm -rf "$TMP"
}
trap cleanup EXIT INT TERM HUP

fail() { echo "D3PROBE FAIL: $*" >&2; exit 1; }

# ---- buzz 二进制 ----
BUZZ=${BUZZ_BIN:-}
if [ -z "$BUZZ" ] && [ -f "$ROOT/.d1/cli_path" ]; then
  BUZZ=$(sed -n '1p' "$ROOT/.d1/cli_path" | tr -d '\r')
  [ -x "$BUZZ" ] || BUZZ=""
fi
if [ -z "$BUZZ" ]; then
  if command -v buzz >/dev/null 2>&1; then BUZZ=$(command -v buzz)
  elif [ -x /home/workbuddy/buzz/target/release/buzz ]; then BUZZ=/home/workbuddy/buzz/target/release/buzz
  elif [ -x "$HOME/buzz/target/release/buzz" ]; then BUZZ=$HOME/buzz/target/release/buzz
  fi
fi
[ -n "$BUZZ" ] || fail "找不到 buzz 二进制（BUZZ_BIN）"

# ---- 数据源 ----
if [ -d "$HIVE/tasks/hiveteam" ]; then
  echo "[d3probe] 数据源：真实 hive 仓 $HIVE"
  SRC="real"
else
  echo "[d3probe] 数据源：内置两张假卡（找不到 $HIVE/tasks/hiveteam）"
  SRC="fixture"
  HIVE=$TMP/hive
  mkdir -p "$HIVE/tasks/hiveteam"
  for spec in "T-9101 ready" "T-9102 ready"; do
    set -- $spec
    cat > "$HIVE/tasks/hiveteam/$1.md" <<EOF
---
id: $1
title: 验收假卡 $1
repo: hiveteam
state: $2
project: hiveteam
series: d1d3-accept
priority: P1
needs:
  - verify
paths:
  - bridge
verify:
  - $PY -m pytest -q bridge/tests
depends_on: []
timeout_minutes: 60
created: 2026-12-05T16:30:18+00:00
---
# 验收假卡 $1
EOF
  done
  cat > "$HIVE/hive.py" <<'EOF'
import json, sys, os, glob
argv = sys.argv[1:]
base = os.path.dirname(os.path.abspath(__file__))
if "task" in argv and "list" in argv:
    cards = []
    for path in sorted(glob.glob(os.path.join(base, "tasks", "hiveteam", "T-*.md"))):
        tid = os.path.basename(path)[:-3]
        state, title = "ready", ""
        for line in open(path, encoding="utf-8"):
            if line.startswith("state: "):
                state = line.split(":", 1)[1].strip()
            elif line.startswith("title: "):
                title = line.split(":", 1)[1].strip()
        cards.append({"id": tid, "state": state, "card_state": state, "title": title,
                      "repo": "hiveteam", "result": "", "finished_at": "", "owner": ""})
    print(json.dumps(cards, ensure_ascii=False))
elif "lease" in argv and "list" in argv:
    print("{}")
else:
    sys.stderr.write("fake hive: unsupported %r\n" % (argv,))
    sys.exit(1)
EOF
fi

# ---- 密钥 / relay ----
KEY=$TMP/probe.key
"$PY" -c "import secrets,sys; open(sys.argv[1],'w').write(secrets.token_hex(32)+'\n')" "$KEY"
chmod 600 "$KEY"
SECRET=$(cat "$KEY")
EVENTS=$TMP/events.jsonl
PORTFILE=$TMP/port
"$PY" "$ROOT/scripts/d3_fake_relay.py" --port-file "$PORTFILE" --events-file "$EVENTS" \
  > "$TMP/relay.out" 2>&1 &
RPID=$!
i=0
while [ ! -s "$PORTFILE" ] && [ $i -lt 100 ]; do sleep 0.1; i=$((i+1)); done
[ -s "$PORTFILE" ] || { cat "$TMP/relay.out" >&2; fail "fake relay 起不来"; }
RELAY="http://127.0.0.1:$(cat "$PORTFILE")"

run_bridge() {
  CD=$(pwd)
  cd "$ROOT" || return 1
  HIVE_DIR="$HIVE" PROJECT=hiveteam BRIDGE_STATE_DIR="$TMP/state" \
  BUZZ_CHANNEL_UUID=11111111-2222-4333-8444-555555555555 \
  BUZZ_NSEC_FILE="$KEY" BUZZ_RELAY_URL="$RELAY" BUZZ_BIN="$BUZZ" PYTHON_BIN="$PY" \
    "$PY" bridge/hive_buzz_bridge.py --once 2> "$TMP/bridge.$1.err"
  rc=$?
  cd "$CD" || return 1
  return $rc
}

echo "[d3probe] 第一轮发布"
run_bridge 1 || { tail -10 "$TMP/bridge.1.err" >&2; fail "第一轮 bridge 失败"; }
FIRST=$(wc -l < "$EVENTS" | tr -d ' ')
[ "$FIRST" -ge 1 ] || fail "第一轮没有任何事件进 relay"

# 真实 hive 仓里可能有 running/done 的卡：第一轮只发线程根，第二轮才发迁移，
# 所以"稳态"从第三轮开始看，第二轮只要求不重复发同一 idem。
echo "[d3probe] 第二轮（补发迁移）"
run_bridge 2 || { tail -10 "$TMP/bridge.2.err" >&2; fail "第二轮 bridge 失败"; }
SECOND=$(wc -l < "$EVENTS" | tr -d ' ')
echo "[d3probe]   第一轮 $FIRST 条，第二轮后 $SECOND 条"

echo "[d3probe] 第三轮（稳态：应 0 新增）"
run_bridge 3 || { tail -10 "$TMP/bridge.3.err" >&2; fail "第三轮 bridge 失败"; }
THIRD=$(wc -l < "$EVENTS" | tr -d ' ')
[ "$THIRD" -eq "$SECOND" ] || fail "稳态仍产生重复事件：$SECOND → $THIRD"
echo "[d3probe]   第三轮后仍是 $THIRD 条"

echo "[d3probe] 用 D2 校验器验 D3 的真实签名事件（$SECOND 条）"
"$PY" "$ROOT/scripts/d1d3_verify_events.py" --mode events --file "$EVENTS" --root "$ROOT" \
  || fail "事件未通过 D2 校验器"

if grep -q "注意：" "$TMP/bridge.1.err" 2>/dev/null; then
  fail "bridge 本地 event id 与 relay 收的不一致（见日志）"
fi
if grep -F -q "$SECRET" "$TMP"/bridge.*.err 2>/dev/null; then
  fail "私钥出现在 bridge 日志里"
fi

echo "[d3probe] OK：源=$SRC 事件=$THIRD（第一轮 $FIRST / 第二轮 $SECOND / 第三轮 $THIRD），签名/id/schema/标签全部通过"
