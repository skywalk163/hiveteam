#!/bin/sh
# 演示脚本共用工具（POSIX sh；FreeBSD /bin/sh 与 dash 均可跑）。
#
# 设计口径（T-0673）：
#   * 演示**不碰生产**：所有 hive 写操作只发生在 $DEMO_COORD（独立协调仓），
#     绝不指向真实项目的 hive 仓；集群状态目录也单独指到沙箱里。
#   * 演示**可复跑**：默认落在 $DEMO_ROOT（--root 可覆盖），第二次跑复用同一套
#     底图卡，不重号、不互相踩。
#   * 演示**不伪造**：底图卡真的走完 create→take→改文件→submit→land，
#     state=done 是 hive 自己写的，脚本不改卡面。
#
# 环境变量（都可覆盖）：
#   DEMO_ROOT        演示沙箱根目录（默认 $HOME/.hiveteam-demo）
#   DEMO_COORD       协调仓目录（默认 $DEMO_ROOT/coord）
#   DEMO_PRODUCT     演示「产品仓」目录（默认 $DEMO_ROOT/product）
#   DEMO_AGENT       agent 名（默认 demo-agent）
#   DEMO_AGENT_ALT   备用 agent 名（默认 demo-agent-b）
#   DEMO_PROJECT     hive 项目命名空间（默认 default）
#   DEMO_ID_BASE     seed 卡号起点（默认 9100）
#   DEMO_HIVE_REPO   hive 工具仓目录（默认与 hiveteam 同级的 hive/）
#   HIVE_PY          hive.py 路径（最高优先）
#   PYTHON           解释器（默认 python3；Windows 可给 python）
#
# 不用 `set -e`：演示要「失败即停但说清停在哪」，显式 die 更可控。

DEMO_SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DEMO_REPO_ROOT=$(CDPATH= cd -- "$DEMO_SCRIPT_DIR/.." && pwd)

DEMO_ROOT=${DEMO_ROOT:-$HOME/.hiveteam-demo}
DEMO_COORD=${DEMO_COORD:-$DEMO_ROOT/coord}
DEMO_PRODUCT=${DEMO_PRODUCT:-$DEMO_ROOT/product}
# worktree 根必须**只**在沙箱里：继承开发机的 HIVE_WORKTREES 会把 worktree
# 建到真实项目目录下（T-0673 实测踩到）。这里不接受外部覆盖。
DEMO_WT=$DEMO_ROOT/wt
DEMO_AGENT=${DEMO_AGENT:-demo-agent}
DEMO_AGENT_ALT=${DEMO_AGENT_ALT:-demo-agent-b}
DEMO_PROJECT=${DEMO_PROJECT:-default}
DEMO_ID_BASE=${DEMO_ID_BASE:-9100}
PYTHON=${PYTHON:-python3}

DEMO_DRY_RUN=0
DEMO_T0=0

# ---------------------------------------------------------------- 输出
demo_say() { printf '[演示] %s\n' "$*"; }
demo_step() { printf '\n[演示] ===== %s =====\n' "$*"; }
demo_die() { printf '[演示] 失败：%s\n' "$*" >&2; exit 1; }
demo_warn() { printf '[演示] 注意：%s\n' "$*" >&2; }
demo_dry() { [ "$DEMO_DRY_RUN" = 1 ]; }

# 干跑时只打印「本来要做什么」，绝不执行。
demo_run() {
    if demo_dry; then
        printf '[演示] (dry-run) 将执行：%s\n' "$*"
        return 0
    fi
    "$@"
}

# ---------------------------------------------------------------- 计时
demo_timer_start() { DEMO_T0=$(date +%s); }
demo_elapsed() { _now=$(date +%s); printf '%s' "$((_now - DEMO_T0))"; }
demo_mark() { printf '[演示] 计时 %s（累计 %ss）\n' "$*" "$(demo_elapsed)"; }

# ---------------------------------------------------------------- hive 定位
demo_hive_py() {
    if [ -n "${HIVE_PY:-}" ] && [ -f "${HIVE_PY}" ]; then
        printf '%s\n' "$HIVE_PY"
        return 0
    fi
    if [ -n "${DEMO_HIVE_REPO:-}" ] && [ -f "$DEMO_HIVE_REPO/hive.py" ]; then
        printf '%s\n' "$DEMO_HIVE_REPO/hive.py"
        return 0
    fi
    if [ -f "$DEMO_REPO_ROOT/../hive/hive.py" ]; then
        printf '%s\n' "$DEMO_REPO_ROOT/../hive/hive.py"
        return 0
    fi
    if command -v hive >/dev/null 2>&1; then
        command -v hive
        return 0
    fi
    return 1
}

# 统一的 hive 调用。
# 钉死 UTF-8：Windows 控制台是 GBK 时 hive 的 JSON 输出会 UnicodeEncodeError，
# 退出码变 1，把「命令成功」误判成失败（T-0673 实测踩到）。
# 钉死 claim 后端 / 集群状态目录 / worktree 根：演示仓是独立协调仓，
# **不能**继承开发机上指向真实项目的 HIVE_WORKTREES，否则 worktree 会跑到
# 生产目录里（T-0673 实测：卡片 T-9100 的 worktree 落进了 .worktrees/scnet-win）。
demo_hive() {
    _hp=$(demo_hive_py) || demo_die "找不到 hive.py：设 DEMO_HIVE_REPO=<hive 仓> 或 HIVE_PY=<hive.py>"
    PYTHONIOENCODING=utf-8 \
    HIVE_CLAIM_BACKEND=${DEMO_CLAIM_BACKEND:-git} \
    HIVE_CLUSTER_STATE=$DEMO_ROOT/cluster-state \
    HIVE_WORKTREES=$DEMO_WT \
        "$PYTHON" "$_hp" --dir "$DEMO_COORD" "$@"
}

demo_hive_quiet() { demo_hive "$@" >/dev/null 2>&1; }

# ---------------------------------------------------------------- 前置检查
demo_require_python() {
    command -v "$PYTHON" >/dev/null 2>&1 \
        || demo_die "找不到 $PYTHON：设 PYTHON=python3 或 PYTHON=python"
    # dry-run 只打印流程、不执行任何 hive 命令，因此没有 hive.py 也该能跑通
    # （验收判据要求"--dry-run 能打印完整步骤"）。真跑才严格要求。
    if demo_dry; then
        if demo_hive_py >/dev/null 2>&1; then
            demo_say "hive.py：$(demo_hive_py)"
        else
            demo_warn "dry-run 未探测到 hive.py（真跑前设 DEMO_HIVE_REPO 或 HIVE_PY）"
        fi
        return 0
    fi
    demo_hive_py >/dev/null 2>&1 \
        || demo_die "找不到 hive.py：设 DEMO_HIVE_REPO=<hive 仓目录> 或 HIVE_PY=<hive.py>"
}

demo_require_git() {
    command -v git >/dev/null 2>&1 || demo_die "找不到 git"
}

# ---------------------------------------------------------------- 卡号
# seed 卡 T-<ID_BASE+0..49>，演示卡 T-<ID_BASE+50..>，两段互不重叠。
demo_seed_tid() { printf 'T-%s\n' "$((DEMO_ID_BASE + $1))"; }
demo_show_tid() { printf 'T-%s\n' "$((DEMO_ID_BASE + 50 + $1))"; }

# 卡面文件路径（默认项目在 tasks/ 平铺，非默认项目在 tasks/<project>/）。
demo_card_path() {
    if [ "$DEMO_PROJECT" = default ]; then
        printf '%s/tasks/%s.md\n' "$DEMO_COORD" "$1"
    else
        printf '%s/tasks/%s/%s.md\n' "$DEMO_COORD" "$DEMO_PROJECT" "$1"
    fi
}

demo_card_exists() { [ -f "$(demo_card_path "$1")" ]; }

# 演示沙箱里的仓都要有 origin：hive 的 create/take/submit/land 都会 push 到
# origin，没有远端会直接 128 失败。演示用裸仓当 origin，全程离线自洽。
demo_bare_remote() {
    _bare=$1
    if [ -d "$_bare" ] && [ -f "$_bare/HEAD" ]; then
        return 0
    fi
    mkdir -p "$_bare" || return 1
    git init -q --bare "$_bare" >/dev/null 2>&1 || return 1
}

# 给一个工作仓配好 origin（已配则不动）。
demo_ensure_origin() {
    _repo=$1
    _url=$2
    if git -C "$_repo" remote get-url origin >/dev/null 2>&1; then
        return 0
    fi
    git -C "$_repo" remote add origin "$_url" >/dev/null 2>&1 || return 1
    return 0
}

# ---------------------------------------------------------------- seed 内容
# 底图卡标题（不重复、看得出是演示数据，且都是"一句话能讲清"的小改动）。
seed_title() {
    case "$1" in
        0) printf '给 README 补一句项目定位\n' ;;
        1) printf '给 README 加一行运行方式\n' ;;
        2) printf '给 README 加一节贡献说明\n' ;;
        3) printf '给 README 加一行许可声明\n' ;;
        4) printf '给 README 加一节联系方式\n' ;;
        5) printf '给 README 加一行致谢\n' ;;
        6) printf '给 README 加一节更新记录\n' ;;
        7) printf '给 README 加一行已知限制\n' ;;
        *) printf '给 README 加一行演示说明 %s\n' "$1" ;;
    esac
}

seed_line() {
    case "$1" in
        0) printf '蜂巢小队：一人公司的 Agent 协作工作台。\n' ;;
        1) printf '运行方式：sh scripts/demo_taskasroom.sh（详见 docs/p3-演示剧本.md）。\n' ;;
        2) printf '贡献说明：改动请走任务卡，一张卡一个可复验的交付。\n' ;;
        3) printf '许可：内部项目，暂不公开。\n' ;;
        4) printf '联系方式：见仓库 issue 模板。\n' ;;
        5) printf '致谢：hive 调度内核与 Buzz 审计现场。\n' ;;
        6) printf '更新记录：演示沙箱，内容由 demo_seed.sh 生成。\n' ;;
        7) printf '已知限制：演示沙箱，不含生产数据。\n' ;;
        *) printf '演示说明 %s：这张卡由演示脚本真实走完闭环。\n' "$1" ;;
    esac
}

# 在演示产品仓里真改一行（这是"交付物"，不是占位符）。
seed_apply_edit() {
    _idx=$1
    _line=$(seed_line "$_idx")
    [ -f "$DEMO_PRODUCT/README.md" ] || demo_die "产品仓没有 README.md"
    printf '%s\n' "$_line" >> "$DEMO_PRODUCT/README.md" \
        || demo_die "写 README 失败"
}

# 一张底图卡的完整闭环：create → take → 改文件 → submit → land。
# 全部用真实 hive 子命令，state=done 由 hive 写。
seed_one_card() {
    _tid=$1
    _title=$2
    _idx=$3
    demo_hive task new --id "$_tid" --title "$_title" --repo demo \
        --paths README.md --verify "test -f README.md" \
        --needs code --priority P1 >/dev/null 2>&1 \
        || return 1
    demo_hive take "$_tid" --agent "$DEMO_AGENT" >/dev/null 2>&1 || return 1
    _wt=$DEMO_ROOT/wt/$_tid
    [ -d "$_wt" ] || return 1
    seed_apply_edit "$_idx"
    # 把改动搬进 worktree（take 建的是产品仓 main 的 worktree）。
    cp "$DEMO_PRODUCT/README.md" "$_wt/README.md" 2>/dev/null \
        || { printf '%s\n' "$(seed_line "$_idx")" >> "$_wt/README.md"; }
    mkdir -p "$_wt/.hive"
    {
        printf '演示底图卡 %s\n' "$_tid"
        printf '改动：%s\n' "$_title"
        printf '用途：现场看板的"已完成"底图，真实走完 create→take→submit→land。\n'
    } > "$_wt/.hive/summary.md"
    demo_hive submit "$_tid" >/dev/null 2>&1 || return 1
    demo_hive land "$_tid" --apply >/dev/null 2>&1 || return 1
    return 0
}

# 清理一张卡留下的 worktree（演示前复位用；失败不致命）。
demo_drop_worktree() {
    _tid=$1
    if [ -d "$DEMO_ROOT/wt/$_tid" ]; then
        git -C "$DEMO_PRODUCT" worktree remove --force "$DEMO_ROOT/wt/$_tid" \
            >/dev/null 2>&1 || rm -rf "$DEMO_ROOT/wt/$_tid"
    fi
    git -C "$DEMO_PRODUCT" branch -D "task/$_tid" >/dev/null 2>&1 || true
}
