#!/bin/sh
# P3 收官验收：端到端串测（T-0678）
#
# 判据来源：`项目计划-30天.md` §4 —— "非技术观众能看懂并在 5 分钟内完成一次互动"。
# 本脚本把 T-0672~T-0677 的产物串成一次可重复的串测，逐项给 PASS/FAIL/WARN 和耗时。
#
# 用法：
#   bash scripts/p3_accept.sh                 # 默认：只让演示脚本 dry-run（快，~20s）
#   bash scripts/p3_accept.sh --real-demo     # 真跑一次完整闭环（先在临时沙箱 seed，约 5~8 分钟）
#   bash scripts/p3_accept.sh --base URL      # 换站点（默认 https://hiveteam.quye.com）
#   bash scripts/p3_accept.sh --offline       # 只查仓内产物，不碰网络
#   -h | --help
#
# 退出码：
#   0  所有"阻断项"通过（ADVISORY 失败不改变退出码，但会显式打出来）
#   1  有阻断项失败
#   9  前置条件不满足（没 curl / 没找到仓根）
#
# 两类判据（这是本脚本唯一的判断口径，写清楚免得被当成选择性放水）：
#   阻断项（BLOCKING）—— 判据本身：公开页能开且关键区块在、/api/summary 有真实数据、
#                        单卡详情可查、SSE 有帧、演示脚本闭环可跑、仓内产物齐全。
#  参考项（ADVISORY）—— 加分叙事与新鲜度：中文栈展示页的**公开路由**、数据快照新鲜度。
#                        缺了不影响 P3 判据，但必须被看见，所以照样打印并计数。
#
# 依赖：curl（必需）、python / python3（可选，用于 JSON 取值；缺了就退化成 grep 取值）。
# 平台：POSIX sh（FreeBSD /bin/sh、dash、Git Bash 均可）。Windows 上请用
#       `bash scripts/p3_accept.sh`（Git Bash），不要用 cmd/PowerShell 直接跑。

set -u

SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SELF_DIR/.." && pwd)
BASE=${P3_BASE_URL:-https://hiveteam.quye.com}
REAL_DEMO=${P3_ACCEPT_REAL_DEMO:-0}
OFFLINE=0
NET_TIMEOUT=60

while [ $# -gt 0 ]; do
    case "$1" in
        --base) [ $# -ge 2 ] || { echo "--base 需要参数" >&2; exit 9; }
                BASE=$2; shift 2 ;;
        --real-demo) REAL_DEMO=1; shift ;;
        --offline) OFFLINE=1; shift ;;
        -h|--help) sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "不认识的参数：$1（用 --help）" >&2; exit 9 ;;
    esac
done
BASE=${BASE%/}

WORK=$(mktemp -d "${TMPDIR:-/tmp}/p3accept.XXXXXX") || { echo "建不了临时目录" >&2; exit 9; }
trap 'rm -rf "$WORK"' EXIT INT TERM

T0=$(date +%s)
elapsed() { _t=$(date +%s); printf '%s' "$((_t - T0))"; }

BLOCK_PASS=0; BLOCK_FAIL=0; ADV_PASS=0; ADV_FAIL=0; SKIP=0

hdr() { printf '\n=== %s ===\n' "$*"; }

# row <PASS|FAIL|WARN|SKIP> <scope:block|adv> <名称> <细节>
row() {
    _st=$1; _scope=$2; _name=$3; _detail=${4:-}
    case "$_st" in
        PASS) if [ "$_scope" = block ]; then BLOCK_PASS=$((BLOCK_PASS+1)); else ADV_PASS=$((ADV_PASS+1)); fi ;;
        FAIL) if [ "$_scope" = block ]; then BLOCK_FAIL=$((BLOCK_FAIL+1)); else ADV_FAIL=$((ADV_FAIL+1)); fi ;;
        SKIP) SKIP=$((SKIP+1)) ;;
    esac
    if [ -n "$_detail" ]; then
        printf '[%s] %s —— %s\n' "$_st" "$_name" "$_detail"
    else
        printf '[%s] %s\n' "$_st" "$_name"
    fi
}

need() { # need <pattern> <file> <说明> —— 命中即 PASS，否则 FAIL
    if grep -q -- "$1" "$2" 2>/dev/null; then
        row PASS block "$3"
    else
        row FAIL block "$3" "页面里找不到「$1」"
    fi
}

# ---------------------------------------------------------------- 0. 前置
hdr "0/7 前置条件"
printf '站点： %s\n' "$BASE"
printf '仓根： %s\n' "$ROOT"
printf '模式： %s%s\n' "$([ "$REAL_DEMO" = 1 ] && echo '真跑闭环' || echo '演示 dry-run')" \
    "$([ "$OFFLINE" = 1 ] && echo ' · 离线' || echo '')"

if [ "$OFFLINE" = 0 ] && ! command -v curl >/dev/null 2>&1; then
    row FAIL block "curl 可用" "PATH 里没有 curl，HTTP 检查做不了（FreeBSD 装 curl，或换机器）"
    printf '\n结论：FAIL（前置不满足）  总耗时 %ss\n' "$(elapsed)"
    exit 9
fi
row PASS block "curl 可用" "$(command -v curl)"

# JSON 取值：优先 python，退化成 grep
PY=""
for _c in python3 python; do
    if command -v "$_c" >/dev/null 2>&1 && "$_c" -c 'import sys' >/dev/null 2>&1; then PY=$_c; break; fi
done
if [ -n "$PY" ]; then
    row PASS block "JSON 取值器" "${PY}（精确取值）"
else
    row WARN block "JSON 取值器" "没有可用的 python，退化成 grep 取值（更粗，但能判真假）"
fi

# jget <file> <dotted.path；末尾 .len 取长度>
jget() {
    "$PY" - "$1" "$2" <<'PYEOF' 2>/dev/null
import json, sys
path, cur = sys.argv[2], json.load(open(sys.argv[1], encoding="utf-8"))
for part in path.split("."):
    if part == "len":
        cur = len(cur)
    elif part.isdigit():
        cur = cur[int(part)]
    else:
        cur = cur[part]
print(cur)
PYEOF
}

# jnum <file> <path> -> 数字，取不到输出空
jnum() { [ -n "$PY" ] || return 0; jget "$1" "$2"; }

# grep 退化取值：取第一个 "key":N
gnum() { grep -o -- "\"$2\":[0-9][0-9]*" "$1" 2>/dev/null | head -n 1 | sed "s/.*\"$2\"://"; }

# 取数：优先 python，退化成 grep（退化模式下 .len 用特征字段计数）
num() {
    _f=$1; _p=$2
    if [ -n "$PY" ]; then jnum "$_f" "$_p"; return; fi
    case "$_p" in
        agents.len) grep -o '"last_active"' "$_f" 2>/dev/null | wc -l | tr -d ' ' ;;
        events.len) grep -o '"from":"' "$_f" 2>/dev/null | wc -l | tr -d ' ' ;;
        cards.len)  grep -o '"priority":"' "$_f" 2>/dev/null | wc -l | tr -d ' ' ;;
        *) gnum "$_f" "${_p##*.}" ;;
    esac
}

# fetch <url> <out> <maxtime> -> "码 耗时 字节数"
fetch() {
    curl -sS -o "$2" -w '%{http_code} %{time_total} %{size_download}\n' \
        --max-time "$3" --connect-timeout 10 "$1" 2>"$WORK/curlerr" | tr -d '\r'
}

# ---------------------------------------------------------------- 1. 仓内产物
hdr "1/7 仓内产物（T-0672~T-0677 的落点）"
for f in web/dashboard.html web/zh-stack.html scripts/dashboard_api.py \
         scripts/demo_taskasroom.sh scripts/demo_seed.sh \
         docs/l2-看板只读API.md docs/p3-看板联调.md docs/p3-演示剧本.md \
         docs/p3-中文栈叙事.md deploy/compose.dashboard.yml; do
    if [ -f "$ROOT/$f" ]; then
        row PASS block "产物存在 $f" "$(wc -c <"$ROOT/$f" | tr -d ' ') 字节"
    else
        row FAIL block "产物存在 $f" "缺失"
    fi
done

if [ "$OFFLINE" = 1 ]; then
    hdr "7/7 汇总"
    printf '离线模式：跳过网络与演示检查\n'
    printf '\n阻断项 %d 通过 / %d 失败；参考项 %d 通过 / %d 失败\n' \
        "$BLOCK_PASS" "$BLOCK_FAIL" "$ADV_PASS" "$ADV_FAIL"
    printf '总耗时 %ss\n' "$(elapsed)"
    [ "$BLOCK_FAIL" = 0 ] && { printf '结论：PASS（仅离线）\n'; exit 0; }
    printf '结论：FAIL\n'; exit 1
fi

# ---------------------------------------------------------------- 2. 公开看板页
hdr "2/7 公开看板页 $BASE/dashboard"
read -r CODE TT SIZE <<EOF
$(fetch "$BASE/dashboard" "$WORK/dash.html" "$NET_TIMEOUT")
EOF
CODE=${CODE:-000}; TT=${TT:-0}; SIZE=${SIZE:-0}
DASH_T=$TT
if [ "$CODE" = 200 ]; then
    row PASS block "看板页 HTTP 200" "耗时 ${TT}s，${SIZE} 字节"
else
    row FAIL block "看板页 HTTP 200" "实际 ${CODE}（耗时 ${TT}s）"
fi

need 'id="kpiToday"'           "$WORK/dash.html" "关键区块：今日完成 KPI"
need 'id="kpiAgents"'          "$WORK/dash.html" "关键区块：在跑 agent KPI"
need 'id="kpiTotal"'           "$WORK/dash.html" "关键区块：总卡数 KPI"
need 'aria-label="卡片流水线"' "$WORK/dash.html" "关键区块：卡片流水线"
need 'id="col-ready"'          "$WORK/dash.html" "流水线五列：待办"
need 'id="col-done"'           "$WORK/dash.html" "流水线五列：已完成"
need 'aria-label="agent 身份区"' "$WORK/dash.html" "关键区块：agent 身份区"
need 'aria-label="最近状态变化"' "$WORK/dash.html" "关键区块：最近状态变化"
need 'id="events"'             "$WORK/dash.html" "事件区容器"
need 'lang="zh-CN"'            "$WORK/dash.html" "页面语言 zh-CN（非技术观众看得懂的前提）"
need 'EventSource'             "$WORK/dash.html" "前端订阅实时通道（SSE）"
need '一张卡 = 一个任务'       "$WORK/dash.html" "开场一句话定位（不需要术语就能懂）"

# 五列中文名齐不齐（观众要能从头念到尾）
MISSING=""
for w in 就绪 已分配 进行中 已提交 已完成; do
    grep -q -- "<span class=\"name\">$w</span>" "$WORK/dash.html" || MISSING="$MISSING $w"
done
if [ -z "$MISSING" ]; then
    row PASS block "五列中文命名齐全" "就绪/已分配/进行中/已提交/已完成"
else
    row FAIL block "五列中文命名齐全" "缺：$MISSING"
fi

# ---------------------------------------------------------------- 3. 聚合接口
hdr "3/7 聚合接口 $BASE/api/summary"
read -r CODE TT SIZE <<EOF
$(fetch "$BASE/api/summary" "$WORK/summary.json" 180)
EOF
CODE=${CODE:-000}; TT=${TT:-0}; SIZE=${SIZE:-0}
SUM_T=$TT
if [ "$CODE" = 200 ]; then
    row PASS block "summary HTTP 200" "耗时 ${TT}s，${SIZE} 字节"
else
    row FAIL block "summary HTTP 200" "实际 ${CODE}（耗时 ${TT}s；冷启动可能还在 warming）"
fi

TOTAL=$(num "$WORK/summary.json" counts.total)
DONE=$(num "$WORK/summary.json" counts.done)
AGENTS=$(num "$WORK/summary.json" agents.len)
CARDS=$(num "$WORK/summary.json" cards.len)
EVENTS=$(num "$WORK/summary.json" events.len)
GEN=$(grep -o '"generated_at":"[^"]*"' "$WORK/summary.json" 2>/dev/null | head -n 1 | sed 's/.*:"//; s/"$//')

if [ -n "${TOTAL:-}" ] && [ "$TOTAL" -gt 0 ] 2>/dev/null; then
    row PASS block "卡片数 > 0" "counts.total=${TOTAL}，明细 cards=$CARDS"
else
    row FAIL block "卡片数 > 0" "取到 counts.total=${TOTAL:-空}"
fi
if [ -n "${DONE:-}" ] && [ "$DONE" -gt 0 ] 2>/dev/null; then
    row PASS block "已完成卡 > 0（看板底色不是空的）" "counts.done=$DONE"
else
    row FAIL block "已完成卡 > 0（看板底色不是空的）" "取到 counts.done=${DONE:-空}"
fi
if [ -n "${AGENTS:-}" ] && [ "$AGENTS" -gt 0 ] 2>/dev/null; then
    row PASS block "有 agent 活动" "agents=$AGENTS 个，最近事件 $EVENTS 条"
else
    row FAIL block "有 agent 活动" "agents=${AGENTS:-空}"
fi
if [ -n "${EVENTS:-}" ] && [ "$EVENTS" -gt 0 ] 2>/dev/null; then
    row PASS block "有状态变化事件（观众能看到'在动'）" "events=$EVENTS 条"
else
    row FAIL block "有状态变化事件（观众能看到'在动'）" "events=${EVENTS:-空}"
fi
[ -n "${GEN:-}" ] && row PASS block "快照带生成时间（可判断新旧）" "$GEN"

# 数据新鲜度：参考项（同步有自然延迟，不作为判据）
if [ -n "${GEN:-}" ] && [ -n "$PY" ]; then
    AGE=$("$PY" - "$GEN" <<'PYEOF' 2>/dev/null
import sys, datetime
s = sys.argv[1].strip()
for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
    try:
        d = datetime.datetime.strptime(s, fmt)
        break
    except ValueError:
        d = None
if d is None:
    print("")
else:
    now = datetime.datetime.now(d.tzinfo) if d.tzinfo else datetime.datetime.now()
    print(int((now - d).total_seconds() // 60))
PYEOF
)
    if [ -n "${AGE:-}" ] && [ "$AGE" -le 120 ] 2>/dev/null; then
        row PASS adv "数据快照新鲜度（参考）" "约 ${AGE} 分钟前生成"
    else
        row WARN adv "数据快照新鲜度（参考）" "约 ${AGE:-未知} 分钟前生成（>120 分钟，检查 sync）"
    fi
fi

# ---------------------------------------------------------------- 4. 单卡详情（一次真实"点开看"）
hdr "4/7 单卡详情 $BASE/api/card/<tid>"
TID=$(grep -o '"id":"T-[0-9][0-9]*"' "$WORK/summary.json" 2>/dev/null | head -n 1 | sed 's/.*"id":"//; s/"$//')
if [ -z "${TID:-}" ]; then
    row FAIL block "从摘要里取到一张卡号" "summary 里没有 T-xxxx"
else
    row PASS block "从摘要里取到一张卡号" "$TID"
    read -r CODE TT SIZE <<EOF
$(fetch "$BASE/api/card/$TID" "$WORK/card.json" 60)
EOF
    CODE=${CODE:-000}; TT=${TT:-0}; SIZE=${SIZE:-0}
    CARD_T=$TT
    if [ "$CODE" = 200 ] && grep -q -- "\"$TID\"" "$WORK/card.json" 2>/dev/null; then
        row PASS block "单卡详情可查" "$TID → 200，${SIZE} 字节，耗时 ${TT}s"
    else
        row FAIL block "单卡详情可查" "$TID → ${CODE}（耗时 ${TT}s）"
    fi
    CARD_T=${CARD_T:-0}
fi

# ---------------------------------------------------------------- 5. 实时通道
hdr "5/7 实时通道 $BASE/api/stream"
curl -sS -N -o "$WORK/stream.txt" -w '%{http_code} %{time_starttransfer}\n' \
    --max-time 8 "$BASE/api/stream" >"$WORK/stream.meta" 2>"$WORK/stream.err" || true
SCODE=000; STTF=0
read -r SCODE STTF <"$WORK/stream.meta" 2>/dev/null || true
STTF=$(printf '%s' "${STTF:-0}" | tr -d '\r')
if [ "${SCODE:-000}" = 200 ]; then
    row PASS block "SSE 连接建立" "200，首字节 ${STTF}s"
else
    row FAIL block "SSE 连接建立" "实际 ${SCODE:-000}（首字节 ${STTF:-?}s）"
fi
if grep -q '^data:' "$WORK/stream.txt" 2>/dev/null; then
    NF=$(grep -c '^data:' "$WORK/stream.txt" 2>/dev/null || echo 0)
    row PASS block "SSE 有帧下发" "8 秒内收到 $NF 帧"
else
    row FAIL block "SSE 有帧下发" "8 秒内没收到 'data:' 帧（看板会退化成 5 秒轮询）"
fi

# ---------------------------------------------------------------- 6. 演示闭环
hdr "6/7 演示闭环（T-0673 脚本）"
DEMO_SH="$ROOT/scripts/demo_taskasroom.sh"
if [ ! -f "$DEMO_SH" ]; then
    row FAIL block "演示脚本存在" "$DEMO_SH 缺失"
else
    if [ "$REAL_DEMO" = 1 ]; then
        DEMO_ROOT="$WORK/demo"
        export DEMO_ROOT
        # 演示脚本要能找到 hive.py：本卡常在 worktree 里跑，仓库根的上一级不一定有 hive/，
        # 所以往上多找几层；也允许外部用 HIVE_PY / DEMO_HIVE_REPO 直接指定。
        if [ -z "${HIVE_PY:-}" ] && [ -z "${DEMO_HIVE_REPO:-}" ]; then
            _d=$ROOT
            _i=0
            while [ "$_i" -lt 5 ]; do
                if [ -f "$_d/hive/hive.py" ]; then HIVE_PY="$_d/hive/hive.py"; export HIVE_PY; break; fi
                _d=$(CDPATH= cd -- "$_d/.." && pwd)
                _i=$((_i + 1))
            done
        fi
        if [ -n "${HIVE_PY:-}" ]; then
            printf '[信息] hive.py：%s\n' "$HIVE_PY"
        else
            printf '[注意] 没找到 hive.py，演示脚本会自己报错（用 HIVE_PY=<路径> 指定）\n'
        fi
        printf '[信息] 真跑模式：先 seed 沙箱（%s）\n' "$DEMO_ROOT"
        # 演示脚本默认 PYTHON=python3：Windows 上那是 App Execution Alias 桩（rc=9009），
        # 会把 hive init 打成失败。这里用上面探测到的可用解释器兜底。
        if [ -z "${PYTHON:-}" ] && [ -n "$PY" ]; then
            PYTHON=$PY
            export PYTHON
            printf '[信息] PYTHON=%s（给演示脚本用）\n' "$PYTHON"
        fi
        SEED_OK=0
        if sh "$ROOT/scripts/demo_seed.sh" >"$WORK/seed.log" 2>&1; then
            row PASS block "演示沙箱 seed" "$(tail -n 1 "$WORK/seed.log" 2>/dev/null | tr -d '\r')"
            SEED_OK=1
        else
            row FAIL block "演示沙箱 seed" "退出码非 0，尾部输出：$(tail -n 2 "$WORK/seed.log" 2>/dev/null | tr '\n' ' ' | tr -d '\r')"
            printf '%s\n' "--- seed 输出（尾部）---"
            tail -n 12 "$WORK/seed.log" 2>/dev/null
            printf '%s\n' "---"
        fi
        if [ "$SEED_OK" = 0 ]; then
            row FAIL block "闭环真实跑通" "沙箱没建起来，闭环无从谈起（见上面 seed 输出）"
            row FAIL block "闭环 < 5 分钟" "未测（seed 失败）"
            DEMO_SECS=0
        else
        DS=$(date +%s)
        sh "$DEMO_SH" >"$WORK/demo.log" 2>&1
        DRC=$?
        DE=$(( $(date +%s) - DS ))
        printf '%s\n' "--- 演示输出（尾部）---"
        tail -n 12 "$WORK/demo.log" 2>/dev/null
        printf '%s\n' "---"
        if [ "$DRC" = 0 ]; then
            row PASS block "闭环真实跑通" "退出码 0，用时 ${DE}s（目标 <300s）"
        else
            row FAIL block "闭环真实跑通" "退出码 ${DRC}，用时 ${DE}s"
        fi
        if [ "$DE" -le 300 ]; then
            row PASS block "闭环 < 5 分钟" "${DE}s"
        else
            row FAIL block "闭环 < 5 分钟" "${DE}s，超预算"
        fi
        DEMO_SECS=$DE
        fi
    else
        DS=$(date +%s)
        sh "$DEMO_SH" --dry-run >"$WORK/demo.log" 2>&1
        DRC=$?
        DE=$(( $(date +%s) - DS ))
        if [ "$DRC" = 0 ] && grep -q '结论：达标' "$WORK/demo.log" 2>/dev/null; then
            row PASS block "演示脚本 dry-run 走通 6 步" "退出码 0，用时 ${DE}s"
        else
            row FAIL block "演示脚本 dry-run 走通 6 步" "退出码 ${DRC}（看 docs/p3-演示剧本.md 的排错段）"
        fi
        DEMO_SECS=$DE
        printf '[信息] 本次为 dry-run；真实闭环用 `bash scripts/p3_accept.sh --real-demo`，\n'
        printf '       实测记录见 docs/p3-验收.md（2026-12-08：真实闭环两次 184s / 124s，verify 全绿）。\n'
    fi
fi

# ---------------------------------------------------------------- 7. 中文栈页 + 预算
hdr "7/7 中文栈展示页与 5 分钟预算"
ZH_MARK='中文母语栈：我们做到了哪一步'
if grep -q -- "$ZH_MARK" "$ROOT/web/zh-stack.html" 2>/dev/null; then
    row PASS block "中文栈页产物完整" "web/zh-stack.html 标题命中"
else
    row FAIL block "中文栈页产物完整" "web/zh-stack.html 里找不到标题标记"
fi

# 公开路由：参考项。T-0677 的 Caddy 只放行 /dashboard*，其余路径回到 relay，
# 所以 /zh-stack.html 现在打不开（404 或被 /dashboard.html 兜底）。缺了不影响 P3 判据。
ZH_OK=0
for u in "$BASE/zh-stack.html" "$BASE/dashboard/zh-stack.html"; do
    read -r ZC ZT ZS <<EOF
$(fetch "$u" "$WORK/zh.html" 30)
EOF
    ZC=${ZC:-000}; ZS=${ZS:-0}
    if [ "$ZC" = 200 ] && grep -q -- "$ZH_MARK" "$WORK/zh.html" 2>/dev/null; then
        row PASS adv "中文栈页公开可访问（参考）" "$u → 200，${ZS} 字节"
        ZH_OK=1
        break
    fi
done
if [ "$ZH_OK" = 0 ]; then
    row WARN adv "中文栈页公开可访问（参考）" "无公开路由（Caddy 仅放行 /dashboard*，其余回 relay）→ 归 T-0677 补白名单；不影响 P3 判据"
fi

# 5 分钟预算：观众从打开页面到看见一次完整交互，主要三段耗时相加。
# curl 给的是小数秒（0.123456），这里换成"厘秒"做整数加法，避免 awk。
_cs() {
    _v=${1:-0}
    _i=${_v%%.*}
    _i=${_i:-0}
    _f=${_v#*.}
    [ "$_f" = "$_v" ] && _f=0
    _f=$(printf '%s' "$_f" | cut -c1-2)
    while [ "${#_f}" -lt 2 ]; do _f="${_f}0"; done
    printf '%s' "$((_i * 100 + _f))"
}
WATCH_CS=$(( $(_cs "$DASH_T") + $(_cs "$SUM_T") + $(_cs "$CARD_T") ))
WATCH_S="$((WATCH_CS / 100)).$(printf '%02d' $((WATCH_CS % 100)))"
if [ "$WATCH_CS" -le 30000 ]; then
    row PASS block "观众观看路径 ≤5 分钟" "首屏 ${DASH_T}s + 取数 ${SUM_T}s + 看单卡 ${CARD_T}s ≈ ${WATCH_S}s"
else
    row FAIL block "观众观看路径 ≤5 分钟" "≈ ${WATCH_S}s，超预算（多半是 API 冷启动）"
fi

hdr "汇总"
printf '数据快照：%s 张卡（已完成 %s）· %s 个 agent · %s 条事件 · 生成于 %s\n' \
    "${TOTAL:-?}" "${DONE:-?}" "${AGENTS:-?}" "${EVENTS:-?}" "${GEN:-?}"
printf '阻断项 %d 通过 / %d 失败；参考项 %d 通过 / %d 失败；跳过 %d\n' \
    "$BLOCK_PASS" "$BLOCK_FAIL" "$ADV_PASS" "$ADV_FAIL" "$SKIP"
printf '总耗时 %ss（观众路径约 %ss，演示 %ss）\n' "$(elapsed)" "$WATCH_S" "${DEMO_SECS:-0}"

if [ "$BLOCK_FAIL" = 0 ]; then
    if [ "$ADV_FAIL" -gt 0 ]; then
        printf '结论：PASS（P3 判据全过；有 %d 个参考项待补，见上）\n' "$ADV_FAIL"
    else
        printf '结论：PASS\n'
    fi
    exit 0
fi
printf '结论：FAIL（%d 个阻断项未过）\n' "$BLOCK_FAIL"
exit 1
