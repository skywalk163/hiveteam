#!/bin/sh
# D3 smoke：bridge 只读投影的端到端自检（离线，不碰生产 relay/频道）。
#
# 断言：
#   1. --dry-run 至少输出 1 条事件，且每条都是合法 JSON、字段齐全；
#   2. 真实投递（buzz-cli 签名 → 本地 fake relay）成功，事件落库条数正确；
#   3. 立刻重跑：不产生第二条事件（幂等键 + 本地账本 + relay duplicate 三层）；
#   4. 私钥不出现在任何日志/账本里；
#   5. bridge 本地算出的 event id 与 relay 收到的 id 一致（说明 CLI 没改模板）。
#
# 用 buzz 二进制真签名（BUZZ_BIN / PATH / 已知构建路径），relay 是本仓 scripts/d3_fake_relay.py。
# 想打真 relay：D3_REAL_RELAY=1 并给 BUZZ_RELAY_URL / BUZZ_CHANNEL_UUID。
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PY=${PYTHON_BIN:-python3}
TMP=$(mktemp -d "${TMPDIR:-/tmp}/d3smoke.XXXXXX")
RELAY_PID=""
cleanup() {
  if [ -n "$RELAY_PID" ]; then kill "$RELAY_PID" 2>/dev/null || true; fi
  rm -rf "$TMP"
}
trap cleanup EXIT INT TERM HUP

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
say() { echo "[d3smoke] $*"; }

# ---------------------------------------------------------------- buzz 二进制
BUZZ=${BUZZ_BIN:-}
if [ -z "$BUZZ" ] && [ -f "$ROOT/.d1/cli_path" ]; then
  # D1 构建产物优先：跨机器时路径由 .d1/cli_path 决定，不写死 /home/workbuddy。
  BUZZ=$(sed -n '1p' "$ROOT/.d1/cli_path" | tr -d '\r')
  [ -x "$BUZZ" ] || BUZZ=""
fi
if [ -z "$BUZZ" ]; then
  if command -v buzz >/dev/null 2>&1; then
    BUZZ=$(command -v buzz)
  elif [ -x /home/workbuddy/buzz/target/release/buzz ]; then
    BUZZ=/home/workbuddy/buzz/target/release/buzz
  elif [ -x "$HOME/buzz/target/release/buzz" ]; then
    BUZZ=$HOME/buzz/target/release/buzz
  fi
fi
[ -n "$BUZZ" ] || fail "找不到 buzz 二进制：把 BUZZ_BIN 指到 buzz-cli（D1 产物）再跑"
say "buzz 二进制：$BUZZ"

# ---------------------------------------------------------------- 假 hive
HIVEDIR=$TMP/hive
mkdir -p "$HIVEDIR/tasks/hiveteam"

card() {
  tid=$1
  state=$2
  title=$3
  cat > "$HIVEDIR/tasks/hiveteam/$tid.md" <<EOF
---
id: $tid
title: $title
repo: hiveteam
state: $state
owner: null
agent: null
fresh: false
project: hiveteam
series: d3-smoke
priority: P1
needs:
  - code
paths:
  - bridge
verify:
  - $PY -m pytest -q bridge/tests
depends_on: []
timeout_minutes: 60
created: 2026-12-05T16:30:18+00:00
---
# $title
EOF
}

card T-9001 ready "smoke 卡一：投影线程根"
card T-9002 ready "smoke 卡二：投影线程根"

# 假 hive CLI：只实现 bridge 用到的三个只读子命令
cat > "$HIVEDIR/hive.py" <<'EOF'
import json, sys

argv = sys.argv[1:]
if "task" in argv and "list" in argv:
    cards = []
    import glob, os
    base = os.path.dirname(os.path.abspath(__file__))
    for path in sorted(glob.glob(os.path.join(base, "tasks", "hiveteam", "T-*.md"))):
        tid = os.path.basename(path)[:-3]
        state, title = "ready", ""
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("state: "):
                    state = line.split(":", 1)[1].strip()
                elif line.startswith("title: "):
                    title = line.split(":", 1)[1].strip()
        cards.append({"id": tid, "state": state, "card_state": state,
                      "title": title, "repo": "hiveteam", "result": "",
                      "finished_at": "", "owner": ""})
    print(json.dumps(cards, ensure_ascii=False))
elif "lease" in argv and "list" in argv:
    print("{}")
else:
    sys.stderr.write("fake hive: unsupported %r\n" % (argv,))
    sys.exit(1)
EOF

# ---------------------------------------------------------------- 密钥 / 频道
KEY=$TMP/bridge.key
"$PY" -c "import secrets,sys; open(sys.argv[1],'w').write(secrets.token_hex(32)+'\n')" "$KEY"
chmod 600 "$KEY"
SECRET=$(cat "$KEY")
CHANNEL=11111111-2222-4333-8444-555555555555
STATE=$TMP/state
LOG=$TMP/log
mkdir -p "$LOG"

# ---------------------------------------------------------------- 假 relay
EVENTS=$TMP/relay-events.jsonl
PORTFILE=$TMP/relay.port
if [ "${D3_REAL_RELAY:-0}" = "1" ]; then
  RELAY=${BUZZ_RELAY_URL:?D3_REAL_RELAY=1 需要 BUZZ_RELAY_URL}
  say "使用真 relay：$RELAY（本脚本不清理 relay 侧数据）"
else
  "$PY" "$ROOT/scripts/d3_fake_relay.py" --port-file "$PORTFILE" --events-file "$EVENTS" \
      > "$LOG/relay.out" 2> "$LOG/relay.err" &
  RELAY_PID=$!
  i=0
  while [ ! -f "$PORTFILE" ] && [ $i -lt 100 ]; do
    sleep 0.1
    i=$((i + 1))
  done
  [ -f "$PORTFILE" ] || fail "fake relay 没起来（见 $LOG/relay.err）"
  RELAY="http://127.0.0.1:$(cat "$PORTFILE")"
  say "fake relay：$RELAY"
fi

run_bridge() {
  # $1 = 输出前缀；其余参数原样给 bridge
  prefix=$1
  shift
  HIVE_DIR="$HIVEDIR" PROJECT=hiveteam BRIDGE_STATE_DIR="$STATE" \
  BUZZ_CHANNEL_UUID="$CHANNEL" BUZZ_NSEC_FILE="$KEY" BUZZ_RELAY_URL="$RELAY" \
  BUZZ_BIN="$BUZZ" PYTHON_BIN="$PY" \
    "$PY" "$ROOT/bridge/hive_buzz_bridge.py" "$@" \
      > "$LOG/$prefix.out" 2> "$LOG/$prefix.err" || return 1
}

count_relay_events() {
  if [ -f "$EVENTS" ]; then wc -l < "$EVENTS" | tr -d ' '; else echo 0; fi
}

count_ledger_events() {
  "$PY" - "$STATE/ledger.json" <<'EOF'
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print(0)
    raise SystemExit(0)
print(sum(1 for e in data.get("events", {}).values() if e.get("status") == "published"))
EOF
}

# ---------------------------------------------------------------- 1. dry-run
say "1/4 dry-run"
run_bridge dry --dry-run || fail "dry-run 退出码非 0（见 $LOG/dry.err）"
LINES=$(grep -c . "$LOG/dry.out" || true)
[ "$LINES" -ge 1 ] || fail "dry-run 没有输出事件"
"$PY" - "$LOG/dry.out" <<'EOF' || exit 1
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1], encoding="utf-8") if line.strip()]
assert rows, "dry-run 输出为空"
for row in rows:
    for key in ("event", "kind", "idem", "event_id", "tags", "content"):
        assert key in row, "dry-run 输出缺 %s" % key
    assert row["kind"] in (45001, 45003), row["kind"]
    assert row["content"]["idem"] == row["idem"]
print("dry-run OK：%d 条待发事件" % len(rows))
EOF

# ---------------------------------------------------------------- 2. 真发
say "2/4 真发（buzz-cli 签名）"
run_bridge publish1 || fail "首次投递失败（见 $LOG/publish1.err）"
FIRST=$(count_relay_events)
LEDGER1=$(count_ledger_events)
[ "$FIRST" -ge 1 ] || fail "relay 没收到任何事件"
[ "$FIRST" = "$LEDGER1" ] || fail "relay 收到 $FIRST 条，账本记了 $LEDGER1 条，不一致"
say "   relay=$FIRST 条，账本=$LEDGER1 条"

# ---------------------------------------------------------------- 3. 重跑幂等
say "3/4 立刻重跑（应 0 新增）"
run_bridge publish2 || fail "第二次投递失败（见 $LOG/publish2.err）"
SECOND=$(count_relay_events)
[ "$SECOND" = "$FIRST" ] || fail "重跑产生了重复事件：$FIRST → $SECOND"
skip_hits=$(grep -c "already_created" "$LOG/publish2.err" || true)
[ "$skip_hits" -ge 1 ] || fail "重跑日志里没有 already_created 跳过记录"
say "   重跑后仍是 $SECOND 条（already_created × $skip_hits）"

# ---------------------------------------------------------------- 4. 密钥不外泄 + id 一致
say "4/4 密钥不外泄 / event id 一致"
for f in "$LOG"/*.err "$LOG"/*.out "$STATE/ledger.json"; do
  [ -f "$f" ] || continue
  if grep -F -q "$SECRET" "$f"; then
    fail "私钥出现在 $f"
  fi
done
if grep -q "注意：" "$LOG/publish1.err"; then
  fail "bridge 本地算的 event id 与 relay 回的不一致（见 $LOG/publish1.err）"
fi

say "PASS：dry-run ≥1 条；真发 $FIRST 条；重跑 0 新增；密钥未落日志"
