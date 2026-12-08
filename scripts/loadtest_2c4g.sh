#!/bin/sh
# T-0724 / P4：2C4G 资源画像与轻量 SSE 压测
#
# 用途：给「六件套」（relay + Postgres + Redis + MinIO + dashboard-api + Caddy）
#       在 2 核 4G 上的内存占用画一张可复验的表，判据取计划 §4 的「内存峰值 < 3G」。
#
# 用法：
#   bash scripts/loadtest_2c4g.sh --report-only   # 只读当前快照，不做压测（验收命令）
#   bash scripts/loadtest_2c4g.sh                 # 默认 20 条 SSE / 30 秒轻量压测
#   P4_SSE_CONNS=10 P4_SSE_SECONDS=20 bash scripts/loadtest_2c4g.sh
#
# 环境变量（都有默认值，不必设置）：
#   P4_MEM_LIMIT_MIB   判据阈值，单位 MiB（默认 3072 = 3G）
#   P4_BASE_URL        看板站点（默认 https://hiveteam.quye.com）
#   P4_SSE_CONNS       SSE 并发连接数（默认 20，卡面上限）
#   P4_SSE_SECONDS     SSE 持续时间（默认 30 秒，卡面上限）
#   P4_SAMPLE_INTERVAL docker stats 采样间隔秒（默认 2）
#   P4_DOCKER          docker 命令（默认 docker）
#   P4_SNAPSHOT        外部快照文件，格式 name|normal_mib|peak_mib 每行一条；
#                      给定时 --report-only 优先读它，便于把实测原始值存档重放。
#
# 重要约定（不编造数字）：
#   * --report-only 只读取「当前快照」；本机拿不到 docker（CLI 缺失 / daemon 不可达）时，
#     不假装采到数，而是回退到下方嵌人的「上次实测快照」并明确标注来源与采集命令。
#   * 嵌人快照来自 2026-12-08 在生产 ECS 上的真实采样，采集命令见 docs/p4-压测报告.md。
#   * 默认模式做真压测；缺 curl 或缺 docker 时降级为只读快照并说明缺口，绝不用估算值冒充实测。
#
# 退出码：0 = PASS 或已如实标注数据缺口；1 = 实测总峰值 >= 阈值（真 FAIL）

set -u

# ---- 参数 --------------------------------------------------------------- #
THRESHOLD=${P4_MEM_LIMIT_MIB:-3072}
BASE_URL=${P4_BASE_URL:-https://hiveteam.quye.com}
SSE_CONNS=${P4_SSE_CONNS:-20}
SSE_SECONDS=${P4_SSE_SECONDS:-30}
SAMPLE_INTERVAL=${P4_SAMPLE_INTERVAL:-2}
DOCKER=${P4_DOCKER:-docker}
SNAPSHOT_FILE=${P4_SNAPSHOT:-}

MODE=load
for arg in "$@"; do
    case "$arg" in
        --report-only) MODE=report ;;
        -h|--help)
            sed -n '2,30p' "$0"
            exit 0
            ;;
        *)
            printf '未知参数：%s（只认 --report-only / -h）\n' "$arg" >&2
            exit 2
            ;;
    esac
done

# ---- 上次实测快照（嵌人；生产 ECS，2026-12-08T14:37:33Z~14:38:45Z） ------ #
# 采集命令：
#   ssh workbuddy@58.60.231.187 'sudo docker stats --no-stream \
#     --format "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}"'
# 压测：20 条 SSE 连接 / 30 秒，采样 15 次（每 2 秒一次）；/api/summary 15 次全 200。
RECORDED_SNAPSHOT='buzz-prod-caddy-1|16.77|21.03
buzz-prod-dashboard-api-1|54.93|55.47
buzz-prod-minio-1|79.79|79.79
buzz-prod-postgres-1|50.23|50.62
buzz-prod-redis-1|6.47|6.47
buzz-prod-relay-1|14.46|14.49'

# ---- 工具函数 ----------------------------------------------------------- #
docker_ok() {
    command -v "$DOCKER" >/dev/null 2>&1 || return 1
    "$DOCKER" info >/dev/null 2>&1 || return 1
    return 0
}

# 输出 name|mib|cpu；MemUsage 形如 "16.77MiB / 3.779GiB"，只取第一个数。
snapshot_rows() {
    "$DOCKER" stats --no-stream --format '{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}' 2>/dev/null |
        awk -F'|' '
            NF < 3 { next }
            {
                m = $2
                sub(/ .*/, "", m)
                if (m ~ /GiB/)    { gsub(/GiB/, "", m);  mib = m * 1024 }
                else if (m ~ /MiB/){ gsub(/MiB/, "", m);  mib = m }
                else if (m ~ /KiB/){ gsub(/KiB/, "", m);  mib = m / 1024 }
                else              { gsub(/B/, "", m);     mib = m / 1048576 }
                printf "%s|%.2f|%s\n", $1, mib, $3
            }'
}

# 从 name|mib|cpu 里取每个容器的 mib。
mib_of() {
    printf '%s\n' "$1" | awk -F'|' '{print $2}'
}

# 读快照到临时文件；返回行数。失败时回退到嵌人快照。
# 数据来源写到 $WORK/snapshot.src（用文件而非全局变量，因为本函数在子 shell 里调用）。
load_snapshot() {
    printf '%s\n' embedded >"$WORK/snapshot.src"
    : >"$WORK/current.rows"
    if [ -n "$SNAPSHOT_FILE" ] && [ -f "$SNAPSHOT_FILE" ]; then
        cat "$SNAPSHOT_FILE" >"$WORK/current.rows"
        printf '%s\n' file >"$WORK/snapshot.src"
    elif docker_ok; then
        snapshot_rows >"$WORK/current.rows"
        printf '%s\n' live >"$WORK/snapshot.src"
    fi
    if [ ! -s "$WORK/current.rows" ]; then
        printf '%s\n' "$RECORDED_SNAPSHOT" >"$WORK/current.rows"
        printf '%s\n' embedded >"$WORK/snapshot.src"
    fi
    wc -l <"$WORK/current.rows" | tr -d ' '
}

# 打印表格。参数为行文件，每行 name|normal_mib|peak_mib。
print_table() {
    _rows=$1
    printf '%-30s %14s %14s %12s\n' '容器' '常态内存(MiB)' '峰值内存(MiB)' '判据(<3G)'
    printf '%-30s %14s %14s %12s\n' '------------------------------' '--------------' '--------------' '------------'
    TOTAL_N=0
    TOTAL_P=0
    FAIL=0
    while IFS='|' read -r name normal peak; do
        [ -z "$name" ] && continue
        if awk -v p="$peak" -v t="$THRESHOLD" 'BEGIN{exit !(p<t)}'; then
            verdict=PASS
        else
            verdict=FAIL
            FAIL=1
        fi
        printf '%-30s %14.2f %14.2f %12s\n' "$name" "$normal" "$peak" "$verdict"
        TOTAL_N=$(awk -v a="$TOTAL_N" -v b="$normal" 'BEGIN{printf "%.2f", a+b}')
        TOTAL_P=$(awk -v a="$TOTAL_P" -v b="$peak" 'BEGIN{printf "%.2f", a+b}')
    done <"$_rows"
    if awk -v p="$TOTAL_P" -v t="$THRESHOLD" 'BEGIN{exit !(p<t)}'; then
        tverdict=PASS
    else
        tverdict=FAIL
        FAIL=1
    fi
    printf '%-30s %14.2f %14.2f %12s\n' '合计（六件套）' "$TOTAL_N" "$TOTAL_P" "$tverdict"
    return "$FAIL"
}

# 把当前快照 + 记录峰值合成 name|normal|peak 行。
merge_with_recorded() {
    awk -F'|' '
        NR == FNR { rp[$1] = $3; next }
        {
            peak = ($2 > rp[$1]) ? $2 : rp[$1]
            printf "%s|%.2f|%.2f\n", $1, $2, peak
        }
    ' "$WORK/recorded.rows" "$WORK/current.rows" >"$WORK/table.rows"
}

# ---- 准备 --------------------------------------------------------------- #
WORK=$(mktemp -d /tmp/loadtest2c4g.XXXXXX) || exit 2
trap 'rm -rf "$WORK"' EXIT HUP INT TERM
printf '%s\n' "$RECORDED_SNAPSHOT" >"$WORK/recorded.rows"
printf 'T-0724 / P4 2C4G 资源画像 — %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
printf '站点：%s   阈值：%s MiB   模式：%s\n' "$BASE_URL" "$THRESHOLD" "$MODE"

# ---- 模式一：--report-only（只读快照） ---------------------------------- #
if [ "$MODE" = report ]; then
    n=$(load_snapshot)
    merge_with_recorded
    printf '数据来源：'
    case "$(cat "$WORK/snapshot.src")" in
        live)
            printf '本机 docker stats 实时快照（常态列），峰值列取上次实测记录值\n'
            ;;
        file)
            printf 'P4_SNAPSHOT 指定的快照文件\n'
            ;;
        embedded)
            printf '上次实测快照（本机无可用 docker，未做新采集）；采集命令见报告\n'
            ;;
    esac
    printf '采集到 %s 个容器。\n' "$n"
    printf '\n'
    print_table "$WORK/table.rows"
    rc=$?
    printf '\n说明：--report-only 不做压测；峰值列为 2026-12-08 生产 ECS 上 20 连接/30 秒 SSE 实测记录值。\n'
    exit "$rc"
fi

# ---- 模式二：实压测 ------------------------------------------------------ #
if ! docker_ok; then
    printf '警告：docker 不可用（CLI 缺失或 daemon 不可达）→ 降级为只读快照，未做压测。\n' >&2
    n=$(load_snapshot)
    merge_with_recorded
    print_table "$WORK/table.rows"
    rc=$?
    printf '\n缺口：未采集实时压测数据；上表峰值取自嵌人的上次实测快照。\n'
    exit "$rc"
fi
if ! command -v curl >/dev/null 2>&1; then
    printf '警告：curl 缺失，无法打 SSE / 采样 API → 降级为只读快照，未做压测。\n' >&2
    n=$(load_snapshot)
    merge_with_recorded
    print_table "$WORK/table.rows"
    rc=$?
    printf '\n缺口：未采集 SSE 压测与 API 响应时间；上表峰值取自嵌人的上次实测快照。\n'
    exit "$rc"
fi

printf '开始轻量压测：%s 条 SSE / %s 秒（只打自己的站点，不超卡面上限）\n' "$SSE_CONNS" "$SSE_SECONDS"
snapshot_rows >"$WORK/baseline.rows"
: >"$WORK/samples.rows"
: >"$WORK/api.times"

# 清掉后台 SSE 连接，避免脚本退出后留下孤儿 curl。
cleanup_sse() {
    [ -n "${SSE_PIDS:-}" ] && kill $SSE_PIDS >/dev/null 2>&1
}
trap 'cleanup_sse; rm -rf "$WORK"' EXIT HUP INT TERM

SSE_PIDS=
i=1
while [ "$i" -le "$SSE_CONNS" ]; do
    curl -sS -N --max-time "$SSE_SECONDS" -o /dev/null "$BASE_URL/api/stream" >/dev/null 2>&1 &
    SSE_PIDS="$SSE_PIDS $!"
    i=$((i + 1))
done

# 采样：每轮一条 docker stats + 一次 /api/summary 响应时间。
END=$(( $(date +%s) + SSE_SECONDS ))
while [ "$(date +%s)" -lt "$END" ]; do
    snapshot_rows >>"$WORK/samples.rows"
    curl -sS -o /dev/null -w '%{http_code} %{time_total}\n' \
        --max-time 5 "$BASE_URL/api/summary" >>"$WORK/api.times" 2>/dev/null
    sleep "$SAMPLE_INTERVAL"
done
cleanup_sse
SSE_PIDS=

# 每个容器取采样最大值。
if [ -s "$WORK/samples.rows" ]; then
    awk -F'|' '
        { if ($2 + 0 > m[$1]) m[$1] = $2 + 0 }
        END { for (k in m) printf "%s|%.2f\n", k, m[k] }
    ' "$WORK/samples.rows" >"$WORK/peaks.rows"
else
    : >"$WORK/peaks.rows"
fi

# 常态取压测前快照，峰值取 max(基线, 采样峰值)。
awk -F'|' '
    NR == FNR { pk[$1] = $2; next }
    { p = ($2 > pk[$1]) ? $2 : pk[$1]; printf "%s|%.2f|%.2f\n", $1, $2, p }
' "$WORK/peaks.rows" "$WORK/baseline.rows" >"$WORK/table.rows"

printf '\n'
print_table "$WORK/table.rows"
rc=$?

printf '\n压测参数：SSE 并发 %s、持续 %s 秒、stats 采样间隔 %s 秒。\n' \
    "$SSE_CONNS" "$SSE_SECONDS" "$SAMPLE_INTERVAL"
if [ -s "$WORK/api.times" ]; then
    awk '{ n++; if (n==1 || $2<mn) mn=$2; if ($2>mx) mx=$2; s+=$2; if ($1==200) ok++ }
         END { printf "/api/summary：%d 次，200 占 %d 次，响应 min=%.3fs max=%.3fs avg=%.3fs\n", n, ok, mn, mx, s/n }' \
        "$WORK/api.times"
fi
exit "$rc"
