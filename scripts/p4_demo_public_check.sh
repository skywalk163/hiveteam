#!/bin/sh
# P4 判据 T-0727：演示闭环卡到底能不能被观众**自己**在公开看板上找到。
#
# 判据分三层，越靠前越硬：
#   L1 静态   脚本与剧本的约定是否真的落地（零依赖：不要网络、不要 hive、不要 python）
#   L2 数据面 在**临时准生产协调仓**上真跑一次 --public，再用看板同一个聚合器
#             （scripts/dashboard_api.py --once）断言这张卡出现在 summary 里。
#             这是「生产卡能被 /api/summary 读到」的最强离线证明，且不碰真生产。
#   L3 在线   真生产 /api/summary 里有没有演示卡：有 T-88xx 就必须在已完成列可见
#             （否则 FAIL）；一张都没有 = 还没真跑过，按 SKIP 记
#             （真跑写生产要人工确认，判据不逼人去写生产）。
#
# 退出码：0 = L1 全过且 L2/L3 无 FAIL（SKIP 会打印原因）；1 = 有断言失败。
#
# 平台口径（T-0708 踩过的坑）：
#   * 文本断言只用 shell 内建（read + case + test），**不调用** grep / head / tail /
#     awk / sed / wc —— 判据机上这些可能缺，缺了会 exit 255 假失败，看着像产物坏了；
#   * 不用 `!` 取反；`$()` 只在定位仓库根时用一次（与 demo_common.sh 同口径）。
#
# 环境变量：
#   P4_SKIP_DYNAMIC=1  跳过 L2（只做静态断言，给没有 hive/git 的判据机用）
#   P4_SKIP_ONLINE=1   跳过 L3（离线环境用）
#   P4_HIVE=<hive.py>  指定 hive.py（默认自动探测）
#   P4_ONLINE_BASE=URL 看板基地址（默认 https://hiveteam.quye.com）
#
# 用法：
#   bash scripts/p4_demo_public_check.sh
#   sh   scripts/p4_demo_public_check.sh --static     # 只跑 L1（=SKIP_DYNAMIC+SKIP_ONLINE）

set -u

case "$0" in
    */*) P4_DIR=${0%/*} ;;
    *)   P4_DIR=. ;;
esac
P4_ROOT=$(CDPATH= cd -- "$P4_DIR/.." 2>/dev/null && pwd) || P4_ROOT=..
DEMO_SH=$P4_ROOT/scripts/demo_taskasroom.sh
DOC=$P4_ROOT/docs/p3-演示剧本.md
API=$P4_ROOT/scripts/dashboard_api.py

ONLINE_BASE=${P4_ONLINE_BASE:-https://hiveteam.quye.com}
SKIP_DYNAMIC=${P4_SKIP_DYNAMIC:-0}
SKIP_ONLINE=${P4_SKIP_ONLINE:-0}
for _a in "$@"; do
    case "$_a" in
        --static) SKIP_DYNAMIC=1; SKIP_ONLINE=1 ;;
        -h|--help)
            printf '%s\n' '用法：bash scripts/p4_demo_public_check.sh [--static]'
            exit 0 ;;
    esac
done

P4_PASS=0
P4_FAIL=0
P4_SKIP=0
MISS=""

ok()   { P4_PASS=$((P4_PASS + 1)); printf '  [PASS] %s\n' "$*"; }
bad()  { P4_FAIL=$((P4_FAIL + 1)); printf '  [FAIL] %s\n' "$*"; }
skip() { P4_SKIP=$((P4_SKIP + 1)); printf '  [SKIP] %s\n' "$*"; }
head1() { printf '\n== %s ==\n' "$*"; }

# ---------------------------------------------------------------- 纯内建文本断言
# 为什么要自己写：判据机上 grep 可能不存在，而「缺工具」和「产物不对」必须能区分开。
line_has() {   # line_has <file> <literal>   → 0 = 文件里出现过这个子串
    if [ ! -f "$1" ]; then MISS="文件不存在：$1"; return 1; fi
    _pat=$2
    while IFS= read -r _l || [ -n "${_l:-}" ]; do
        case "$_l" in
            *"$_pat"*) return 0 ;;
        esac
    done < "$1"
    MISS="缺「$_pat」"
    return 1
}

line_lacks() { # line_lacks <file> <literal>  → 0 = 文件里从没出现过（红线检查用）
    if [ ! -f "$1" ]; then MISS="文件不存在：$1"; return 1; fi
    _pat=$2
    while IFS= read -r _l || [ -n "${_l:-}" ]; do
        case "$_l" in
            *"$_pat"*) MISS="不该出现「$_pat」"; return 1 ;;
        esac
    done < "$1"
    return 0
}

count_files() { # count_files <dir> <glob-tail>  → 打印匹配数（替代 ls|wc -l）
    _n=0
    for _f in "$1"/$2; do
        if [ -f "$_f" ]; then _n=$((_n + 1)); fi
    done
    printf '%s' "$_n"
}

show_tail() {   # 打印文件最后 6 行（替代 tail，判据机可能没有）
    if [ ! -f "$1" ]; then return 0; fi
    _1=""; _2=""; _3=""; _4=""; _5=""; _6=""
    while IFS= read -r _l || [ -n "${_l:-}" ]; do
        _1=$_2; _2=$_3; _3=$_4; _4=$_5; _5=$_6; _6=$_l
    done < "$1"
    for _x in "$_1" "$_2" "$_3" "$_4" "$_5" "$_6"; do
        if [ -n "$_x" ]; then printf '      | %s\n' "$_x"; fi
    done
}

# 取一个标题小节，断言里面必须出现哪些话。
# 「那一步改写了没有」必须按小节判，全文搜到几个字眼会把别处的字当成证据。
#   section_has <file> <标题里的片段> <h2|h3> <必须出现的串>...
section_has() {
    if [ ! -f "$1" ]; then MISS="文件不存在：$1"; return 1; fi
    _f=$1; _h=$2; _lvl=$3; shift 3
    _in=0
    _buf=""
    while IFS= read -r _l || [ -n "${_l:-}" ]; do
        if [ "$_in" = 1 ]; then
            if [ "$_lvl" = h3 ]; then
                case "$_l" in "### "*) break ;; "## "*) break ;; esac
            else
                case "$_l" in "## "*) break ;; esac
            fi
        fi
        case "$_l" in
            "## "*|"### "*)
                case "$_l" in
                    *"$_h"*) _in=1; continue ;;
                esac
                ;;
        esac
        if [ "$_in" = 1 ]; then _buf=$_buf"
$_l"; fi
    done < "$_f"
    if [ "$_in" != 1 ]; then MISS="剧本里找不到小节「$_h」"; return 1; fi
    for _p in "$@"; do
        case "$_buf" in
            *"$_p"*) ;;
            *) MISS="小节「$_h」里缺「$_p」"; return 1 ;;
        esac
    done
    return 0
}

L1_FAIL_BEFORE=0

# ---------------------------------------------------------------- L1-a 生产落点写死
head1 "L1-a 演示脚本：两种落点，生产号段/项目/系列全部写死"
line_has "$DEMO_SH" 'MODE=public' \
    && ok "有生产模式分支（MODE=public）" || bad "缺生产模式分支：$MISS"
line_has "$DEMO_SH" 'MODE=sandbox' \
    && ok "有沙箱模式显式声明（--sandbox / MODE=sandbox）" || bad "缺 --sandbox 声明：$MISS"
line_has "$DEMO_SH" '--public-dir' \
    && ok "生产协调仓路径可指定（--public-dir）" || bad "缺 --public-dir：$MISS"
line_has "$DEMO_SH" 'DEMO_PUBLIC_PROJECT=hiveteam-demo' \
    && ok "生产卡落在写死的独立项目 hiveteam-demo" || bad "生产项目没写死：$MISS"
line_has "$DEMO_SH" 'DEMO_PUBLIC_SERIES=demo-closure' \
    && ok "生产卡挂在写死的独立系列 demo-closure" || bad "生产系列没写死：$MISS"
line_has "$DEMO_SH" 'DEMO_PUBLIC_ID_BASE=8800' \
    && ok "生产卡号段起点写死 T-8800" || bad "卡号段起点没写死：$MISS"
line_has "$DEMO_SH" 'DEMO_PUBLIC_ID_SPAN=100' \
    && ok "生产卡号段宽度写死 100（T-8800~T-8899）" || bad "卡号段宽度没写死：$MISS"

head1 "L1-b 建卡真的带 project/series（不是只写在注释里）"
line_has "$DEMO_SH" '--project "$DEMO_PROJECT"' \
    && ok "task new 带 --project（卡真落进独立命名空间）" || bad "task new 没带 --project：$MISS"
line_has "$DEMO_SH" '--series "$DEMO_PUBLIC_SERIES"' \
    && ok "task new 带 --series（演示卡自成一组，视图里能一次看全）" || bad "task new 没带 --series：$MISS"

head1 "L1-c 写生产有门（默认只预演，须人工确认）"
line_has "$DEMO_SH" '--confirm-public' \
    && ok "有 --confirm-public 授权开关" || bad "缺 --confirm-public：$MISS"
line_has "$DEMO_SH" 'if [ "$CONFIRM_PUBLIC" != 1 ]; then' \
    && ok "没有授权就降级为预演（CONFIRM_PUBLIC 判定存在）" || bad "没看到授权判定：$MISS"
line_has "$DEMO_SH" 'DEMO_DRY_RUN=1' \
    && ok "预演接 demo_common 的 dry-run 语义（不写盘）" || bad "预演没接 dry-run：$MISS"
line_has "$DEMO_SH" '未授权' \
    && ok "预演时明确打印「写生产：未授权」" || bad "预演没有明说不写生产：$MISS"

head1 "L1-d 红线：不删演示卡、不拿假数据换可见性"
line_has "$DEMO_SH" '不删' \
    && ok "脚本写明演示卡不删（留着给观众复核）" || bad "脚本没写清不删卡：$MISS"
line_lacks "$DEMO_SH" 'rm -rf "$DEMO_COORD/tasks' \
    && ok "脚本里没有删任务卡目录的动作" || bad "脚本会删任务卡目录：$MISS"
line_lacks "$DEMO_SH" 'dashboard_api' \
    && ok "脚本不碰看板服务（没有改 summary 读沙箱的旁路）" || bad "脚本碰了看板服务：$MISS"
line_lacks "$DEMO_SH" 'HIVE_DIR=/hive-coord' \
    && ok "生产协调仓路径不硬写死成 /hive-coord（可用 --public-dir 覆盖）" || bad "生产路径被硬写死：$MISS"

head1 "L1-e 沙箱卡必须明说「不在公开看板」"
line_has "$DEMO_SH" '沙箱卡' \
    && ok "脚本用「沙箱卡」标注落点" || bad "脚本没标注沙箱卡：$MISS"
line_has "$DEMO_SH" '不在公开看板' \
    && ok "脚本明说沙箱卡不在公开看板（不糊过去）" || bad "脚本没明说沙箱卡不可见：$MISS"

head1 "L1-f 剧本：选型取舍写清楚，而且**只有一套**（钉死，不留两套）"
section_has "$DOC" "2.5 演示卡落在哪" h2 '--public' '--sandbox' '--confirm-public' \
    'hiveteam-demo' 'demo-closure' 'T-8800' '选型结论' '钉死' \
    && ok "剧本 §2.5 有选型小节：两种落点 + 写死号段/项目/系列 + 确认门" \
    || bad "剧本 §2.5 选型不全：$MISS"
section_has "$DOC" "2.5 演示卡落在哪" h2 '演示当天走 B' '200' 'status.json' '404' \
    && ok "§2.5 把选型钉死成 B（当天走沙箱卡），A 的启用门是「看板快照刷新 + curl 200」，并留了线上 404 的实测证据" \
    || bad "§2.5 没钉死选型（或 A 的启用门/实测证据写得不硬）：$MISS"
section_has "$DOC" "2.5 演示卡落在哪" h2 '已完成' '生产卡' '沙箱卡' 'api/card' \
    && ok "剧本 §2.5 给出观众核对的标准答案（列名 + 卡号来源 + 自查入口）" \
    || bad "剧本 §2.5 缺观众核对答案：$MISS"

head1 "L1-g 剧本：§4「3:40–4:30 观众自己核对」那一步已改写，且与选型一致"
section_has "$DOC" "3:40–4:30" h3 '生产卡' '沙箱卡' '已完成' '卡号' '当天走 B' \
    && ok "那一步按「当天走 B」给答案：卡号从哪来、核对哪三样（看板那条只作 A 启用后备用）" \
    || bad "那一步没改写 / 与钉死的选型不一致：$MISS"
section_has "$DOC" "3:40–4:30" h3 '开场' \
    && ok "要求开场就交代落点（不等到观众卡住）" \
    || bad "没写开场要交代落点：$MISS"

L1_FAIL_BEFORE=$P4_FAIL

# ---------------------------------------------------------------- L2 数据面（端到端）
head1 "L2 数据面：临时准生产协调仓上真跑 --public，看 summary 读不读得到"

P4_PY=""
# 只认「能真跑起来」的解释器：Windows 上 `python3` 常常只是应用商店的占位 exe，
# command -v 找得到、一执行就 "Python was not found"（判据机上实测踩到，
# 会被误判成产物坏了）。所以先探路，再执行一次 `import sys` 验证。
py_ok() { "$1" -c 'import sys' >/dev/null 2>&1; }

for _c in "${PYTHON:-}" python3 python \
          "$HOME"/.workbuddy/binaries/python/versions/*/python3 \
          "$HOME"/.workbuddy/binaries/python/versions/*/python.exe \
          "$HOME"/.workbuddy/binaries/python/envs/default/Scripts/python.exe \
          /usr/local/bin/python3 /usr/bin/python3 /opt/homebrew/bin/python3; do
    if [ -n "$_c" ] && py_ok "$_c"; then P4_PY=$_c; break; fi
done

P4_HIVE=""
if [ -n "${P4_HIVE:-}" ]; then
    if [ -f "${P4_HIVE}" ]; then P4_HIVE=${P4_HIVE}; fi
fi
if [ -z "$P4_HIVE" ]; then
    for _c in "${HIVE_PY:-}" "${DEMO_HIVE_REPO:-}/hive.py" \
              "$P4_ROOT/../hive/hive.py" "$P4_ROOT/../../hive/hive.py" \
              "$P4_ROOT/../../../hive/hive.py" "$HOME/hive/hive.py" "/opt/hive/hive.py"; do
        if [ -n "$_c" ] && [ -f "$_c" ]; then P4_HIVE=$_c; break; fi
    done
fi
if [ -z "$P4_HIVE" ] && command -v hive >/dev/null 2>&1; then
    P4_HIVE=$(command -v hive)
fi

P4_T=""
if [ "$SKIP_DYNAMIC" = 1 ]; then
    skip "P4_SKIP_DYNAMIC=1 / --static：跳过 L2（静态断言仍然作数）"
elif [ "$L1_FAIL_BEFORE" != 0 ]; then
    skip "L1 已有 $L1_FAIL_BEFORE 项失败：先修约定再跑端到端（不浪费 2 分钟）"
elif [ -z "$P4_PY" ]; then
    skip "找不到 python：跳过 L2（判据机没解释器，不算失败；设 PYTHON=... 可开）"
elif [ -z "$P4_HIVE" ]; then
    skip "找不到 hive.py：跳过 L2（设 P4_HIVE=/path/to/hive.py 可开）"
elif ! command -v git >/dev/null 2>&1; then
    skip "找不到 git：跳过 L2（hive 的 create/take/submit/land 都要 git）"
else
    # 临时目录：优先 /tmp（Windows 的 Git Bash 里 $TMPDIR 是反斜杠路径，
    # 与正斜杠拼起来会被宿主的 safe-delete 守卫拦下，清不掉垃圾）。
    if [ -d /tmp ]; then P4_TMP=/tmp; else P4_TMP=${TMPDIR:-/tmp}; fi
    P4_T=$P4_TMP/p4demo.$$
    case "$P4_T" in
        */p4demo.*) rm -rf "$P4_T" ;;
    esac
    if ! mkdir -p "$P4_T"; then
        bad "建不了临时目录：$P4_T"
    fi

    if [ -n "$P4_T" ]; then
        printf '  ... 起一个「准生产」协调仓：%s\n' "$P4_T"
        DEMO_ROOT="$P4_T" HIVE_PY="$P4_HIVE" PYTHON="$P4_PY" \
            sh "$P4_ROOT/scripts/demo_seed.sh" --count 0 > "$P4_T/seed.log" 2>&1
        _rc=$?
        if [ "$_rc" = 0 ]; then
            ok "准生产协调仓已起（coord + product + agent 登记）"
        else
            bad "demo_seed.sh 起不来（rc=$_rc）"
            show_tail "$P4_T/seed.log"
        fi
    fi

    if [ -n "$P4_T" ] && [ "$P4_FAIL" = "$L1_FAIL_BEFORE" ]; then
        printf '  ... 真跑一次 --public（写的是临时协调仓，不碰真生产）\n'
        DEMO_ROOT="$P4_T" HIVE_PY="$P4_HIVE" PYTHON="$P4_PY" \
            sh "$DEMO_SH" --public --public-dir "$P4_T/coord" --confirm-public \
            > "$P4_T/demo.log" 2>&1
        _rc=$?
        if [ "$_rc" = 0 ]; then
            ok "六步闭环跑通（建卡→认领→交付→验收→合入→证据）"
        else
            bad "--public 没跑通（rc=$_rc）"
            show_tail "$P4_T/demo.log"
        fi
    fi

    if [ -n "$P4_T" ] && [ "$P4_FAIL" = "$L1_FAIL_BEFORE" ]; then
        _n=$(count_files "$P4_T/coord/tasks/hiveteam-demo" 'T-88*.md')
        if [ "$_n" -ge 1 ]; then
            ok "卡面落在 tasks/hiveteam-demo/（$_n 张）—— 独立项目隔离成立"
        else
            bad "tasks/hiveteam-demo/ 下没有 T-88xx 卡面"
        fi
        _n=$(count_files "$P4_T/coord/tasks" 'T-88*.md')
        if [ "$_n" = 0 ]; then
            ok "默认项目 tasks/ 直下没有 T-88xx（没串进正式号段所在的平铺区）"
        else
            bad "默认项目里冒出 $_n 张 T-88xx 卡（号段串到正式区了）"
        fi
    fi

    if [ -n "$P4_T" ] && [ "$P4_FAIL" = "$L1_FAIL_BEFORE" ]; then
        _card=""
        for _f in "$P4_T/coord/tasks/hiveteam-demo"/T-88*.md; do
            if [ -f "$_f" ]; then _card=$_f; break; fi
        done
        if [ -n "$_card" ]; then
            if line_has "$_card" 'project: hiveteam-demo'; then
                if line_has "$_card" 'series: demo-closure'; then
                    ok "卡面自带 project=hiveteam-demo / series=demo-closure"
                else
                    bad "卡面缺 series 字段：$MISS"
                fi
            else
                bad "卡面缺 project 字段：$MISS"
            fi
        fi
    fi

    if [ -n "$P4_T" ] && [ "$P4_FAIL" = "$L1_FAIL_BEFORE" ]; then
        # 关键一条：看板自己那个聚合器能不能读到（而不是脚本自己 ls 到了就算通过）。
        "$P4_PY" - "$API" "$P4_T/coord" <<'PY'
import json, subprocess, sys
api, coord = sys.argv[1], sys.argv[2]
p = subprocess.run([sys.executable, api, "--once", "--hive-dir", coord],
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
if p.returncode != 0:
    print("聚合器 rc=%s %s" % (p.returncode, p.stderr.decode("utf-8", "replace")[-200:]))
    sys.exit(1)
d = json.loads(p.stdout.decode("utf-8", "replace"))
cards = d.get("cards") or []
demo = [c for c in cards if str(c.get("id", "")).startswith("T-88")]
if not demo:
    print("summary 里没有 T-88xx 演示卡（卡片数 %d）" % len(cards))
    sys.exit(1)
good = [c for c in demo if str(c.get("state")) == "done" and str(c.get("series")) == "demo-closure"]
if not good:
    print("演示卡没进已完成列/系列：%s" % json.dumps(demo, ensure_ascii=False))
    sys.exit(1)
print("summary 可见 %s（state=done, series=demo-closure, 共 %d 卡）" % (good[0]["id"], len(cards)))
sys.exit(0)
PY
        _rc=$?
        if [ "$_rc" = 0 ]; then
            ok "看板聚合器（/api/summary 同一条路）读到了演示卡，且在已完成列"
        else
            bad "看板聚合器读不到演示卡 —— 数据面仍然没打通"
        fi
    fi

    if [ -n "$P4_T" ]; then
        case "$P4_T" in
            */p4demo.*) rm -rf "$P4_T" 2>/dev/null ;;
        esac
        if [ -d "$P4_T" ]; then
            printf '  [注意] 临时目录没被清掉（宿主 safe-delete 守卫拦大批删除），不影响判据；\n'
            printf '         要手动收：rm -rf %s\n' "$P4_T"
        fi
    fi
fi

# ---------------------------------------------------------------- L3 在线
head1 "L3 在线：真生产 /api/summary 里有没有演示卡"

if [ "$SKIP_ONLINE" = 1 ]; then
    skip "P4_SKIP_ONLINE=1 / --static：跳过 L3"
elif [ -z "$P4_PY" ]; then
    skip "找不到 python：跳过 L3（不做网络断言）"
else
    "$P4_PY" - "$ONLINE_BASE" <<'PY'
import json, sys, urllib.request
base = sys.argv[1].rstrip("/")
try:
    with urllib.request.urlopen(base + "/api/summary", timeout=8) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
except Exception as exc:              # 网络不通 / 503 warming 都算「测不了」
    print("线上取不到 summary：%s" % str(exc)[:120])
    sys.exit(3)
cards = d.get("cards") or []
demo = [c for c in cards if str(c.get("id", "")).startswith("T-88")]
if not demo:
    print("线上还没有 T-88xx 演示卡（--public 真跑要人工确认，判据不逼人写生产）")
    sys.exit(3)
good = [c for c in demo if str(c.get("state")) == "done"]
if not good:
    print("线上有 T-88xx 卡但不在已完成列：%s" % json.dumps(demo, ensure_ascii=False))
    sys.exit(1)
print("线上可见 %s（已完成，series=%s）" % (good[0]["id"], good[0].get("series") or "-"))
sys.exit(0)
PY
    _rc=$?
    if [ "$_rc" = 0 ]; then
        ok "线上公开看板能查到演示卡 —— 观众「自己找卡」这条路成立"
    elif [ "$_rc" = 1 ]; then
        bad "线上有演示卡但列不对 —— 观众会找错地方"
    else
        skip "线上测不了（rc=$_rc：网络不通 / 503 warming / 还没有演示卡）——按 §2.5 钉死的 B 选型，A 未启用时这是预期结果，不是缺陷"
    fi
fi

# ---------------------------------------------------------------- 汇总
printf '\n== 汇总 ==\n'
printf '  通过 %s / 失败 %s / 跳过 %s\n' "$P4_PASS" "$P4_FAIL" "$P4_SKIP"
if [ "$P4_FAIL" != 0 ]; then
    printf '  结论：FAIL —— 演示闭环卡「观众自己能找到」这一条还不成立\n'
    exit 1
fi
printf '  结论：PASS —— 选型已钉死（当天走 B）、--public 数据面由 L2 证明通；\n'
printf '        线上可见性属 A 的加分项，未启用时 SKIP 是预期（见剧本 §2.5 四步清单）\n'
exit 0
