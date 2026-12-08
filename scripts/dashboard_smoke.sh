#!/usr/bin/env bash
# T-0677 看板端到端自测：起后端 → /api/summary → 同源 HTML → SSE 收事件。
#
# 用法：
#   bash scripts/dashboard_smoke.sh
#   DASHBOARD_SMOKE_STATUS_FILE=/path/to/status.json bash scripts/dashboard_smoke.sh
#
# 判据：全部通过 rc=0；任一步失败即打印失败点并 rc!=0。
# 数据源优先级：
#   1) $DASHBOARD_SMOKE_STATUS_FILE（外部指定）；
#   2) 找到协调仓 hive.py（$HIVE_DIR / 同级 hive / ~/dswork/hive）→ 现跑 hive status --json（约 65s）；
#   3) scripts/dashboard-smoke-status.json（从 2026-12-08 真实 557 卡快照裁剪，离线可跑）。
# 静态页由同一个 API 进程以 --web-dir 提供，和线上 Caddy 的同域部署等价。
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PY=${PYTHON:-python3}
PORT=${DASHBOARD_SMOKE_PORT:-18099}
HOST=127.0.0.1
BASE="http://$HOST:$PORT"
LOG=$(mktemp /tmp/dashboard-smoke-log.XXXXXX)
STATUS_TMP=""
STATUS_FILE=${DASHBOARD_SMOKE_STATUS_FILE:-}
MODE="fixture"
FETCH_SECONDS=0

cleanup() {
  if [ -n "${PID:-}" ]; then
    kill "$PID" 2>/dev/null || true
    wait "$PID" 2>/dev/null || true
  fi
  [ -z "$STATUS_TMP" ] || rm -f "$STATUS_TMP"
  rm -f "$LOG"
}
trap cleanup EXIT INT TERM

find_hive_dir() {
  if [ -n "${HIVE_DIR:-}" ] && [ -f "$HIVE_DIR/hive.py" ]; then
    printf '%s\n' "$HIVE_DIR"
    return 0
  fi
  if [ -f "$ROOT/../hive/hive.py" ]; then
    (CDPATH= cd -- "$ROOT/../hive" && pwd)
    return 0
  fi
  if [ -f "$HOME/dswork/hive/hive.py" ]; then
    printf '%s\n' "$HOME/dswork/hive"
    return 0
  fi
  return 1
}

if [ -z "$STATUS_FILE" ]; then
  HIVE_DIR_FOUND=$(find_hive_dir || true)
  if [ -n "$HIVE_DIR_FOUND" ]; then
    STATUS_TMP=$(mktemp /tmp/dashboard-smoke-status.XXXXXX.json)
    STATUS_FILE=$STATUS_TMP
    echo "[smoke] 数据源：真实 hive status（$HIVE_DIR_FOUND），取数中…"
    START=$SECONDS
    # hive status 按 cwd 找协调仓，必须显式 --dir；否则从 worktree 跑出 [] 空快照。
    HIVE_SYNC_NO_AUTOSYNC=1 PYTHONUNBUFFERED=1 \
      "$PY" "$HIVE_DIR_FOUND/hive.py" --dir "$HIVE_DIR_FOUND" status --json > "$STATUS_FILE"
    FETCH_SECONDS=$((SECONDS - START))
    MODE=real
  else
    STATUS_FILE="$ROOT/scripts/dashboard-smoke-status.json"
    echo "[smoke] 数据源：真实快照裁剪 fixture（未找到协调仓 hive.py）"
  fi
fi
[ -f "$STATUS_FILE" ] || { echo "[smoke] FAIL 状态文件不存在：$STATUS_FILE" >&2; exit 1; }

echo "[smoke] 启动看板服务：$BASE (source=$MODE, fetch=${FETCH_SECONDS}s)"
"$PY" "$ROOT/scripts/dashboard_api.py" --serve \
  --host "$HOST" --port "$PORT" --status-file "$STATUS_FILE" \
  --web-dir "$ROOT/web" --no-cache --ttl 3600 --refresh 3600 \
  --stream-interval 1 --first-wait 20 -v > "$LOG" 2>&1 &
PID=$!

# 等服务起来：只读 healthz，不 sleep 循环重试取数。
"$PY" - "$BASE" <<'PY' || { echo "[smoke] FAIL 服务未就绪，日志：" >&2; cat "$LOG" >&2; exit 1; }
import json, sys, time, urllib.request
base = sys.argv[1]
deadline = time.time() + 25
while time.time() < deadline:
    try:
        with urllib.request.urlopen(base + "/api/healthz", timeout=2) as r:
            payload = json.loads(r.read().decode("utf-8"))
            if r.status == 200 and payload.get("snapshot"):
                raise SystemExit(0)
    except Exception:
        time.sleep(0.25)
raise SystemExit(1)
PY

set +e
"$PY" - "$BASE" "$MODE" "$FETCH_SECONDS" <<'PY'
import json
import sys
import time
import urllib.error
import urllib.request

base, mode, fetch_s = sys.argv[1], sys.argv[2], sys.argv[3]
ORIGIN = "http://127.0.0.1:9999"
failures = []


def check(name, ok, detail=""):
    print("[smoke] %s %s%s" % ("PASS" if ok else "FAIL", name, (" — " + detail) if detail else ""))
    if not ok:
        failures.append(name)


def get(path, headers=None, timeout=45):
    req = urllib.request.Request(base + path, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.headers, r.read()


# 1) /api/summary 关键字段
try:
    code, headers, body = get("/api/summary", {"Origin": ORIGIN})
    summary = json.loads(body.decode("utf-8"))
    check("GET /api/summary = 200", code == 200)
    key_fields = ["generated_at", "counts", "today", "cards", "agents", "series", "sync", "events", "meta"]
    missing = [k for k in key_fields if k not in summary]
    check("summary 关键字段齐全", not missing, "缺：" + ",".join(missing) if missing else ",".join(key_fields))
    counts = summary.get("counts") or {}
    total = counts.get("total", 0)
    check("真实规模总量", isinstance(total, int) and total >= 500, "total=%s done=%s" % (total, counts.get("done")))
    check("卡片/agent/事件已聚合",
          isinstance(summary.get("cards"), list) and bool(summary.get("cards"))
          and isinstance(summary.get("agents"), list)
          and isinstance(summary.get("events"), list),
          "cards=%d agents=%d events=%d" % (len(summary.get("cards") or []),
                                             len(summary.get("agents") or []),
                                             len(summary.get("events") or [])))
    check("同源 CORS 头正确（无需跨域）",
          headers.get("Access-Control-Allow-Origin") in (ORIGIN, "*"),
          str(headers.get("Access-Control-Allow-Origin")))
except Exception as exc:
    check("GET /api/summary", False, "%s: %s" % (type(exc).__name__, exc))

# 2) 同源 HTML 与示例数据
try:
    code, _headers, body = get("/dashboard")
    html = body.decode("utf-8")
    hooks = ["蜂巢任务看板", 'id="kpiToday"', 'id="col-running"',
             'summary: "/api/summary"', 'stream: "/api/stream"',
             "暂时没有卡在跑", "暂无活动记录"]
    missing = [h for h in hooks if h not in html]
    check("GET /dashboard 含关键元素", code == 200 and not missing,
          "缺：" + ",".join(missing) if missing else "%d 字节" % len(body))
    code2, _, sample = get("/sample-summary.json")
    check("fallback 示例数据同源可读", code2 == 200 and "counts" in sample.decode("utf-8"))
except Exception as exc:
    check("GET /dashboard", False, "%s: %s" % (type(exc).__name__, exc))

# 3) SSE：至少收一帧，并统计推送间隔
try:
    t0 = time.time()
    stamps = []
    payload_ok = False
    with urllib.request.urlopen(base + "/api/stream", timeout=12) as stream:
        while time.time() - t0 < 12 and len(stamps) < 2:
            line = stream.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if not text.startswith("data:"):
                continue
            data = json.loads(text[5:].strip())
            stamps.append(time.time())
            if isinstance(data, dict) and ("summary" in data or data.get("type") == "heartbeat"):
                payload_ok = True
    check("SSE 至少收到 1 个事件", bool(stamps) and payload_ok,
          "帧数=%d 格式OK=%s" % (len(stamps), payload_ok))
    if len(stamps) >= 2:
        check("SSE 推送间隔可测", stamps[1] - stamps[0] < 6,
              "%.2fs" % (stamps[1] - stamps[0]))
except Exception as exc:
    check("GET /api/stream", False, "%s: %s" % (type(exc).__name__, exc))

print("[smoke] 数据源=%s hive取数=%ss" % (mode, fetch_s))
if failures:
    print("[smoke] FAILED：%s" % ", ".join(failures), file=sys.stderr)
    raise SystemExit(1)
print("[smoke] ALL PASS rc=0")
PY
RC=$?
if [ "$RC" -ne 0 ]; then
  echo "[smoke] 服务端日志（便于定位）：" >&2
  tail -30 "$LOG" >&2 || true
fi
exit "$RC"
