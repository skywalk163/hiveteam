#!/bin/sh
# 演示数据准备：把一个**独立**的演示沙箱从零建起来，并预置若干张
# 真实走完闭环的「已完成卡」，让看板在现场不是空的。
#
# 用法：
#   sh scripts/demo_seed.sh --dry-run          # 只打印将创建什么，不动盘
#   sh scripts/demo_seed.sh                    # 真的建（幂等，可重复跑）
#   sh scripts/demo_seed.sh --root /tmp/demo   # 换沙箱根目录
#   sh scripts/demo_seed.sh --clean            # 先删掉沙箱再重建
#
# 纪律：
#   * **不碰生产**：所有 hive 写操作只在 $DEMO_COORD 里，绝不指向真实项目协调仓；
#   * **不伪造结果**：每张底图卡都真的走 create → take → 改文件 → submit → land，
#     卡面 state 是 hive 自己写的 done，不是脚本手改的；
#   * **幂等**：已有同号卡就跳过，第二次跑不会重号也不会冲突。
#
# 产出：
#   $DEMO_ROOT/coord      演示协调仓（含 agents/ 与 tasks/）
#   $DEMO_ROOT/product    演示「产品仓」（main 上只有 README）
#   $DEMO_ROOT/wt         worktree 根
#   $DEMO_ROOT/seed.json  本次 seed 的卡号清单（演示脚本据此挑卡）

set -u

. "$(dirname -- "$0")/demo_common.sh"

SEED_COUNT=6
CLEAN=0

usage() {
    cat <<'EOF'
用法：sh scripts/demo_seed.sh [选项]

  --dry-run        只打印将创建什么，不写任何文件
  --root DIR       演示沙箱根目录（默认 $HOME/.hiveteam-demo）
  --count N        预置几张已完成卡（默认 6）
  --agent NAME     演示 agent 名（默认 demo-agent）
  --clean          先删除沙箱再重建（会丢掉上一次的演示记录）
  -h, --help       本帮助

环境变量：DEMO_ROOT / DEMO_AGENT / HIVE_PY / PYTHON（见 scripts/demo_common.sh）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DEMO_DRY_RUN=1; shift ;;
        --root) [ $# -ge 2 ] || demo_die "--root 需要参数"; DEMO_ROOT=$2
                DEMO_COORD=$DEMO_ROOT/coord; DEMO_PRODUCT=$DEMO_ROOT/product; shift 2 ;;
        --count) [ $# -ge 2 ] || demo_die "--count 需要参数"; SEED_COUNT=$2; shift 2 ;;
        --agent) [ $# -ge 2 ] || demo_die "--agent 需要参数"; DEMO_AGENT=$2; shift 2 ;;
        --clean) CLEAN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) demo_die "不认识的参数：$1（用 --help 看用法）" ;;
    esac
done

demo_timer_start

demo_step "0/5 前置检查"
demo_say "沙箱根目录：$DEMO_ROOT"
demo_say "协调仓：    $DEMO_COORD"
demo_say "产品仓：    $DEMO_PRODUCT"
demo_say "agent：     $DEMO_AGENT（备用 $DEMO_AGENT_ALT）"
demo_say "预置卡数：  $SEED_COUNT 张"
demo_require_python
demo_require_git
_hp=$(demo_hive_py 2>/dev/null || true)
[ -n "$_hp" ] && demo_say "hive.py：   $_hp"

if [ "$CLEAN" = 1 ]; then
    demo_step "1/5 清理旧沙箱"
    if demo_dry; then
        demo_say "(dry-run) 将删除 $DEMO_ROOT"
    else
        # 只删演示沙箱，且必须是本脚本约定的目录形态，避免 --root 手滑删掉家目录。
        case "$DEMO_ROOT" in
            ""|"/"|"$HOME") demo_die "拒绝清理 $DEMO_ROOT（太危险）" ;;
        esac
        rm -rf "$DEMO_ROOT" || demo_die "无法删除 $DEMO_ROOT"
        demo_say "已删除 $DEMO_ROOT"
    fi
else
    demo_step "1/5 保留旧沙箱（幂等）"
    demo_say "不清理；已有同号卡会跳过。要重来加 --clean"
fi

# ---------------------------------------------------------------- 2. 产品仓
demo_step "2/5 准备演示产品仓（含本地裸仓当 origin）"
demo_run mkdir -p "$DEMO_PRODUCT" "$DEMO_ROOT/wt" "$DEMO_ROOT/remotes" \
    || demo_die "无法创建沙箱目录"
# hive 的每个写操作都会 push origin；演示必须全程离线自洽，所以用裸仓当远端。
demo_run demo_bare_remote "$DEMO_ROOT/remotes/product.git" \
    || demo_die "无法创建产品仓远端"
if [ -d "$DEMO_PRODUCT/.git" ]; then
    demo_say "产品仓已存在，复用"
    if ! demo_dry; then
        demo_ensure_origin "$DEMO_PRODUCT" "$DEMO_ROOT/remotes/product.git" \
            || demo_die "无法给产品仓配 origin"
    fi
else
    if demo_dry; then
        demo_say "(dry-run) 将在 $DEMO_PRODUCT 建 git 仓，main 上只有 README.md"
        demo_say "(dry-run) origin → $DEMO_ROOT/remotes/product.git（本地裸仓）"
    else
        (
            cd "$DEMO_PRODUCT" || exit 1
            git init -q -b main . || exit 1
            git config user.email demo@example.invalid
            git config user.name "Hive Demo"
            printf '# 演示用产品仓\n\n这张仓只给现场演示用：agent 会在上面改一行 README。\n' \
                > README.md
            git add README.md && git commit -q -m "init: 演示产品仓" || exit 1
        ) || demo_die "产品仓初始化失败"
        demo_ensure_origin "$DEMO_PRODUCT" "$DEMO_ROOT/remotes/product.git" \
            || demo_die "无法给产品仓配 origin"
        git -C "$DEMO_PRODUCT" push -q -u origin main >/dev/null 2>&1 \
            || demo_die "产品仓首次推送失败"
        demo_say "产品仓已建（main 上只有 README.md，origin=本地裸仓）"
    fi
fi

# ---------------------------------------------------------------- 3. 协调仓
demo_step "3/5 准备演示协调仓（hive init + 本地裸仓 origin）"
demo_run demo_bare_remote "$DEMO_ROOT/remotes/coord.git" \
    || demo_die "无法创建协调仓远端"
if [ -f "$DEMO_COORD/hive.py" ]; then
    demo_say "协调仓已存在，复用"
    if ! demo_dry; then
        demo_ensure_origin "$DEMO_COORD" "$DEMO_ROOT/remotes/coord.git" \
            || demo_die "无法给协调仓配 origin"
    fi
else
    if demo_dry; then
        demo_say "(dry-run) 将 mkdir $DEMO_COORD 并跑 hive init"
        demo_say "(dry-run) origin → $DEMO_ROOT/remotes/coord.git（本地裸仓）"
    else
        mkdir -p "$DEMO_COORD" || demo_die "无法创建 $DEMO_COORD"
        demo_hive init >/dev/null 2>&1 || demo_die "hive init 失败"
        demo_ensure_origin "$DEMO_COORD" "$DEMO_ROOT/remotes/coord.git" \
            || demo_die "无法给协调仓配 origin"
        git -C "$DEMO_COORD" push -q -u origin main >/dev/null 2>&1 \
            || demo_die "协调仓首次推送失败"
        demo_say "协调仓已建（origin=本地裸仓）"
    fi
fi

# ---------------------------------------------------------------- 4. agent
demo_step "4/5 登记 agent 身份"
if demo_dry; then
    demo_say "(dry-run) 将登记 $DEMO_AGENT 与 $DEMO_AGENT_ALT（manual 模式，绑定演示产品仓）"
else
    for _agent in "$DEMO_AGENT" "$DEMO_AGENT_ALT"; do
        demo_hive agent add --name "$_agent" --manual \
            --abilities code docs --capabilities demo \
            --repo "demo=$DEMO_PRODUCT" \
            --worktrees "$DEMO_ROOT/wt" \
            --max-concurrency 1 >/dev/null 2>&1 \
            || demo_die "登记 agent $_agent 失败"
        demo_say "已登记 $_agent"
    done
    # 演示产品仓要登记进协调仓的仓表，否则 take 找不到 repo。
    demo_hive repo bind demo "$DEMO_PRODUCT" >/dev/null 2>&1 \
        || demo_say "（repo bind 跳过：hive 版本差异，take 会用 agent 登记里的路径）"
fi

# ---------------------------------------------------------------- 5. 底图卡
demo_step "5/5 预置 $SEED_COUNT 张「真实走完闭环」的已完成卡"
demo_say "每张都走 create → take → 改文件 → submit → land，state=done 由 hive 写"
i=0
SEEDED=""
while [ "$i" -lt "$SEED_COUNT" ]; do
    tid=$(demo_seed_tid "$i")
    title="底图卡 $((i + 1))：$(seed_title "$i")"
    if demo_dry; then
        demo_say "(dry-run) $tid  $title"
        SEEDED="$SEEDED $tid"
        i=$((i + 1))
        continue
    fi
    if demo_card_exists "$tid"; then
        demo_say "$tid 已存在，跳过"
        SEEDED="$SEEDED $tid"
        i=$((i + 1))
        continue
    fi
    seed_one_card "$tid" "$title" "$i" || demo_die "$tid 预置失败（停在这里，见上面的输出）"
    SEEDED="$SEEDED $tid"
    demo_say "$tid 已交付（state=done）"
    i=$((i + 1))
done

# ---------------------------------------------------------------- 收尾
if demo_dry; then
    demo_step "dry-run 结束（没有写任何文件）"
    demo_say "将创建的卡：$SEEDED"
    demo_say "演示时跑：sh scripts/demo_taskasroom.sh"
    exit 0
fi

{
    printf '{\n  "root": "%s",\n  "coord": "%s",\n  "product": "%s",\n  "agent": "%s",\n  "seeded": [' \
        "$DEMO_ROOT" "$DEMO_COORD" "$DEMO_PRODUCT" "$DEMO_AGENT"
    _first=1
    for _t in $SEEDED; do
        [ "$_first" = 1 ] || printf ', '
        printf '"%s"' "$_t"
        _first=0
    done
    printf ']\n}\n'
} > "$DEMO_ROOT/seed.json" || demo_warn "seed.json 写入失败（不影响演示）"

demo_step "seed 完成"
demo_say "用时 $(demo_elapsed)s"
demo_say "沙箱：$DEMO_ROOT"
demo_say "底图卡：$SEEDED"
demo_say "下一步：sh scripts/demo_taskasroom.sh          # 真的跑一次闭环"
demo_say "        sh scripts/demo_taskasroom.sh --dry-run # 只看流程"
