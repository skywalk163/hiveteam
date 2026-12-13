#!/bin/sh
# P4 文档判据 T-0728：README 路径断言 + 线上可探测（不可达 WARN）+ 未达成项标注。
#
# 平台口径（沿用 scripts/p4_demo_public_check.sh 的踩坑结论）：
#   * 文本断言只用 shell 内建（read + case + test），不调用 grep / head / tail /
#     awk / sed / wc —— 判据机上这些可能缺，缺了会 exit 255 假失败，看着像产物坏了；
#   * 不用 `!` 取反、不用 `$()` 取值，避免某些 Windows 判据环境把 POSIX 判据判成假失败；
#   * 线上探测只 WARN 不计失败（网络抖动 / 503 warming 都不该让文档判据挂掉）。
#
# 退出码：0 = README 每个路径都存在 且 未达成项标注齐全；1 = 有断言失败。
#
# 用法：bash scripts/p4_docs_check.sh
#       P4_ONLINE_BASE=http://127.0.0.1:8099 bash scripts/p4_docs_check.sh

set -u

# 仓库根：不做 command substitution，只靠 $0 的相对位置
case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..
README=$ROOT/README.md
ONLINE_BASE=${P4_ONLINE_BASE:-https://hiveteam.quye.com/dashboard}

PASS=0
FAIL=0
WARN=0
PATHS_OK=0
BT='`'

ok()   { PASS=$((PASS + 1)); printf '  [PASS] %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  [FAIL] %s\n' "$*"; }
warn() { WARN=$((WARN + 1)); printf '  [WARN] %s\n' "$*"; }
head1(){ printf '\n== %s ==\n' "$*"; }

# line_has <file> <literal> → 0 = 文件里出现过这个子串（纯内建）
line_has() {
    if [ -f "$1" ]; then
        _lpat=$2
        while IFS= read -r _ll || [ -n "${_ll:-}" ]; do
            case "$_ll" in
                *"$_lpat"*) return 0 ;;
            esac
        done < "$1"
    fi
    return 1
}

# check_path_token <token>：只认"含 / 且不以 / 开头"的相对路径；
# URL、命令串、路由（/api/*）、裸文件名都不算，避免误报。
check_path_token() {
    _t=$1
    case $_t in
        '') return 0 ;;
    esac
    case $_t in
        http://*|https://*|/*|*' '*|*':'*|*'='*|'#'*|'?'*|'*'*) return 0 ;;
    esac
    case $_t in
        */*) ;;
        *) return 0 ;;
    esac
    case $_t in
        */) _t=${_t%/} ;;
    esac
    if [ -e "$ROOT/$_t" ]; then
        PATHS_OK=$((PATHS_OK + 1))
        return 0
    fi
    bad "README 引用的路径不存在：$_t"
    return 1
}

# 从一行里抽出 markdown 链接目标与反引号 token，逐个走 check_path_token
scan_paths_in_line() {
    _s=$1
    # [text](target)
    _r=$_s
    while :; do
        case $_r in
            *']('*)
                _aft=${_r#*']('}
                case $_aft in
                    *')'*)
                        _tok=${_aft%%')'*}
                        _r=${_aft#*')'}
                        check_path_token "$_tok"
                        ;;
                    *) break ;;
                esac
                ;;
            *) break ;;
        esac
    done
    # `token`
    _r=$_s
    while :; do
        case $_r in
            *"$BT"*)
                _aft=${_r#*"$BT"}
                case $_aft in
                    *"$BT"*)
                        _tok=${_aft%%"$BT"*}
                        _r=${_aft#*"$BT"}
                        check_path_token "$_tok"
                        ;;
                    *) break ;;
                esac
                ;;
            *) break ;;
        esac
    done
}

head1 "A. README 基本断言"
if [ -f "$README" ]; then
    ok "README.md 存在"
else
    bad "README.md 不存在：$README"
fi
for _kw in '未验证' '真人' '刚补' '宽松档'; do
    if line_has "$README" "$_kw"; then
        ok "未达成项标注存在：「${_kw}」"
    else
        bad "未达成项标注缺失：「${_kw}」"
    fi
done
if line_has "$README" 'https://hiveteam.quye.com/dashboard'; then
    ok "线上地址已写入 README"
else
    bad "README 缺线上地址 https://hiveteam.quye.com/dashboard"
fi

head1 "B. README 必须提到的路径（提到 + 真实存在）"
# 目录、证据文档、脚本、看板文件；既断言 README 写了，也断言磁盘上有。
for _p in \
    web/ scripts/ deploy/ docs/ bridge/ contracts/ tests/ \
    web/dashboard.html web/zh-stack.html web/sample-summary.json \
    docs/架构.md docs/技术说明.md docs/事件映射契约.md \
    docs/d1d3-验收.md docs/d4-云底座.md docs/d6-身份体系.md \
    docs/d7-ecs-上线记录.md docs/d14-闭环验收.md \
    docs/p3-验收.md docs/p3-看板联调.md \
    docs/p4-压测报告.md docs/p4-认证档位.md docs/项目计划-30天.md \
    scripts/p3_accept.sh scripts/p4_demo_public_check.sh scripts/p4_docs_check.sh \
    deploy/golive.sh
do
    if line_has "$README" "$_p"; then
        if [ -e "$ROOT/$_p" ]; then
            PATHS_OK=$((PATHS_OK + 1))
        else
            bad "README 提到但磁盘不存在：$_p"
        fi
    else
        bad "README 未提到应有路径：$_p"
    fi
done
ok "README 关键路径与证据文档链接已逐项核对"

head1 "C. 反向扫描：README 里每个路径都必须存在"
if [ -f "$README" ]; then
    while IFS= read -r _line || [ -n "${_line:-}" ]; do
        scan_paths_in_line "$_line"
    done < "$README"
    ok "扫描完成，累计校验路径 $PATHS_OK 处"
else
    bad "README 缺失，无法扫描路径"
fi

head1 "D. 线上地址可探测（不可达只 WARN）"
curl -sS -f -o /dev/null --max-time 8 -L "$ONLINE_BASE" >/dev/null 2>&1
_prc=$?
case $_prc in
    0)   ok "线上可达：$ONLINE_BASE" ;;
    127) warn "判据机无 curl，跳过线上探测：$ONLINE_BASE" ;;
    *)   warn "线上不可达（rc=${_prc}，可能网络/503 warming）：${ONLINE_BASE} —— 不计失败" ;;
esac

head1 "汇总"
printf '  通过 %s / 失败 %s / 警告 %s / 路径校验 %s 处\n' "$PASS" "$FAIL" "$WARN" "$PATHS_OK"
if [ "$FAIL" -eq 0 ]; then
    printf '  结论：PASS —— README 路径齐全、未达成项已标注\n'
    exit 0
fi
printf '  结论：FAIL —— 见上面的 [FAIL] 行\n'
exit 1
