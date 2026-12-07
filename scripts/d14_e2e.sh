#!/bin/sh
# D14 P2 端到端串测：现场发一张卡，计时到 created→claimed→approved→landed
# 四类事件全部出现在 task-<tid> 频道 + hive-audit 镜像齐全。
#
# 只在 fb98 本地 relay 上跑（D14 卡面口径）：relay 由 BUZZ_RELAY_URL 指定。
# 用法：REPO=/path/to/hiveteam sh scripts/d14_e2e.sh
set -eu

REPO=${REPO:-$(cd "$(dirname "$0")/.." && pwd)}
BASE=${BASE:-/tmp/t0667}
# 每次跑用唯一 tid：relay 允许同名频道，固定 tid 会复用上一轮频道、读回旧事件
TID=${TID:-T-9$(printf '%03d' $(( $(date +%s) % 1000 )))}
export TID
AGENT=${D6_AGENT_ID:-doubao-win}
BUZZ=${BUZZ_BIN:-/home/workbuddy/buzz/target/release/buzz}
KEYS=${D14_KEYS:-/home/skywalk/.hiveteam/keys}

# relay / 代理（fb98 本机 relay 走 nginx 反代）
export BUZZ_RELAY_URL=${BUZZ_RELAY_URL:-http://192.168.0.88:8443}
export HTTP_PROXY=${HTTP_PROXY:-http://127.0.0.1:19844}
export http_proxy=$HTTP_PROXY
export NO_PROXY= no_proxy=

export HIVE_DIR="$BASE/hive"
export PROJECT=hiveteam
export BRIDGE_STATE_DIR="$BASE/state"
export BUZZ_BIN="$BUZZ"
export D6_HUMAN_KEY_FILE="$KEYS/d6-human.key"
export D6_AGENT_KEY_FILE="$KEYS/d6-agent.key"
export D6_BRIDGE_KEY_FILE="$KEYS/d6-bridge.key"
export D6_AGENT_ID="$AGENT"
export PYTHONPATH="$BASE/repo/bridge"

rm -rf "$BASE"
mkdir -p "$BASE/repo" "$BASE/hive/tasks/hiveteam" "$BASE/state"
cp -R "$REPO/bridge" "$BASE/repo/bridge"
cp -R "$REPO/contracts" "$BASE/repo/contracts"
rm -rf "$BASE/repo/bridge/__pycache__" "$BASE/repo/bridge/.state"

NOW=$(date -u +%Y-%m-%dT%H:%M:%S+00:00)
cat > "$BASE/hive/tasks/hiveteam/$TID.md" <<CARD
---
id: $TID
title: D14 闭环验收冒烟卡
repo: hiveteam
state: ready
owner: null
agent: null
project: hiveteam
series: smoke
priority: P1
needs:
  - code
paths:
  - docs
verify:
  - test -f docs/x.md
depends_on: []
timeout_minutes: 60
created: $NOW
---
# D14 闭环验收冒烟卡
CARD

# 测试用 hive CLI 桩：只提供 bridge 需要的读/写子命令，不碰真集群
cat > "$BASE/hive/hive.py" <<'PY'
import json, os, sys, time

BASE = os.path.dirname(os.path.abspath(__file__))
TASKS = os.path.join(BASE, "tasks", "hiveteam")
STATE = os.path.join(os.path.dirname(BASE), "state")

def out(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))
    sys.exit(0)

def card_path(tid):
    return os.path.join(TASKS, tid + ".md")

def read_card(tid):
    p = card_path(tid)
    fields = {"id": tid, "state": "ready", "owner": "", "title": "", "repo": "hiveteam",
              "series": "smoke", "finished_at": ""}
    if not os.path.isfile(p):
        return fields
    for line in open(p, encoding="utf-8"):
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if k in fields:
            fields[k] = "" if v == "null" else v
    return fields

def write_state(tid, state, owner):
    p = card_path(tid)
    lines = open(p, encoding="utf-8").read().splitlines()
    out_lines = []
    for line in lines:
        if line.startswith("state:"):
            out_lines.append("state: " + state)
        elif line.startswith("owner:"):
            out_lines.append("owner: " + owner)
        else:
            out_lines.append(line)
    open(p, "w", encoding="utf-8").write("\n".join(out_lines) + "\n")

def read_json(name, default):
    p = os.path.join(STATE, name)
    if not os.path.isfile(p):
        return default
    try:
        return json.load(open(p, encoding="utf-8"))
    except ValueError:
        return default

args = sys.argv[1:]
if args[:1] == ["--dir"]:
    args = args[2:]

if args[:2] == ["task", "list"]:
    tids = sorted(x[:-3] for x in os.listdir(TASKS) if x.endswith(".md"))
    rows = []
    for tid in tids:
        c = read_card(tid)
        rows.append({"id": tid, "state": c["state"], "card_state": c["state"],
                     "owner": c["owner"], "result": "", "title": c["title"],
                     "repo": c["repo"], "series": c["series"],
                     "finished_at": c["finished_at"]})
    out(rows)

if args[:2] == ["lease", "list"]:
    out(read_json("lease.json", {}))

if args[:1] == ["status"]:
    lease = read_json("lease.json", {})
    rows = []
    for tid, e in lease.items():
        rows.append({"id": tid, "lease_id": e.get("lease_id"), "lease_until": e.get("lease_until"),
                     "claimed_at": e.get("claimed_at"), "claim_agent": e.get("agent"),
                     "owner": e.get("owner")})
    out(rows)

if args[:1] == ["result"]:
    out(read_json("result.json", {}))

if args[:1] == ["take"]:
    tid = args[-1]
    agent = args[args.index("--agent") + 1] if "--agent" in args else ""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    lease = read_json("lease.json", {})
    lease[tid] = {"task_id": tid, "lease_id": "ab" * 32, "lease_until": "2099-01-01T00:00:00Z",
                  "claimed_at": now, "agent": agent, "owner": agent}
    open(os.path.join(STATE, "lease.json"), "w", encoding="utf-8").write(
        json.dumps(lease, ensure_ascii=False))
    write_state(tid, "claimed", agent)
    out({"ok": True})

if args[:2] == ["chat", "post"]:
    open(os.path.join(STATE, "chat.log"), "a", encoding="utf-8").write(" ".join(args) + "\n")
    out({"ok": True})

out({})
PY

# 预置 result（审批要带 commit/checks；真实流程里这是提交产物）
python3 - "$TID" <<'PY'
import json, sys
json.dump({"branch": "task/%s" % sys.argv[1], "head": "c" * 40,
           "verify": [{"cmd": "python3 -m pytest -q bridge/tests contracts", "code": 0}]},
          open("/tmp/t0667/state/result.json", "w"))
PY

T0=$(date +%s)
echo "T0=$T0 ($(date -u +%H:%M:%S))"
python3 -m hive_buzz_bridge --watch --interval 2 > "$BASE/daemon.log" 2>&1 &
PID=$!
trap 'kill -TERM "$PID" 2>/dev/null || true' EXIT INT TERM

ledger_get() {
    python3 - "$@" <<'PY'
import json, os, sys
data = json.load(open("/tmp/t0667/state/ledger.json"))
for expr in sys.argv[1:]:
    cur = data
    for part in expr.split("."):
        cur = cur[part]
    print(cur)
PY
}

wait_for() {
    desc=$1; shift
    i=0
    while [ "$i" -lt 150 ]; do
        if python3 - "$@" <<'PY'
import json, os, sys
ledger = json.load(open("/tmp/t0667/state/ledger.json"))
card = ledger["cards"][os.environ["TID"]]
counts = card.get("counts", {})
want = sys.argv[1:]
for ev in want:
    if counts.get("card." + ev, 0) < 1:
        sys.exit(1)
PY
        then
            echo "OK  $desc"
            return 0
        fi
        i=$((i + 1))
        sleep 2
    done
    echo "TIMEOUT $desc" >&2
    tail -30 "$BASE/daemon.log" >&2
    exit 1
}

# 1) created：bridge 自动建私有频道并投影
wait_for "card.created" created
CH=$(ledger_get "cards.$TID.channel")
ROOT=$(ledger_get "cards.$TID.root_id")

# agent 先入频道（D9 口径：人 owner + agent member），再发认领请求
BUZZ_PRIVATE_KEY=$(cat "$D6_BRIDGE_KEY_FILE") "$BUZZ" --format json channels add-member \
    --channel "$CH" --pubkey "$(python3 -c '
import sys; sys.path.insert(0, "/tmp/t0667/repo/bridge")
import hive_buzz_bridge as b
print(b.pubkey_from_secret(open("/home/skywalk/.hiveteam/keys/d6-agent.key").read().strip()))')" \
    --role member >/dev/null

echo "claim post $(date +%s)"
BUZZ_PRIVATE_KEY=$(cat "$D6_AGENT_KEY_FILE") "$BUZZ" --format json messages send \
    --channel "$CH" --kind 9 --content "claim $TID" >/dev/null

# 2) claimed：bridge 收认领 → 桩 hive take → agent 签 card.claimed
wait_for "card.claimed" claimed

# 3) approved：人对线程根投 👍 → bridge 发人签 card.approved + 回写留言
echo "approve react $(date +%s)"
BUZZ_PRIVATE_KEY=$(cat "$D6_HUMAN_KEY_FILE") "$BUZZ" --format json reactions add \
    --event "$ROOT" --emoji "👍" >/dev/null
wait_for "card.approved" approved

# 4) landed：提交结果 + 卡面 done → bridge 发 bridge 签 card.landed
python3 - "$TID" <<'PY'
import json, sys, time
p = "/tmp/t0667/hive/tasks/hiveteam/%s.md" % sys.argv[1]
s = open(p, encoding="utf-8").read().replace("state: claimed", "state: done", 1)
open(p, "w", encoding="utf-8").write(s)
# landed 的 occurred_at 取 result.finished_at；不补会让 landed 排到 created 旁边
rp = "/tmp/t0667/state/result.json"
result = json.load(open(rp))
result["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
json.dump(result, open(rp, "w"))
PY
wait_for "card.landed" landed

T1=$(date +%s)
ELAPSED=$((T1 - T0))
echo "elapsed=${ELAPSED}s"

# 再跑 3 个周期验证幂等：四类事件各只 1 条
sleep 7
kill -TERM "$PID" 2>/dev/null || true
wait "$PID" || true
trap - EXIT INT TERM

echo "=== 证据链（task channel）==="
export BUZZ_PRIVATE_KEY=$(cat "$D6_HUMAN_KEY_FILE")
"$BUZZ" --format json messages get --channel "$CH" --limit 50 --kinds 45001,45003 > "$BASE/task_events.json"
python3 - "$CH" "$ELAPSED" <<'PY'
import json, sys
rows = json.load(open("/tmp/t0667/task_events.json"))
rows = sorted(rows, key=lambda r: int(r.get("created_at") or 0))
events = [json.loads(r["content"]) for r in rows]
names = [e["event"] for e in events]
kinds = [e["actor"]["kind"] for e in events]
print("events:", names)
print("signers:", kinds)
assert names == ["card.created", "card.claimed", "card.approved", "card.landed"], names
assert kinds == ["human", "agent", "human", "bridge"], kinds
assert int(sys.argv[2]) < 300, "超 5 分钟"
print("CHAIN_OK 四种事件齐全、签名者正确、耗时 <300s")
PY

echo "=== 审计镜像 ==="
AUDIT_CH=$(ledger_get "audit.channel")
"$BUZZ" --format json messages get --channel "$AUDIT_CH" --limit 100 --kinds 45001,45003 > "$BASE/audit_events.json"
python3 - "$TID" <<'PY'
import json, os, sys
task_rows = json.load(open("/tmp/t0667/task_events.json"))
task_rows = sorted(task_rows, key=lambda r: int(r.get("created_at") or 0))
task = [(r["id"], json.loads(r["content"])) for r in task_rows]
audit_rows = json.load(open("/tmp/t0667/audit_events.json"))
audit_rows = sorted(audit_rows, key=lambda r: int(r.get("created_at") or 0))
audit = [json.loads(r["content"]) for r in audit_rows]
tid = sys.argv[1]
audit = [e for e in audit if e.get("event") == "card.audit" and e.get("tid") == tid]
print("audit:", [(e["card"]["source_event"], e["card"]["mirror_of"][:16]) for e in audit])
assert len(audit) == 4, "审计镜像应为 4 条，实际 %d" % len(audit)
assert [e["card"]["mirror_of"] for e in audit] == [i for i, _ in task], "mirror_of 与原事件 id 不对齐"
assert [e["card"]["source_event"] for e in audit] == [c["event"] for _, c in task]
print("AUDIT_OK 4 条镜像全部可回溯、顺序一致")
PY

echo "=== 幂等 ==="
python3 - <<'PY'
import json, os
ledger = json.load(open("/tmp/t0667/state/ledger.json"))
counts = ledger["cards"][os.environ["TID"]]["counts"]
print("counts:", counts)
assert counts == {"card.created": 1, "card.claimed": 1,
                  "card.approved": 1, "card.landed": 1}, counts
print("IDEMPOTENT_OK 四类事件各 1 条，重跑无重复")
PY

echo "D14_E2E_PASS elapsed=${ELAPSED}s"
