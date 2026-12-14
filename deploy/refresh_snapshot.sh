#!/bin/sh
# 看板快照刷新（D1「灯」的落地版）：拉最新协调仓 -> 生成 status.json -> 校验 -> 原子替换。
#
# 设计口径（T-0872 起）：
#   * 抓取与出数解耦：出数每轮跑（cron 5 分钟），git fetch 每 DASHBOARD_FETCH_SECONDS（默认 900s）才跑一次；
#   * 拉同步失败不阻断出数（用上一版镜像继续），但会在 refresh.log 留 [warn]；
#   * 出数或 JSON 校验失败时**保留旧快照**，让 data_age_s 诚实变红，而不是拿旧数据假装新鲜；
#   * 内容没变就不落盘（sha256 比较），只记一行 [skip]，省写放大；
#   * refresh.log 自截断（超过 DASHBOARD_LOG_LINES 保留最后 1000 行），不依赖 logrotate；
#   * 用 flock 防止上一轮没跑完就叠下一轮。
#
# 用法（ECS 上，cron 每 5 分钟）：
#   */5 * * * * /home/workbuddy/dashboard-p3/scripts/refresh_snapshot.sh >/dev/null 2>&1
#
# 可覆盖的环境变量：
#   DASHBOARD_ROOT（默认 /home/workbuddy/dashboard-p3）
#   HIVE_REPO_URL（默认 https://github.com/skywalk163/hive.git）
#   DASHBOARD_FETCH_SECONDS（默认 900）、DASHBOARD_LOG_LINES（默认 2000）
#   DASHBOARD_FETCH_TIMEOUT（默认 45，秒；抓取超时即当失败，用旧镜像继续）
#   DASHBOARD_PYTHON（默认 python3）

set -u
ROOT=${DASHBOARD_ROOT:-/home/workbuddy/dashboard-p3}
HIVE_REPO_URL=${HIVE_REPO_URL:-https://github.com/skywalk163/hive.git}
FETCH_SECONDS=${DASHBOARD_FETCH_SECONDS:-900}
FETCH_TIMEOUT=${DASHBOARD_FETCH_TIMEOUT:-45}
LOG_LINES=${DASHBOARD_LOG_LINES:-2000}
DASH_PY=${DASHBOARD_PYTHON:-python3}
LOG="$ROOT/refresh.log"
FETCH_STAMP="$ROOT/.last_fetch"
HASH_FILE="$ROOT/.status.sha256"
NEW="/tmp/status.new.json"

trim_log() {
    [ -f "$LOG" ] || return 0
    _lines=$(wc -l < "$LOG" 2>/dev/null | tr -d ' ')
    case "$_lines" in
        ''|*[!0-9]*) return 0 ;;
    esac
    if [ "$_lines" -gt "$LOG_LINES" ]; then
        tail -n 1000 "$LOG" > "$LOG.tmp" 2>/dev/null && mv "$LOG.tmp" "$LOG"
    fi
}

exec 9>/tmp/hiveteam-refresh.lock
flock -n 9 || exit 0

cd "$ROOT/hive" || exit 1

# ------------------------------------------------------------------ 抓取 ------
NOW=$(date +%s)
LAST_FETCH=0
if [ -f "$FETCH_STAMP" ]; then
    LAST_FETCH=$(cat "$FETCH_STAMP" 2>/dev/null | tr -d ' ')
    case "$LAST_FETCH" in
        ''|*[!0-9]*) LAST_FETCH=0 ;;
    esac
fi

do_fetch() {
    # 抓取必须带超时：实测碰到过 git-remote-http 挂死，锁被占住后 cron 轮轮空转。
    if command -v timeout >/dev/null 2>&1; then
        timeout "$FETCH_TIMEOUT" git fetch --depth 1 "$HIVE_REPO_URL" main
    else
        git fetch --depth 1 "$HIVE_REPO_URL" main
    fi
}

if [ $((NOW - LAST_FETCH)) -lt "$FETCH_SECONDS" ]; then
    echo "[skip-fetch] $(date -Is) 距上次抓取不足 ${FETCH_SECONDS}s，用当前镜像出数" >>"$LOG"
else
    if do_fetch >>"$LOG" 2>&1; then
        git reset --hard FETCH_HEAD >>"$LOG" 2>&1 || exit 1
    else
        echo "[warn] $(date -Is) git fetch 失败或超时（>${FETCH_TIMEOUT}s），用上一版镜像继续" >>"$LOG"
    fi
    # 无论成败都记「这次尝试」：否则抓取一直失败时会每 5 分钟重试一次，白占锁 45s
    echo "$NOW" > "$FETCH_STAMP"
fi

# ------------------------------------------------------------------ 出数 ------
HIVE_SYNC_NO_AUTOSYNC=1 "$DASH_PY" hive.py --dir . status --json > "$NEW" 2>>"$LOG" \
    || { echo "[warn] $(date -Is) status 生成失败" >>"$LOG"; exit 1; }

"$DASH_PY" -c 'import json; d=json.load(open("/tmp/status.new.json")); assert isinstance(d, list) and d and d[0].get("id")' >>"$LOG" 2>&1 \
    || { echo "[warn] $(date -Is) JSON 校验失败" >>"$LOG"; exit 1; }

# ------------------------------------------------------------------ 落盘 ------
# 稳定性哈希：status 里 `sync_health.next_t2_at` / `lsdb_seq` 每轮都变（元数据计数器），
# 刨掉它们再算 sha256，才判得出「卡面内容到底变没变」。
HASH=$("$DASH_PY" - <<'PY' 2>/dev/null
import hashlib, json
d = json.load(open("/tmp/status.new.json"))
for card in d:
    sh = card.get("sync_health")
    if isinstance(sh, dict):
        sh.pop("next_t2_at", None)
        sh.pop("lsdb_seq", None)
print(hashlib.sha256(json.dumps(d, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest())
PY
)

if [ -n "$HASH" ] && [ -f "$HASH_FILE" ] && [ "$(cat "$HASH_FILE" 2>/dev/null)" = "$HASH" ]; then
    rm -f "$NEW"
    echo "[skip] $(date -Is) 内容未变（sha256 $HASH），不落盘" >>"$LOG"
else
    mv "$NEW" "$ROOT/status.json"
    [ -n "$HASH" ] && echo "$HASH" > "$HASH_FILE"
    echo "[ok] $(date -Is) 快照已更新 $(wc -c < "$ROOT/status.json" | tr -d ' ') bytes" >>"$LOG"
fi

trim_log
