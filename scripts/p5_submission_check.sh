#!/bin/sh
# P5 提交材料核对
#   --section docs      T-0730：三份材料存在 + 说明书三节（各带"证据在哪"）
#                       + 分镜时长 ≤ 180s + 截图清单 ≥ 5 条
#   --section security  T-0731：对外安全说明 + 开源交付清单 + 仓库脱敏扫描
#   （不带参数 = 两节都跑）
#
# 平台口径（沿用 scripts/p4_docs_check.sh / p4_demo_public_check.sh）：
#   * 文本断言只用 shell 内建（read + case + test + printf），不调用系统 grep/head/awk/sed/wc；
#   * 不用 `!` 取反、不用 `$()` 命令替换；`$((...))` 是算术展开，不是命令替换；
#   * 脱敏扫描用 `git grep`（git 子命令，不是系统 grep），Windows Git Bash / FreeBSD / Linux 都有；
#     它用退出码 1 表示"无命中"，脚本按这个语义处理，不把"没搜到"误判成"命令失败"；
#   * 缺工具/离线不会让产物被误判为坏。
#
# 退出码：0 = 全过；1 = 有断言失败。
#
# 用法：
#   bash scripts/p5_submission_check.sh
#   bash scripts/p5_submission_check.sh --section docs
#   bash scripts/p5_submission_check.sh --section security
#   sh   scripts/p5_submission_check.sh -h

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..
BOOK=$ROOT/docs/作品说明书.md
STORY=$ROOT/docs/录屏分镜.md
SHOTS=$ROOT/docs/截图清单.md
SEC_DOC=$ROOT/docs/安全说明.md
OPEN_DOC=$ROOT/docs/开源交付.md
SECTION=all

for _arg in "$@"; do
    case $_arg in
        --section=docs)     SECTION=docs ;;
        docs)               SECTION=docs ;;
        --section=security) SECTION=security ;;
        security)           SECTION=security ;;
        --section)          : ;;
        -h|--help)
            printf '%s\n' '用法：bash scripts/p5_submission_check.sh [--section docs|security]'
            exit 0 ;;
    esac
done

case $SECTION in
    docs)     RUN_DOCS=1; RUN_SEC=0 ;;
    security) RUN_DOCS=0; RUN_SEC=1 ;;
    *)        RUN_DOCS=1; RUN_SEC=1 ;;
esac

PASS=0
FAIL=0
TMP=${TMPDIR:-/tmp}/p5_submission_check_$$.list

cleanup() { rm -f "$TMP"; }
trap cleanup 0 1 2 15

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

run_docs() {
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
}

# scan_secret <标签> <ERE>：git grep 命中即逐个报 FAIL（只打文件名，不打内容）
scan_secret() {
    _slabel=$1
    _spat=$2
    if git -C "$ROOT" -c core.quotePath=false grep -l -I -E -e "$_spat" > "$TMP" 2>/dev/null; then
        _shit=0
        while IFS= read -r _sf; do
            bad "脱敏扫描命中（$_slabel）：$_sf"
            _shit=$((_shit + 1))
        done < "$TMP"
        printf '         （命中 %s 个文件；内容不打印，避免二次泄露）\n' "$_shit"
    else
        _src=$?
        case $_src in
            1) ok "脱敏扫描 $_slabel：0 命中" ;;
            *) bad "脱敏扫描无法执行（$_slabel，git grep rc=$_src）" ;;
        esac
    fi
}

run_security() {
head1 "E. 两份对外材料存在"
for _f in "$SEC_DOC" "$OPEN_DOC"; do
    if [ -f "$_f" ]; then
        ok "存在：${_f#$ROOT/}"
    else
        bad "缺文件：${_f#$ROOT/}"
    fi
done

head1 "F. 安全说明：身份 / 授权 / 吊销 / 风险 四节都有实质内容"
if [ -f "$SEC_DOC" ]; then
    if section_has "$SEC_DOC" '身份模型' 'agent'; then
        ok "身份模型节点名了 agent"
    else
        bad "身份模型节缺 agent"
    fi
    if section_has "$SEC_DOC" '身份模型' 'bridge'; then
        ok "身份模型节点名了 bridge"
    else
        bad "身份模型节缺 bridge"
    fi
    if section_has "$SEC_DOC" '授权范围' '发卡'; then
        ok "授权范围节写了发卡"
    else
        bad "授权范围节缺发卡"
    fi
    if section_has "$SEC_DOC" '授权范围' '合入'; then
        ok "授权范围节写了合入"
    else
        bad "授权范围节缺合入"
    fi
    if section_has "$SEC_DOC" '吊销与轮换' '10 分钟'; then
        ok "吊销节给出 10 分钟止血口径"
    else
        bad "吊销节缺 10 分钟止血口径"
    fi
    if section_has "$SEC_DOC" '吊销与轮换' 'remove-member'; then
        ok "吊销节给出可执行命令（remove-member）"
    else
        bad "吊销节只有原则描述，缺可执行命令"
    fi
    if section_has "$SEC_DOC" '已知风险' 'demo'; then
        ok "风险节如实写了 demo 宽松档"
    else
        bad "风险节缺 demo 档现状"
    fi
    if section_has "$SEC_DOC" '已知风险' '匿名'; then
        ok "风险节如实写了匿名可读"
    else
        bad "风险节缺匿名可读"
    fi
    if section_has "$SEC_DOC" '没做什么' '未'; then
        ok "有「没做什么」未做项清单"
    else
        bad "缺「没做什么」未做项清单"
    fi
else
    bad "安全说明缺失，无法校验四节"
fi

head1 "G. 开源交付：仓库 / 许可 / 依赖 / 镜像锁定 四项齐全"
if [ -f "$OPEN_DOC" ]; then
    if section_has "$OPEN_DOC" '仓库地址' 'origin'; then
        ok "仓库节点名了 origin"
    else
        bad "仓库节缺 origin"
    fi
    # 判据：仓库节必须对每个远端给出「已配置/未配置」的明确状态，
    # 且不得把私有/落后远端写成「公开可用」。只查「有没有写状态」，
    # 不假定某一个远端一定未配置（三远端实际都已配置，写成「未配置」才是错的）。
    if section_has "$OPEN_DOC" '仓库地址' '未配置' \
       || section_has "$OPEN_DOC" '仓库地址' '已配置'; then
        ok "仓库节逐项标注了远端状态（已配置 / 未配置）"
    else
        bad "仓库节缺远端状态说明（应有「已配置」或「未配置」）"
    fi
    # 判据：每个远端必须标明「公开 / 私有」可访问性，不能只写地址。
    # 不假定一定私有（2026-12-09 起 GitHub 已转 public），只查有没有写清状态。
    if section_has "$OPEN_DOC" '仓库地址' '私有' \
       || section_has "$OPEN_DOC" '仓库地址' '公开'; then
        ok "仓库节标明了远端可访问性（公开 / 私有）"
    else
        bad "仓库节未标明远端是否公开可访问"
    fi
    if section_has "$OPEN_DOC" '许可' 'LICENSE'; then
        ok "许可节说明了 LICENSE 现状"
    else
        bad "许可节缺 LICENSE 现状"
    fi
    if section_has "$OPEN_DOC" '直接依赖' 'websockets'; then
        ok "依赖节列了 websockets"
    else
        bad "依赖节缺 websockets"
    fi
    if section_has "$OPEN_DOC" '镜像来源与版本锁定' 'ghcr.nju.edu.cn/block/buzz:0.3.0'; then
        ok "镜像节锁定了 buzz 0.3.0 镜像"
    else
        bad "镜像节缺 ghcr.nju.edu.cn/block/buzz:0.3.0"
    fi
    if section_has "$OPEN_DOC" '镜像来源与版本锁定' '86511a9'; then
        ok "镜像节记录了上游 commit 86511a9"
    else
        bad "镜像节缺上游 commit 86511a9"
    fi
else
    bad "开源交付清单缺失，无法校验四项"
fi

head1 "H. 仓库脱敏扫描（被跟踪文件，0 命中才 PASS）"
if git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    _n=0
    if git -C "$ROOT" ls-files > "$TMP" 2>/dev/null; then
        while IFS= read -r _sf; do _n=$((_n + 1)); done < "$TMP"
        ok "扫描范围：$_n 个被跟踪文件（不进 .git / 不扫未跟踪文件 / -I 跳过二进制）"
    else
        bad "git ls-files 失败，无法统计扫描范围"
    fi

    # 1) Nostr 私钥（nsec 前缀 + 长 bech32）
    scan_secret 'Nostr 私钥' 'nsec1[0-9a-z]{20,}'

    # 2) PEM 私钥头
    scan_secret 'PEM 私钥' '-----BEGIN [A-Z ]*PRIVATE KEY-----'

    # 3) 常见平台 token 前缀
    scan_secret '平台 token' 'ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{20,}|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,}'

    # 4) 赋值型明文密钥（键名大写；值 ≥17 位且含小写，排除 CHANGE_ME_* / $变量 占位）
    scan_secret '明文 token（大写键名）' '(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY)[[:space:]]*[=:][[:space:]]*[A-Za-z0-9+/_-]{6,}[a-z][A-Za-z0-9+/_-]{10,}'

    # 5) 赋值型明文密钥（小写键名，配置/脚本常见）
    scan_secret '明文 token（小写键名）' '(token|secret|password|passwd|api_key|private_key)[[:space:]]*[=:][[:space:]]*[A-Za-z0-9+/_-]{6,}[a-z][A-Za-z0-9+/_-]{10,}'

    # 6) 被跟踪的密钥文件名（.example 模板放行）
    _kf=0
    if git -C "$ROOT" ls-files > "$TMP" 2>/dev/null; then
        while IFS= read -r _sf; do
            case $_sf in
                *.example) : ;;
                *.key|*.pem|*.p12|*.pfx|*.jks|*.keystore|*id_rsa*|.env|*/.env)
                    bad "疑似密钥文件被跟踪：$_sf"
                    _kf=$((_kf + 1))
                    ;;
            esac
        done < "$TMP"
    fi
    if [ "$_kf" -eq 0 ]; then
        ok "没有被跟踪的密钥文件（*.key / *.pem / .env 等）"
    fi
else
    bad "不在 git 仓库内，无法做脱敏扫描：$ROOT"
fi
}

if [ "$RUN_DOCS" -eq 1 ]; then
    run_docs
fi
if [ "$RUN_SEC" -eq 1 ]; then
    run_security
fi

head1 "汇总"
printf '  节：%s · 通过 %s / 失败 %s\n' "$SECTION" "$PASS" "$FAIL"
if [ "$FAIL" -eq 0 ]; then
    case $SECTION in
        security) printf '  结论：PASS —— 对外安全说明与开源交付清单齐全，脱敏扫描 0 命中\n' ;;
        docs)     printf '  结论：PASS —— P5 三份材料齐全，时长与条目核算通过\n' ;;
        *)        printf '  结论：PASS —— 文档节与安全节全部通过\n' ;;
    esac
    exit 0
fi
printf '  结论：FAIL —— 见上面的 [FAIL] 行\n'
exit 1
