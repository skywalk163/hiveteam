#!/bin/sh
# D1 新鲜度采样薄壳：cron 每分钟跑一次，落一行 data_age_s 到 freshness_samples.jsonl。
#
# cron（ECS）：
#   * * * * * /home/workbuddy/dashboard-p3/scripts/sample_freshness.sh >/dev/null 2>&1
#
# 口径在 scripts/sample_freshness.py 里（复用 healthcheck.py），这里只管「别叠、别吵」。
# 可覆盖：DASHBOARD_ROOT（默认 /home/workbuddy/dashboard-p3）、DASHBOARD_SAMPLE_KEEP（默认 10080）

set -u
ROOT=${DASHBOARD_ROOT:-/home/workbuddy/dashboard-p3}
KEEP=${DASHBOARD_SAMPLE_KEEP:-10080}
DASH_PY=${DASHBOARD_PYTHON:-python3}

exec 8>/tmp/hiveteam-sample.lock
flock -n 8 || exit 0

"$DASH_PY" "$ROOT/scripts/sample_freshness.py" \
    --status-file "$ROOT/status.json" \
    --samples "$ROOT/freshness_samples.jsonl" \
    --keep "$KEEP" >/dev/null 2>&1
exit 0