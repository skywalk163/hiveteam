#!/bin/sh
# Task-as-Room 现场演示：观众看着一张卡从「建」走到「合入」。
#
# 用法：
#   sh scripts/demo_taskasroom.sh --dry-run   # 只打印每一步（不建卡、不改文件）
#   sh scripts/demo_taskasroom.sh             # 真跑一次完整闭环
#   sh scripts/demo_taskasroom.sh --keep      # 跑完保留 worktree（复盘用）
#
# 每一步都打印人类可读进度，并自带计时；总耗时目标 < 5 分钟。
#
# 一次演示做的事（每一步都是真的，没有一步是"演"出来的）：
#   1. 建卡       观众指定的需求 → hive 任务卡（T-xxxx）
#   2. agent 认领  演示 agent 抢到租约，拿到独立 worktree
#   3. 交付        改一行文件 + 写 summary（这是真实改动）
#   4. 验收        hive 跑卡面 verify 命令，逐条报退出码
#   5. 合入        land 把 task 分支合进 main 并关闭卡
#   6. 证据        打印 commit / 分支 / 结果 JSON 里的可复验字段
#
# 边界（卡面红线）：
#   * 不碰生产：只在 $DEMO_ROOT 的独立协调仓里跑，绝不指向真实项目仓；
#   * 不伪造结果：卡面 state=done 是 hive 写的，脚本不改卡面；
#   * 不依赖特定 agent 名：--agent 参数化。

set -u

. "$(dirname -- "$0")/demo_common.sh"

TASK_TITLE=""
KEEP=0
AGENT="$DEMO_AGENT"

usage() {
    cat <<'EOF'
用法：sh scripts/demo_taskasroom.sh [选项]

  --dry-run           只打印完整流程，不建卡、不改文件
  --root DIR          演示沙箱根目录（默认 $HOME/.hiveteam-demo）
  --agent NAME        用哪个 agent 认领（默认 demo-agent）
  --title TEXT        演示卡标题（默认「给 README 加一行演示说明」）
  --keep              跑完保留 worktree（默认清理）
  -h, --help          本帮助

演示前先跑一次：sh scripts/demo_seed.sh   （建沙箱 + 看板底图卡）
环境变量：DEMO_ROOT / DEMO_AGENT / HIVE_PY / PYTHON（见 scripts/demo_common.sh）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DEMO_DRY_RUN=1; shift ;;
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

demo_timer_start

# 找一张没被占用的演示卡号（连续演示多次不冲突）。
pick_tid() {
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

demo_step "0/6 前置检查"
demo_say "沙箱：  $DEMO_ROOT"
demo_say "协调仓：$DEMO_COORD"
demo_say "产品仓：$DEMO_PRODUCT"
demo_say "agent： $AGENT"
demo_say "需求：  $TASK_TITLE"
demo_require_python
demo_require_git

if ! demo_dry && [ ! -f "$DEMO_COORD/hive.py" ]; then
    demo_die "演示沙箱还没建：先跑 sh scripts/demo_seed.sh"
fi
if ! demo_dry && [ ! -f "$DEMO_PRODUCT/README.md" ]; then
    demo_die "演示产品仓缺 README.md：先跑 sh scripts/demo_seed.sh"
fi
demo_mark "前置检查完成"

TID=$(pick_tid) || demo_die "演示卡号用光了（T-9150 起 100 个都占了）：跑 demo_seed.sh --clean"

# ---------------------------------------------------------------- 1. 建卡
demo_step "1/6 建卡：把观众的需求变成一张任务卡"
demo_say "卡号：$TID"
demo_say "标题：$TASK_TITLE"
demo_say "仓：  demo（演示产品仓）"
demo_say "改动范围：README.md（只改一行，观众能看懂）"
if demo_dry; then
    demo_say "(dry-run) 将执行：hive task new --id $TID --title \"$TASK_TITLE\" --repo demo \\"
    demo_say "           --paths README.md --verify \"test -f README.md\" --needs code"
else
    demo_hive task new --id "$TID" --title "$TASK_TITLE" --repo demo \
        --paths README.md --verify "test -f README.md" \
        --needs code --priority P1 >/dev/null 2>&1 \
        || demo_die "建卡失败（$TID）"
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
else
    _head=$(git -C "$DEMO_PRODUCT" rev-parse --short HEAD 2>/dev/null || echo "?")
    demo_say "commit  $_head（main 上的真实提交）"
    demo_say "diff    git -C $DEMO_PRODUCT show --stat $_head"
    demo_say "卡面    $(demo_card_path "$TID")  state=$(sed -n 's/^state: //p' "$(demo_card_path "$TID")" | head -1)"
    if [ -f "$DEMO_COORD/results/$TID.json" ]; then
        demo_say "结果    $DEMO_COORD/results/$TID.json（verify 全绿）"
    fi
    demo_say "分支    task/$TID 已随 land 删除（分支列表干净）"
fi
demo_mark "证据"

if ! demo_dry && [ "$KEEP" = 0 ]; then
    demo_drop_worktree "$TID"
    demo_say "已清理 worktree（要留档加 --keep）"
fi

demo_step "演示结束"
demo_say "总耗时 $(demo_elapsed)s（目标 < 300s）"
if [ "$(demo_elapsed)" -lt 300 ]; then
    demo_say "结论：达标"
else
    demo_warn "结论：超过 5 分钟目标，检查是否网络/磁盘慢"
fi
demo_say "看板数据：$DEMO_COORD 里已有 $(ls "$DEMO_COORD/tasks"/*.md 2>/dev/null | wc -l | tr -d ' ') 张卡"
demo_say "再演示一次：sh scripts/demo_taskasroom.sh   （会自动换新卡号）"
