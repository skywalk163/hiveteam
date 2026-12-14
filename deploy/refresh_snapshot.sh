#!/bin/sh
# 看板快照刷新（D1「灯」的落地版）：拉最新协调仓 -> 生成 status.json -> 校验 -> 原子替换。
#
# 设计口径：
#   * 拉同步失败不阻断出数（用上一版镜像继续），但会在 refresh.log 留 [warn]；
#   * 出数或 JSON 校验失败时**保留旧快照**，让 data_age_s 诚实变红，而不是拿旧数据假装新鲜；
#   * 用 flock 防止上一轮没跑完就叠下一轮。
#
# 用法（ECS 上，cron 每 5 分钟）：
#   */5 * * * * /home/workbuddy/dashboard-p3/scripts/refresh_snapshot.sh >/dev/null 2>&1
#
# 可覆盖的环境变量：DASHBOARD_ROOT（默认 /home/workbuddy/dashboard-p3）、HIVE_REPO_URL。

set -u
ROOT=${DASHBOARD_ROOT:-/home/workbuddy/dashboard-p3}
HIVE_REPO_URL=${HIVE_REPO_URL:-https://github.com/skywalk163/hive.git}
LOG="$ROOT/refresh.log"

exec 9>/tmp/hiveteam-refresh.lock
flock -n 9 || exit 0

cd "$ROOT/hive" || exit 1

if git fetch --depth 1 "$HIVE_REPO_URL" main >>"$LOG" 2>&1; then
  git reset --hard FETCH_HEAD >>"$LOG" 2>&1 || exit 1
else
  echo "[warn] $(date -Is) git fetch 失败，用上一版镜像继续" >>"$LOG"
fi

HIVE_SYNC_NO_AUTOSYNC=1 python3 hive.py --dir . status --json > /tmp/status.new.json 2>>"$LOG" \
  || { echo "[warn] $(date -Is) status 生成失败" >>"$LOG"; exit 1; }

python3 -c 'import json; d=json.load(open("/tmp/status.new.json")); assert isinstance(d, list) and d and d[0].get("id")' >>"$LOG" 2>&1 \
  || { echo "[warn] $(date -Is) JSON 校验失败" >>"$LOG"; exit 1; }

mv /tmp/status.new.json "$ROOT/status.json"
echo "[ok] $(date -Is) 快照已更新 $(wc -c < "$ROOT/status.json" | tr -d " ") bytes" >>"$LOG"
