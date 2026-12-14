#!/bin/sh
# D1 告警薄壳：cron 每 5 分钟跑一次 healthcheck，只在「级别变化」时写 alert.log。
#
# 为什么去重：快照真挂了会一直红，每 5 分钟刷一行等于把日志变成噪声，人就不看了。
# 只记一次进入 warn/critical，恢复时记一行 [recover]。
#
# cron（ECS）：
#   */5 * * * * /home/workbuddy/dashboard-p3/scripts/healthcheck_cron.sh >/dev/null 2>&1
#
# 可覆盖：DASHBOARD_ROOT（默认 /home/workbuddy/dashboard-p3）

set -u
ROOT=${DASHBOARD_ROOT:-/home/workbuddy/dashboard-p3}
DASH_PY=${DASHBOARD_PYTHON:-python3}
LOG="$ROOT/alert.log"
STATE="$ROOT/.alert_state"

exec 7>/tmp/hiveteam-alert.lock
flock -n 7 || exit 0

OUT=$("$DASH_PY" "$ROOT/scripts/healthcheck.py" --status-file "$ROOT/status.json" --json 2>/dev/null)
RC=$?
LEVEL=$(printf '%s' "$OUT" | "$DASH_PY" -c 'import sys,json;print(json.load(sys.stdin).get("level","critical"))' 2>/dev/null)
[ -n "$LEVEL" ] || LEVEL=critical

PREV=$(cat "$STATE" 2>/dev/null | tr -d ' \n')
[ -n "$PREV" ] || PREV=ok

if [ "$LEVEL" != "ok" ]; then
    if [ "$LEVEL" != "$PREV" ]; then
        printf '[%s] %s rc=%s %s\n' "$LEVEL" "$(date -Is)" "$RC" "$OUT" >>"$LOG"
    fi
elif [ "$PREV" != "ok" ]; then
    printf '[recover] %s 快照龄期回到 ok（上一条 %s）%s\n' "$(date -Is)" "$PREV" "$OUT" >>"$LOG"
fi

printf '%s' "$LEVEL" >"$STATE"

# 日志自截断（超过 2000 行留最后 1000 行），与 refresh.log 同一套口径
if [ -f "$LOG" ]; then
    _lines=$(wc -l < "$LOG" 2>/dev/null | tr -d ' ')
    case "$_lines" in
        ''|*[!0-9]*) ;;
        *) [ "$_lines" -gt 2000 ] && tail -n 1000 "$LOG" > "$LOG.tmp" 2>/dev/null && mv "$LOG.tmp" "$LOG" ;;
    esac
fi
exit 0