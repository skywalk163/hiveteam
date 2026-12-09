#!/bin/sh
# P4/P5 收官核验（T-0732）：一条命令跑完全部提交前判据。
#
# 阻断项（任一失败 → 本脚本退出码 1）：
#   1. scripts/p4_auth_check.sh            认证档位静态一致性
#   2. scripts/p4_routes_check.sh           Caddy 路由三修 + 线上只读探测
#   3. scripts/p4_demo_public_check.sh     演示卡能被公开看板读到（L1/L2/L3）
#   4. scripts/p4_docs_check.sh            README 路径 + 未达成项标注
#   5. scripts/p5_submission_check.sh      P5 材料 + 仓库脱敏扫描
#   6. scripts/p3_accept.sh --offline      P3 产物未被这批改动打坏
#
# 参考项（只读线上探测，失败不改退出码，但会明确计数并写进验收文档）：
#   R1 /dashboard 200；R2 /api/summary 有真实 counts；
#   R3 /api/stream 有 data: 帧；R4 /zh-stack.html 200 或如实记 404。
#
# 平台口径（沿用 p4_docs_check / p4_demo_public_check）：
#   * 本脚本只用 POSIX sh 内建（read + case + test + printf），不调用系统
#     grep / head / awk / sed / wc；不用 `!` 取反、不用 `$()` 命令替换；
#   * 子检查统一用 bash 调（p4_routes_check.sh 自身是 bash），与本机 `bash` 一致；
#   * 缺 curl 时参考项记 SKIP，不把"没工具"误判成"线上坏了"。
#
# 用法：
#   bash scripts/p5_final_check.sh
#   P5_BASE_URL=http://127.0.0.1:8099 bash scripts/p5_final_check.sh
#
# 退出码：0 = 阻断项全过；1 = 有阻断项失败。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..
BASE=${P5_BASE_URL:-https://hiveteam.quye.com}

TMP=${TMPDIR:-/tmp}/p5_final_check_$$.tmp
BODY=${TMPDIR:-/tmp}/p5_final_body_$$.tmp
CODE=${TMPDIR:-/tmp}/p5_final_code_$$.tmp
STARTF=${TMPDIR:-/tmp}/p5_final_start_$$.tmp

cleanup() { rm -f "$TMP" "$BODY" "$CODE" "$STARTF"; }
trap cleanup 0 1 2 15

BLOCK_PASS=0
BLOCK_FAIL=0
REF_PASS=0
REF_FAIL=0
REF_SKIP=0

block_pass() { BLOCK_PASS=$((BLOCK_PASS + 1)); printf '  [BLOCK-PASS] %s\n' "$*"; }
block_fail() { BLOCK_FAIL=$((BLOCK_FAIL + 1)); printf '  [BLOCK-FAIL] %s\n' "$*"; }
ref_pass()   { REF_PASS=$((REF_PASS + 1)); printf '  [REF-PASS] %s\n' "$*"; }
ref_fail()   { REF_FAIL=$((REF_FAIL + 1)); printf '  [REF-FAIL] %s\n' "$*"; }
ref_skip()   { REF_SKIP=$((REF_SKIP + 1)); printf '  [REF-SKIP] %s\n' "$*"; }

# body_has <file> <literal>：纯内建判断文件里有没有这个子串
body_has() {
    if [ -f "$1" ]; then
        _hp=$2
        while IFS= read -r _hl || [ -n "${_hl:-}" ]; do
            case $_hl in
                *"$_hp"*) return 0 ;;
            esac
        done < "$1"
    fi
    return 1
}

# run_block <标签> <脚本相对路径> [参数...]
run_block() {
    _label=$1
    _script=$2
    shift 2
    printf '\n===== [阻断] %s =====\n' "$_label"
    ( cd "$ROOT" && bash "$_script" "$@" )
    _rc=$?
    if [ "$_rc" -eq 0 ]; then
        block_pass "$_label（rc=0）"
    else
        block_fail "$_label（rc=$_rc）"
    fi
}

# http_code <url>：响应码写全局 HTTP_CODE，正文落 $BODY（不用 $()）
http_code() {
    HTTP_CODE=000
    curl -sS -o "$BODY" -w '%{http_code}' --max-time 10 "$1" > "$CODE" 2>/dev/null
    if [ -s "$CODE" ]; then
        read -r HTTP_CODE < "$CODE" 2>/dev/null || :
    fi
    if [ -z "$HTTP_CODE" ]; then HTTP_CODE=000; fi
}

printf '== P4/P5 收官核验 ==\n'
printf '  仓库：%s\n' "$ROOT"
printf '  站点：%s\n' "$BASE"
date +%s > "$STARTF" 2>/dev/null || printf '0\n' > "$STARTF"
read -r T_START < "$STARTF" 2>/dev/null || T_START=0
if [ -z "$T_START" ]; then T_START=0; fi
if git -C "$ROOT" rev-parse --short HEAD > "$TMP" 2>/dev/null; then
    read -r GIT_HEAD < "$TMP" 2>/dev/null || GIT_HEAD=unknown
    printf '  提交：%s\n' "$GIT_HEAD"
fi

# ---------- 阻断项：依次跑，失败不中断，最后统一判 ----------
run_block 'P4 认证档位静态检查' 'scripts/p4_auth_check.sh'
run_block 'P4 路由三修与线上只读探测' 'scripts/p4_routes_check.sh'
run_block 'P4 演示卡公开可见（L1/L2/L3）' 'scripts/p4_demo_public_check.sh'
run_block 'P4 文档与未达成项标注' 'scripts/p4_docs_check.sh'
run_block 'P5 提交材料与脱敏扫描' 'scripts/p5_submission_check.sh'
run_block 'P3 产物离线回归' 'scripts/p3_accept.sh' --offline

# ---------- 参考项：线上只读探测 ----------
printf '\n===== [参考] 线上只读探测：%s =====\n' "$BASE"
if command -v curl >/dev/null 2>&1; then
    # R1 看板
    http_code "$BASE/dashboard"
    case $HTTP_CODE in
        200) ref_pass "/dashboard → 200" ;;
        *)   ref_fail "/dashboard → $HTTP_CODE（期望 200）" ;;
    esac

    # R2 汇总 API：200 且带真实 counts（total/agents 字段在）
    http_code "$BASE/api/summary"
    case $HTTP_CODE in
        200)
            if body_has "$BODY" '"counts"'; then
                if body_has "$BODY" '"total"'; then
                    if body_has "$BODY" '"agents"'; then
                        ref_pass "/api/summary → 200，含 counts/total/agents"
                    else
                        ref_fail "/api/summary 缺 agents 字段"
                    fi
                else
                    ref_fail "/api/summary 缺 total 字段"
                fi
            else
                ref_fail "/api/summary 200 但正文不是 summary JSON"
            fi
            ;;
        *) ref_fail "/api/summary → $HTTP_CODE（期望 200）" ;;
    esac

    # R3 SSE 首帧：-m 8 必然超时（rc=28），只要有 data: 就算有帧
    curl -sN -m 8 "$BASE/api/stream" > "$BODY" 2>/dev/null
    if body_has "$BODY" 'data:'; then
        ref_pass "/api/stream 8s 内有 data: 帧"
    else
        ref_fail "/api/stream 8s 内没有 data: 帧"
    fi

    # R4 中文栈页：按 T-0726，200 或 404 都如实记录，其它码才算失败
    http_code "$BASE/zh-stack.html"
    case $HTTP_CODE in
        200) ref_pass "/zh-stack.html → 200（T-0726 路由生效）" ;;
        404) ref_pass "/zh-stack.html → 404（如实记录：公开路由未生效）" ;;
        *)   ref_fail "/zh-stack.html → $HTTP_CODE（只接受 200 或 404）" ;;
    esac
else
    ref_skip '本机没有 curl，4 项线上探测全部跳过'
    REF_SKIP=$((REF_SKIP + 3))
fi

# ---------- 汇总 ----------
date +%s > "$STARTF" 2>/dev/null || printf '0\n' > "$STARTF"
read -r T_END < "$STARTF" 2>/dev/null || T_END=0
if [ -z "$T_END" ]; then T_END=0; fi
ELAPSED=$((T_END - T_START))
if [ "$ELAPSED" -lt 0 ]; then ELAPSED=0; fi

printf '\n== 汇总 ==\n'
printf '  阻断项：%s 通过 / %s 失败（共 %s 项）\n' \
    "$BLOCK_PASS" "$BLOCK_FAIL" "$((BLOCK_PASS + BLOCK_FAIL))"
printf '  参考项：%s 通过 / %s 失败 / %s 跳过\n' \
    "$REF_PASS" "$REF_FAIL" "$REF_SKIP"
printf '  总耗时：%s 秒\n' "$ELAPSED"

if [ "$BLOCK_FAIL" -eq 0 ]; then
    if [ "$REF_FAIL" -eq 0 ]; then
        printf '  结论：PASS —— 阻断项全过，线上参考项全过\n'
    else
        printf '  结论：PASS（有参考项失败）—— 阻断项全过，但线上参考项 %s 项失败，见上\n' "$REF_FAIL"
    fi
    exit 0
fi
printf '  结论：FAIL —— 阻断项 %s 项失败，逐条见上面的 [BLOCK-FAIL]\n' "$BLOCK_FAIL"
exit 1
