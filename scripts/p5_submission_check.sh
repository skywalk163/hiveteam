#!/bin/sh
# P5 材料核对 T-0730：三份文档存在 + 说明书三节（各带"证据在哪"）
# + 分镜时长 ≤ 180s + 截图清单 ≥ 5 条。
#
# 平台口径（沿用 scripts/p4_docs_check.sh / p4_demo_public_check.sh）：
#   * 只用 shell 内建（read + case + test + printf），不调用 grep/head/awk/sed/wc；
#   * 不用 `!` 取反、不用 `$()` 命令替换；`$((...))` 是算术展开，不是命令替换；
#   * 缺工具/离线不会让产物被误判为坏。
#
# 用法：
#   bash scripts/p5_submission_check.sh
#   bash scripts/p5_submission_check.sh --section docs   # 只跑文档节（本卡全部判据都在此节）
#   sh   scripts/p5_submission_check.sh -h
#
# 退出码：0 = 全过；1 = 有断言失败。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..
BOOK=$ROOT/docs/作品说明书.md
STORY=$ROOT/docs/录屏分镜.md
SHOTS=$ROOT/docs/截图清单.md
SECTION=all

for _arg in "$@"; do
    case $_arg in
        --section=docs) SECTION=docs ;;
        docs)           SECTION=docs ;;
        --section)      : ;;
        -h|--help)
            printf '%s\n' '用法：bash scripts/p5_submission_check.sh [--section docs]'
            exit 0 ;;
    esac
done

PASS=0
FAIL=0

ok()   { PASS=$((PASS + 1)); printf '  [PASS] %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); printf '  [FAIL] %s\n' "$*"; }
head1(){ printf '\n== %s ==\n' "$*"; }

# line_has <file> <literal> → 0 = 出现过
line_has() {
    if [ -f "$1" ]; then
        _lp=$2
        while IFS= read -r _ll || [ -n "${_ll:-}" ]; do
            case $_ll in
                *"$_lp"*) return 0 ;;
            esac
        done < "$1"
    fi
    return 1
}

# section_has <file> <h2标题片段> <必须出现的串>
# 只看从该 ## 标题到下一个 ## 标题之间的正文（避免别处的字眼被当成证据）。
section_has() {
    if [ -f "$1" ]; then
        _sf=$1; _sh=$2; _sp=$3
        _in=0
        _buf=""
        while IFS= read -r _sl || [ -n "${_sl:-}" ]; do
            if [ "$_in" = 1 ]; then
                case $_sl in "## "*) break ;; esac
            fi
            case $_sl in
                "## "*)
                    case $_sl in
                        *"$_sh"*) _in=1; continue ;;
                    esac
                    ;;
            esac
            if [ "$_in" = 1 ]; then _buf=$_buf"
$_sl"; fi
        done < "$_sf"
        case $_buf in
            *"$_sp"*) return 0 ;;
        esac
    fi
    return 1
}

# MM:SS → 秒，结果放全局变量 TC_SEC（不用 $() 命令替换）
tc_to_sec() {
    _t=$1
    _mm=${_t%%:*}
    _ss=${_t#*:}
    while :; do case $_mm in 0*) _mm=${_mm#0} ;; *) break ;; esac; done
    while :; do case $_ss in 0*) _ss=${_ss#0} ;; *) break ;; esac; done
    if [ -z "$_mm" ]; then _mm=0; fi
    if [ -z "$_ss" ]; then _ss=0; fi
    TC_SEC=$((_mm * 60 + _ss))
}

head1 "A. 三份材料存在"
for _f in "$BOOK" "$STORY" "$SHOTS"; do
    if [ -f "$_f" ]; then
        ok "存在：${_f#$ROOT/}"
    else
        bad "缺文件：${_f#$ROOT/}"
    fi
done

head1 "B. 作品说明书三节齐全，且各有一句证据在哪"
if [ -f "$BOOK" ]; then
    for _sec in '第一页' '第二页' '第三页'; do
        if section_has "$BOOK" "$_sec" '证据在哪'; then
            ok "说明书「$_sec」齐全且页尾有证据在哪"
        else
            bad "说明书「$_sec」缺正文或缺「证据在哪」"
        fi
    done
    if line_has "$BOOK" 'Task-as-Room'; then
        ok "定位页点明 Task-as-Room（一张卡 = 一个频道 = 一条证据链）"
    else
        bad "定位页缺 Task-as-Room 定位"
    fi
else
    bad "说明书缺失，无法校验三节"
fi

head1 "C. 分镜时间码核算（总时长 ≤ 180s）"
if [ -f "$STORY" ]; then
    TOTAL=0
    NSHOT=0
    BADTC=0
    while IFS= read -r _line || [ -n "${_line:-}" ]; do
        case $_line in
            '| 0'*)
                _row=${_line#| }
                _tc=${_row%% *}
                case $_tc in
                    *-*)
                        _a=${_tc%%-*}
                        _b=${_tc#*-}
                        case $_a in *:*) ;; *) BADTC=$((BADTC + 1)); continue ;; esac
                        case $_b in *:*) ;; *) BADTC=$((BADTC + 1)); continue ;; esac
                        tc_to_sec "$_a"; _s=$TC_SEC
                        tc_to_sec "$_b"; _e=$TC_SEC
                        _d=$((_e - _s))
                        if [ "$_d" -gt 0 ]; then
                            TOTAL=$((TOTAL + _d))
                            NSHOT=$((NSHOT + 1))
                        else
                            BADTC=$((BADTC + 1))
                        fi
                        ;;
                    *) BADTC=$((BADTC + 1)) ;;
                esac
                ;;
        esac
    done < "$STORY"
    if [ "$BADTC" -eq 0 ]; then
        ok "所有时间码格式合法且正序"
    else
        bad "有 $BADTC 个时间码格式错误或倒序"
    fi
    if [ "$NSHOT" -ge 5 ]; then
        ok "分镜共 $NSHOT 镜（≥5）"
    else
        bad "分镜只有 $NSHOT 镜（<5，不足以支撑 3 分钟）"
    fi
    if [ "$TOTAL" -gt 0 ] && [ "$TOTAL" -le 180 ]; then
        ok "分镜总时长 ${TOTAL}s ≤ 180s"
    else
        bad "分镜总时长 ${TOTAL}s 不在 (0,180] 区间"
    fi
    if line_has "$STORY" '兜底'; then
        ok "含网络断了的兜底方案"
    else
        bad "缺失败的兜底方案"
    fi
else
    bad "分镜缺失，无法核算时长"
fi

head1 "D. 截图清单 ≥ 5 条（每条含 URL）"
if [ -f "$SHOTS" ]; then
    NS=0
    NURL=0
    while IFS= read -r _line || [ -n "${_line:-}" ]; do
        case $_line in
            '| S'[0-9]*)
                NS=$((NS + 1))
                case $_line in
                    *http*) NURL=$((NURL + 1)) ;;
                esac
                ;;
        esac
    done < "$SHOTS"
    if [ "$NS" -ge 5 ]; then
        ok "截图条目 $NS 条 ≥ 5"
    else
        bad "截图条目只有 $NS 条（<5）"
    fi
    if [ "$NS" -gt 0 ] && [ "$NURL" -eq "$NS" ]; then
        ok "$NURL 条截图全部标注了来源 URL"
    else
        bad "只有 $NURL/$NS 条截图标注了 URL"
    fi
else
    bad "截图清单缺失"
fi

head1 "汇总"
printf '  节：%s · 通过 %s / 失败 %s\n' "$SECTION" "$PASS" "$FAIL"
if [ "$FAIL" -eq 0 ]; then
    printf '  结论：PASS —— P5 三份材料齐全，时长与条目核算通过\n'
    exit 0
fi
printf '  结论：FAIL —— 见上面的 [FAIL] 行\n'
exit 1
