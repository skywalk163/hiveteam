#!/bin/sh
# Task-as-Room 现场演示：观众看着一张卡从「建」走到「合入」。
#
# 用法：
#   sh scripts/demo_taskasroom.sh --dry-run          # 只打印每一步（不建卡、不改文件）
#   sh scripts/demo_taskasroom.sh                    # 沙箱真跑一次完整闭环（默认）
#   sh scripts/demo_taskasroom.sh --keep             # 跑完保留 worktree（复盘用）
#   sh scripts/demo_taskasroom.sh --public           # 生产卡：只预演，不写生产
#   sh scripts/demo_taskasroom.sh --public --confirm-public   # 生产卡：真跑（须人工确认）
#
# 两种落点（T-0727，二选一，默认沙箱）：
#
#   --sandbox（默认）  沙箱卡。卡建在 $DEMO_ROOT/coord 这个**独立协调仓**里（origin 是
#                      本地裸仓），公开看板 /api/summary 读的是生产协调仓，所以这张卡
#                      **公开看板看不到**。观众核对只能走"本地卡面 + 终端证据"，
#                      口播必须如实说"这是沙箱卡、不在公开列表"，不许糊过去。
#
#   --public          生产卡。卡建在**生产协调仓**的独立项目 hiveteam-demo、独立系列
#                      demo-closure 里，卡号段写死 T-8800~T-8899（绝不碰正式号段），
#                      跑完**不删卡**，公开看板可见 —— 观众能自己按编号找到它。
#                      写生产是红线动作：**不加 --confirm-public 时只预演、一个字都不写**；
#                      加了也必须先人工确认（见 --public-prep 的前置清单）。
#
# 每一步都打印人类可读进度，并自带计时；总耗时目标 < 5 分钟。
#
# 一次演示做的事（每一步都是真的，没有一步是"演"出来的）：
#   1. 建卡       观众指定的需求 → hive 任务卡（T-xxxx）
#   2. agent 认领  演示 agent 抢到租约，拿到独立 worktree
#   3. 交付        改一行文件 + 写 summary（这是真实改动）
#   4. 验收        hive 跑卡面 verify 命令，逐条报退出码
#   5. 合入        land 把 task 分支合进 main 并关闭卡
#   6. 证据        打印 commit / 分支 / 结果 JSON，以及"观众自己去哪核对"的答案
#
# 边界（卡面红线）：
#   * 不碰**代码仓**：两种模式都只改 $DEMO_ROOT/product 这个演示产品仓，
#     绝不指向真实项目仓；--public 碰的只有**生产协调仓的卡面**（独立 project）；
#   * 不伪造结果：卡面 state=done 是 hive 写的，脚本不改卡面；
#   * 不靠"改 summary 去读沙箱"来骗可见性（红线：那是假数据）；
#   * 不依赖特定 agent 名：--agent 参数化。

set -u

. "$(dirname -- "$0")/demo_common.sh"

# ---------------------------------------------------------------- 写死的常量
# 生产模式（--public）的落点全部写死，不给现场发挥的空间：
#   * 项目命名空间固定 hiveteam-demo：看板上一眼能认出来，且与正式项目隔离；
#   * 系列固定 demo-closure：演示卡自成一组，系列视图里能一次看全；
#   * 卡号段固定 T-8800~T-8899（100 个），与 seed 段（9100~9149）、
#     沙箱演示段（9150~9249）都不重叠，绝不会撞正式卡号；
#   * 卡不删：删了看板就少一条可核对的证据；冷卡交给常规归档（14 天热窗口）。
DEMO_PUBLIC_PROJECT=hiveteam-demo
DEMO_PUBLIC_SERIES=demo-closure
DEMO_PUBLIC_ID_BASE=8800
DEMO_PUBLIC_ID_SPAN=100
DEMO_PUBLIC_ARCHIVE_DAYS=14

MODE=sandbox            # sandbox | public
PUBLIC_COORD=""         # --public-dir 指定；缺省取 $HIVE_DIR 或 /hive-coord
CONFIRM_PUBLIC=0        # 1 = 允许写生产协调仓（人工确认开关）
PUBLIC_PREP=0           # 1 = 顺手做生产侧一次性登记（agent 配置）
ARCHIVE_PUBLIC=0        # 1 = 只打印演示卡的归档计划与命令

TASK_TITLE=""
KEEP=0
AGENT="$DEMO_AGENT"

usage() {
    cat <<'EOF'
用法：sh scripts/demo_taskasroom.sh [选项]

落点（二选一，默认 --sandbox）：
  --sandbox           沙箱卡：只建在本机沙箱协调仓，公开看板看不到（默认）
  --public            生产卡：建在生产协调仓的 hiveteam-demo 项目里，看板可见
                      **不加 --confirm-public 只预演，不写生产**
  --public-dir DIR    生产协调仓路径（默认 $HIVE_DIR，再退 /hive-coord）
  --confirm-public    真写生产（人工确认过才加这个开关）
  --public-prep       生产侧一次性登记（agent 配置），同样受 --confirm-public 管
  --archive-public    只打印演示卡的归档计划与命令（不动手）

其它：
  --dry-run           只打印完整流程，不建卡、不改文件
  --root DIR          演示沙箱根目录（默认 $HOME/.hiveteam-demo）
  --agent NAME        用哪个 agent 认领（默认 demo-agent）
  --title TEXT        演示卡标题（默认「给 README 加一行演示说明」）
  --keep              跑完保留 worktree（默认清理）
  -h, --help          本帮助

演示前先跑一次：sh scripts/demo_seed.sh   （建沙箱 + 看板底图卡）
环境变量：DEMO_ROOT / DEMO_AGENT / HIVE_DIR / HIVE_PY / PYTHON（见 scripts/demo_common.sh）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DEMO_DRY_RUN=1; shift ;;
        --sandbox) MODE=sandbox; shift ;;
        --public) MODE=public; shift ;;
        --public-dir) [ $# -ge 2 ] || demo_die "--public-dir 需要参数"; PUBLIC_COORD=$2; shift 2 ;;
        --confirm-public) CONFIRM_PUBLIC=1; shift ;;
        --public-prep) PUBLIC_PREP=1; shift ;;
        --archive-public) ARCHIVE_PUBLIC=1; shift ;;
        --root) [ $# -ge 2 ] || demo_die "--root 需要参数"; DEMO_ROOT=$2
                DEMO_COORD=$DEMO_ROOT/coord; DEMO_PRODUCT=$DEMO_ROOT/product; shift 2 ;;
        --agent) [ $# -ge 2 ] || demo_die "--agent 需要参数"; AGENT=$2; shift 2 ;;
        --title) [ $# -ge 2 ] || demo_die "--title 需要参数"; TASK_TITLE=$2; shift 2 ;;
        --keep) KEEP=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) demo_die "不认识的参数：$1（用 --help 看用法）" ;;
    esac
done

[ -n "$TASK_TITLE" ] || TASK_TITLE="给 README 加一行演示说明"

# ---------------------------------------------------------------- 生产模式的门
# --public 默认只预演：没有 --confirm-public 就按 dry-run 走，绝不写生产。
# --archive-public 只在生产模式里有意义（归档的对象是生产协调仓里的演示卡）。
if [ "$ARCHIVE_PUBLIC" = 1 ]; then
    MODE=public
fi
if [ "$MODE" = public ]; then
    if [ -z "$PUBLIC_COORD" ]; then
        PUBLIC_COORD=${HIVE_DIR:-/hive-coord}
    fi
    if [ "$CONFIRM_PUBLIC" != 1 ]; then
        DEMO_DRY_RUN=1
    fi
fi

demo_timer_start

# ---------------------------------------------------------------- 卡号
# 沙箱：T-9150 起（demo_common 的 demo_show_tid），连续演示自动换号。
# 生产：T-8800 起 100 个，号被占（任何项目、含归档）就往后挪，挪满就报错让人归档。
demo_tid_taken_any_project() {
    _tid=$1
    [ -f "$DEMO_COORD/tasks/$_tid.md" ] && return 0
    for _f in "$DEMO_COORD"/tasks/*/"$_tid".md; do
        [ -f "$_f" ] && return 0
    done
    for _f in "$DEMO_COORD"/tasks/archive/*/"$_tid".md "$DEMO_COORD"/tasks/*/archive/*/"$_tid".md; do
        [ -f "$_f" ] && return 0
    done
    return 1
}

pick_public_tid() {
    _n=0
    while [ "$_n" -lt "$DEMO_PUBLIC_ID_SPAN" ]; do
        _cand=$(printf 'T-%s' "$((DEMO_PUBLIC_ID_BASE + _n))")
        if ! demo_tid_taken_any_project "$_cand"; then
            printf '%s\n' "$_cand"
            return 0
        fi
        _n=$((_n + 1))
    done
    return 1
}

pick_tid() {
    if [ "$MODE" = public ]; then
        pick_public_tid
        return $?
    fi
    _n=0
    while [ "$_n" -lt 100 ]; do
        _cand=$(demo_show_tid "$_n")
        if ! demo_card_exists "$_cand"; then
            printf '%s\n' "$_cand"
            return 0
        fi
        _n=$((_n + 1))
    done
    return 1
}

# ---------------------------------------------------------------- 生产侧预检
# 只读检查，不改任何东西；预演时不合格只警告（让你看完整个计划），
# 真跑（--confirm-public）时不合格直接停，绝不带着半截前置条件去写生产。
public_preflight() {
    _bad=0
    if [ ! -d "$PUBLIC_COORD" ]; then
        demo_warn "生产协调仓不存在：$PUBLIC_COORD（用 --public-dir 指定，或设 HIVE_DIR）"
        return 1
    fi
    if [ ! -f "$PUBLIC_COORD/hive.py" ] && [ ! -d "$PUBLIC_COORD/tasks" ]; then
        demo_warn "这不像一个协调仓（既没有 hive.py 也没有 tasks/）：$PUBLIC_COORD"
        _bad=1
    fi
    if ! git -C "$PUBLIC_COORD" remote get-url origin >/dev/null 2>&1; then
        demo_warn "生产协调仓没有 origin：hive 的 create/take/submit/land 都要 push，无权远端会 128"
        _bad=1
    fi
    if [ ! -f "$DEMO_PRODUCT/README.md" ]; then
        demo_warn "演示产品仓缺 README.md：先在**这台机器**上跑 sh scripts/demo_seed.sh"
        _bad=1
    fi
    if [ ! -f "$PUBLIC_COORD/agents/$AGENT.json" ]; then
        demo_warn "生产协调仓里没有 agent「$AGENT」的配置：需要一次性登记（--public-prep）"
        _bad=1
    fi
    return "$_bad"
}

public_prep_commands() {
    demo_say "一次性登记（在生产协调仓里给演示 agent 建档，指向演示产品仓）："
    demo_say "  hive --dir $PUBLIC_COORD agent add --name $AGENT --manual \\"
    demo_say "       --abilities code --repo demo=$DEMO_PRODUCT --worktrees $DEMO_ROOT/wt"
}

# ---------------------------------------------------------------- 模式落地
if [ "$MODE" = public ]; then
    DEMO_COORD=$PUBLIC_COORD
    DEMO_PROJECT=$DEMO_PUBLIC_PROJECT
fi

# ---------------------------------------------------------------- 0. 前置检查
demo_step "0/6 前置检查"
if [ "$MODE" = public ]; then
    demo_say "落点：  生产卡（project=$DEMO_PUBLIC_PROJECT / series=$DEMO_PUBLIC_SERIES）"
    demo_say "协调仓：$DEMO_COORD（生产）"
    demo_say "卡号段：T-$DEMO_PUBLIC_ID_BASE ~ T-$((DEMO_PUBLIC_ID_BASE + DEMO_PUBLIC_ID_SPAN - 1))（写死，不碰正式号）"
    demo_say "看板：  跑完这张卡在公开看板可见，观众能自己按编号找到"
    if [ "$CONFIRM_PUBLIC" = 1 ]; then
        demo_say "写生产：**已授权**（--confirm-public）"
    else
        demo_say "写生产：**未授权** —— 本次只预演，生产仓一个字都不会改"
    fi
else
    demo_say "落点：  沙箱卡（project=$DEMO_PROJECT）"
    demo_say "协调仓：$DEMO_COORD（本机沙箱，origin=本地裸仓）"
    demo_say "看板：  **这张卡不在公开看板**（公开看板读生产协调仓）；"
    demo_say "        观众核对走「本地卡面 + 终端证据」，口播要如实说这是沙箱卡"
fi
demo_say "沙箱：  $DEMO_ROOT"
demo_say "产品仓：$DEMO_PRODUCT"
demo_say "agent： $AGENT"
demo_say "需求：  $TASK_TITLE"
demo_require_python
demo_require_git

if [ "$MODE" = public ]; then
    if public_preflight; then
        demo_say "生产侧预检：通过"
    else
        if [ "$CONFIRM_PUBLIC" = 1 ]; then
            demo_die "生产侧预检没过，停在这里（带上 --public-prep 补登记，或先看上面的提示）"
        fi
        demo_say "生产侧预检：有未就绪项（上面已列出），预演继续"
        public_prep_commands
        if [ "$PUBLIC_PREP" = 1 ] && [ "$CONFIRM_PUBLIC" = 1 ]; then
            demo_die "预检未过，登记也随之取消（先解决上面的问题）"
        fi
    fi
fi

if ! demo_dry; then
    if [ "$MODE" = public ]; then
        [ -d "$DEMO_COORD/tasks" ] \
            || demo_die "生产协调仓缺 tasks/：$DEMO_COORD（路径不对？用 --public-dir 指定）"
    else
        [ -f "$DEMO_COORD/hive.py" ] \
            || demo_die "演示沙箱还没建：先跑 sh scripts/demo_seed.sh"
    fi
    [ -f "$DEMO_PRODUCT/README.md" ] \
        || demo_die "演示产品仓缺 README.md：先跑 sh scripts/demo_seed.sh"
fi

# 生产侧一次性登记：只有「明确授权 + 明确要求」才做，且只补 agent 配置这一项。
if [ "$MODE" = public ] && [ "$PUBLIC_PREP" = 1 ] && [ "$CONFIRM_PUBLIC" = 1 ]; then
    demo_step "0b/6 生产侧一次性登记（agent 配置）"
    if [ -f "$PUBLIC_COORD/agents/$AGENT.json" ]; then
        demo_say "$AGENT 已存在，跳过"
    else
        demo_hive agent add --name "$AGENT" --manual --abilities code \
            --repo "demo=$DEMO_PRODUCT" --worktrees "$DEMO_ROOT/wt" \
            >/dev/null 2>&1 \
            || demo_die "登记 $AGENT 到生产协调仓失败"
        demo_say "已在生产协调仓登记 $AGENT（只写 agents/$AGENT.json）"
    fi
    demo_mark "生产侧登记"
fi

# --archive-public 只打印计划与命令，不动手（归档是运维动作，不该在演示现场跑）。
if [ "$ARCHIVE_PUBLIC" = 1 ]; then
    demo_step "演示卡归档计划（${DEMO_PUBLIC_ARCHIVE_DAYS} 天热窗口）"
    if [ -d "$DEMO_COORD/tasks/$DEMO_PUBLIC_PROJECT" ]; then
        _n=0
        for _f in "$DEMO_COORD/tasks/$DEMO_PUBLIC_PROJECT"/T-*.md; do
            [ -f "$_f" ] && _n=$((_n + 1))
        done
        demo_say "$DEMO_PUBLIC_PROJECT 下现有 $_n 张卡（不删，留给观众核对）"
    else
        demo_say "$DEMO_PUBLIC_PROJECT 下还没有卡"
    fi
    demo_say "预演：hive --dir $DEMO_COORD archive --days $DEMO_PUBLIC_ARCHIVE_DAYS"
    demo_say "真收：hive --dir $DEMO_COORD archive --days $DEMO_PUBLIC_ARCHIVE_DAYS --apply"
    demo_say "（冷卡会被收进 tasks/$DEMO_PUBLIC_PROJECT/archive/YYYY-MM/，卡面不丢）"
    exit 0
fi

TID=$(pick_tid) || {
    if [ "$MODE" = public ]; then
        demo_die "演示卡号段 T-$DEMO_PUBLIC_ID_BASE~ 已用完：先归档（见 --archive-public）"
    fi
    demo_die "演示卡号用光了（T-9150 起 100 个都占了）：跑 demo_seed.sh --clean"
}
demo_mark "前置检查完成"

# ---------------------------------------------------------------- 1. 建卡
demo_step "1/6 建卡：把观众的需求变成一张任务卡"
demo_say "卡号：$TID"
demo_say "标题：$TASK_TITLE"
demo_say "仓：  demo（演示产品仓，代码不动真实项目）"
demo_say "改动范围：README.md（只改一行，观众能看懂）"
set -- task new --id "$TID" --title "$TASK_TITLE" --repo demo \
    --paths README.md --verify "test -f README.md" --needs code --priority P1
if [ "$DEMO_PROJECT" != default ]; then
    set -- "$@" --project "$DEMO_PROJECT" --series "$DEMO_PUBLIC_SERIES"
    demo_say "项目：$DEMO_PROJECT（独立命名空间，与正式卡隔离）"
    demo_say "系列：$DEMO_PUBLIC_SERIES（一次能看全本次演示的所有卡）"
fi
if demo_dry; then
    demo_say "(dry-run) 将执行：hive --dir $DEMO_COORD $*"
else
    demo_hive "$@" >/dev/null 2>&1 || demo_die "建卡失败（$TID）"
    demo_say "已建卡 $TID —— 卡面在 $(demo_card_path "$TID")"
fi
demo_mark "建卡"

# ---------------------------------------------------------------- 2. 认领
demo_step "2/6 agent 认领：抢到租约，拿到独立工作目录"
if demo_dry; then
    demo_say "(dry-run) 将执行：hive take $TID --agent $AGENT"
    demo_say "(dry-run) 结果：worktree 出现在 $DEMO_ROOT/wt/$TID"
else
    demo_hive take "$TID" --agent "$AGENT" >/dev/null 2>&1 \
        || demo_die "$AGENT 认领 $TID 失败（可能被别的 agent 抢先）"
    [ -d "$DEMO_ROOT/wt/$TID" ] \
        || demo_die "认领成功但没有 worktree：$DEMO_ROOT/wt/$TID"
    demo_say "agent 已认领 —— $AGENT 拿到租约"
    demo_say "工作目录：$DEMO_ROOT/wt/$TID"
fi
demo_mark "认领"

# ---------------------------------------------------------------- 3. 交付
demo_step "3/6 交付：agent 在 worktree 里真的改一行"
DEMO_LINE="- 演示说明（$TID）：这张卡由 $AGENT 在 $(date '+%Y-%m-%d %H:%M') 现场完成。"
demo_say "改动：在 README.md 末尾加一行"
demo_say "内容：$DEMO_LINE"
if demo_dry; then
    demo_say "(dry-run) 将追加这一行，并写 .hive/summary.md"
else
    _wt=$DEMO_ROOT/wt/$TID
    printf '%s\n' "$DEMO_LINE" >> "$_wt/README.md" || demo_die "改 README 失败"
    mkdir -p "$_wt/.hive" || demo_die "建 .hive 目录失败"
    {
        printf '演示卡 %s：%s\n' "$TID" "$TASK_TITLE"
        printf '改动：README.md 末尾加一行演示说明。\n'
        printf '执行者：%s（现场演示，真实改动）。\n' "$AGENT"
        if [ "$MODE" = public ]; then
            printf '落点：生产卡（project=%s / series=%s），公开看板可见。\n' \
                "$DEMO_PUBLIC_PROJECT" "$DEMO_PUBLIC_SERIES"
        else
            printf '落点：沙箱卡（%s），只在本地协调仓，公开看板看不到。\n' "$DEMO_COORD"
        fi
    } > "$_wt/.hive/summary.md"
    demo_say "已改 $(wc -l < "$_wt/README.md" | tr -d ' ') 行 README，并写好 summary"
fi
demo_mark "交付"

# ---------------------------------------------------------------- 4. 验收 + 5. 合入
demo_step "4/6 验收：hive 跑卡面里的验收命令"
demo_say "验收命令：test -f README.md（卡面里写的，不是脚本现编的）"
if demo_dry; then
    demo_say "(dry-run) 将执行：hive submit $TID"
    demo_say "(dry-run) 结果：verify 逐条报退出码，全部 0 才算过"
else
    demo_hive submit "$TID" >/dev/null 2>&1 \
        || demo_die "提交/验收失败（$TID）：看上面 hive 的输出"
    demo_say "验收通过 —— 结果已推到 res/$TID 分支"
fi
demo_mark "验收"

demo_step "5/6 合入：把 task 分支合进 main 并关闭卡"
if demo_dry; then
    demo_say "(dry-run) 将执行：hive land $TID --apply"
    demo_say "(dry-run) 结果：main 前进一个提交，卡面 state=done"
else
    demo_hive land "$TID" --apply >/dev/null 2>&1 \
        || demo_die "合入失败（$TID）：可能是 main 有冲突，看上面输出"
    demo_say "已合入并关闭 —— main 前进一个提交"
fi
demo_mark "合入"

# ---------------------------------------------------------------- 6. 证据
demo_step "6/6 证据：现场可核对的三样东西"
if demo_dry; then
    demo_say "(dry-run) 将打印："
    demo_say "  commit  land 之后的 main head（7 位短 sha）"
    demo_say "  分支    task/$TID（合入后已删除）"
    demo_say "  结果    results/$TID.json 里的 verify[].code 全 0"
    demo_say "  核对    由落点决定：沙箱卡指本地卡面，生产卡指公开看板「已完成」列"
else
    _head=$(git -C "$DEMO_PRODUCT" rev-parse --short HEAD 2>/dev/null || echo "?")
    demo_say "commit  $_head（演示产品仓 main 上的真实提交）"
    demo_say "diff    git -C $DEMO_PRODUCT show --stat $_head"
    demo_say "卡面    $(demo_card_path "$TID")  state=$(sed -n 's/^state: //p' "$(demo_card_path "$TID")" | head -1)"
    if [ -f "$DEMO_COORD/results/$TID.json" ]; then
        demo_say "结果    $DEMO_COORD/results/$TID.json（verify 全绿）"
    fi
    demo_say "分支    task/$TID 已随 land 删除（分支列表干净）"
fi

# 观众核对指引：这一段是 T-0727 的重点 —— 观众必须能**自己**核到，不能靠主持人暗示。
if [ "$MODE" = public ]; then
    demo_step "观众核对（生产卡版）：这张卡在公开看板上"
    demo_say "看板：  https://hiveteam.quye.com/dashboard"
    demo_say "卡号：  $TID（就在上面「1/6 建卡」那行打印的编号，不是事后编的）"
    demo_say "在哪列：已完成（最右一列）；按编号找，或看系列 $DEMO_PUBLIC_SERIES"
    demo_say "自查：  https://hiveteam.quye.com/api/card/$TID  （返回这张卡的卡面与验收结果）"
    demo_say "也可命令行自查："
    demo_say "  curl -s https://hiveteam.quye.com/api/summary | grep -o \"$TID\""
    demo_say "说明：  这张是**生产卡**（project=$DEMO_PUBLIC_PROJECT），演示后不删，留着给人复核。"
else
    demo_step "观众核对（沙箱卡版）：这张卡**不在**公开看板上"
    demo_say "先如实说：本次用的是沙箱模式，卡建在本机独立协调仓，"
    demo_say "          公开看板读的是生产协调仓，所以看板上**找不到**这张卡（这是设计，不是故障）。"
    demo_say "请观众核对这三样（都在本机、都能当场打开）："
    demo_say "  1) 卡面文件  $(demo_card_path "$TID")   ← state 那一行是 done"
    demo_say "  2) 终端证据  上面打印的 commit 短 sha + git -C $DEMO_PRODUCT show --stat <sha>"
    demo_say "  3) 验收结果  $DEMO_COORD/results/$TID.json（verify[].code 全 0）"
    demo_say "要在公开看板上看这张卡，改用：sh scripts/demo_taskasroom.sh --public（须人工确认）"
fi
demo_mark "证据"

if ! demo_dry && [ "$KEEP" = 0 ]; then
    demo_drop_worktree "$TID"
    demo_say "已清理 worktree（要留档加 --keep；卡面与结果不删）"
fi

demo_step "演示结束"
if demo_dry && [ "$MODE" = public ] && [ "$CONFIRM_PUBLIC" != 1 ]; then
    demo_say "本次是**预演**：生产协调仓一个字都没写。"
    demo_say "确认要写生产后，再加 --confirm-public 重跑同一条命令："
    demo_say "  sh scripts/demo_taskasroom.sh --public$([ -n "$PUBLIC_COORD" ] && printf ' --public-dir %s' "$PUBLIC_COORD") --confirm-public"
fi
demo_say "总耗时 $(demo_elapsed)s（目标 < 300s）"
if [ "$(demo_elapsed)" -lt 300 ]; then
    demo_say "结论：达标"
else
    demo_warn "结论：超过 5 分钟目标，检查是否网络/磁盘慢"
fi
if [ "$MODE" = public ]; then
    _n=0
    for _f in "$DEMO_COORD/tasks/$DEMO_PUBLIC_PROJECT"/T-*.md; do
        [ -f "$_f" ] && _n=$((_n + 1))
    done
    demo_say "看板数据：$DEMO_PUBLIC_PROJECT 里已有 $_n 张卡（公开看板可见）"
    demo_say "归档：  sh scripts/demo_taskasroom.sh --public --archive-public   # 只看计划"
else
    demo_say "看板数据：$DEMO_COORD 里已有 $(ls "$DEMO_COORD/tasks"/*.md 2>/dev/null | wc -l | tr -d ' ') 张卡（沙箱，公开看板看不到）"
fi
demo_say "再演示一次：sh scripts/demo_taskasroom.sh   （会自动换新卡号）"
