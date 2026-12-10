#!/bin/sh
# M0 前置防护自检（T-0749）——离线、可回滚、不连 relay。
#
# 查三件事：
#   A. 护栏本体与测试在（连接/订阅/单次查询三条上限都有落地代码）；
#   B. deploy 层接线正确（Caddyfile 上游可换、叠加层默认值就是判据值）；
#   C. 目录接口有界（/api/tasks.json 有硬上限，不是「想拉多少拉多少」）。
#
# 平台口径（沿用 scripts/p5_submission_check.sh）：
#   * 文本断言只用 shell 内建（read + case + test + printf），不调用系统 grep/head/awk；
#   * 不用 `!` 取反、不用 `$()` 命令替换；
#   * 需要跑 python 的部分用 --no-tests 可整体跳过，缺 python 也不会把产物误判成坏。
#
# 用法：
#   bash scripts/p5_m0_guard_check.sh              # 结构断言 + 跑护栏单测
#   bash scripts/p5_m0_guard_check.sh --no-tests   # 只做结构断言（无 python 的机器）
#   sh   scripts/p5_m0_guard_check.sh -h
#
# 退出码：0 = 全过；1 = 有断言失败。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..
GUARD=$ROOT/scripts/relay_guard.py
LOADTEST=$ROOT/scripts/p5_loadtest_readonly.py
LIMITS=$ROOT/deploy/compose.limits.yml
LIMIT_DOC=$ROOT/deploy/limits.md
CADDY=$ROOT/deploy/Caddyfile
API=$ROOT/scripts/dashboard_api.py
TESTS=$ROOT/tests/test_relay_guard.py

RUN_TESTS=1
for _arg in "$@"; do
    case $_arg in
        --no-tests) RUN_TESTS=0 ;;
        -h|--help)
            printf '%s\n' '用法：bash scripts/p5_m0_guard_check.sh [--no-tests]'
            exit 0 ;;
    esac
done

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  [PASS] %s\n' "$*"; }
bad() { FAIL=$((FAIL + 1)); printf '  [FAIL] %s\n' "$*"; }
head1(){ printf '\n== %s ==\n' "$*"; }

# line_has <file> <literal> → 0 = 文件里出现过这串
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

# --------------------------------------------------------------------------
head1 "A. 护栏本体（连接 / 订阅 / 单次查询三条上限）"
for _f in "$GUARD" "$LOADTEST" "$TESTS"; do
    if [ -f "$_f" ]; then
        ok "存在：${_f#$ROOT/}"
    else
        bad "缺文件：${_f#$ROOT/}"
    fi
done

if [ -f "$GUARD" ]; then
    for _cap in GUARD_MAX_CONNS GUARD_MAX_SUBS GUARD_MAX_EVENTS GUARD_ENABLED; do
        if line_has "$GUARD" "$_cap"; then
            ok "relay_guard 认 $_cap（可配、可回滚）"
        else
            bad "relay_guard 缺 $_cap"
        fi
    done
    if line_has "$GUARD" '["CLOSED", sub_id'; then
        ok "超限时对客户端回 CLOSED（不是静默丢包）"
    else
        bad "找不到 CLOSED 回执逻辑"
    fi
    if line_has "$GUARD" '["CLOSE", sub_id]'; then
        ok "事件超限时同时对 relay 发 CLOSE（真正停发）"
    else
        bad "找不到对 relay 的 CLOSE"
    fi
fi

if [ -f "$LOADTEST" ]; then
    for _mk in '--conns' 'mem_peak_mib' 'http_5xx' 'recovered'; do
        if line_has "$LOADTEST" "$_mk"; then
            ok "压测脚本含 $_mk（连接数/内存峰值/5xx/恢复）"
        else
            bad "压测脚本缺 $_mk"
        fi
    done
fi

# --------------------------------------------------------------------------
head1 "B. deploy 接线（可换上游 + 一条命令回滚）"
if [ -f "$CADDY" ]; then
    if line_has "$CADDY" 'reverse_proxy {$RELAY_UPSTREAM:relay:3000}'; then
        ok 'Caddyfile 上游可换且默认仍是 relay:3000'
    else
        bad 'Caddyfile 没把上游做成 {$RELAY_UPSTREAM:relay:3000}'
    fi
else
    bad "缺 deploy/Caddyfile"
fi

if [ -f "$LIMITS" ]; then
    if line_has "$LIMITS" 'relay-guard:3100'; then
        ok "叠加层把 caddy 上游接到 relay-guard:3100"
    else
        bad "叠加层没接线 relay-guard:3100"
    fi
    if line_has "$LIMITS" 'GUARD_MAX_CONNS: ${GUARD_MAX_CONNS:-200}'; then
        ok "连接上限默认 200（= 本卡压测目标）"
    else
        bad "连接上限默认值不是 200"
    fi
    if line_has "$LIMITS" 'GUARD_MAX_EVENTS: ${GUARD_MAX_EVENTS:-500}'; then
        ok "单次查询事件上限默认 500"
    else
        bad "单次查询事件上限默认值不对"
    fi
    if line_has "$LIMITS" 'mem_limit: 128m'; then
        ok "护栏自身有内存天花板（不成为新单点）"
    else
        bad "护栏自身没设 mem_limit"
    fi
else
    bad "缺 deploy/compose.limits.yml"
fi

if [ -f "$LIMIT_DOC" ]; then
    if line_has "$LIMIT_DOC" 'docker compose -f deploy/compose.yml -f deploy/compose.tls.yml up -d'; then
        ok "limits.md 写了回滚命令（不带叠加层即回现状）"
    else
        bad "limits.md 缺回滚命令"
    fi
    if line_has "$LIMIT_DOC" 'per-key'; then
        ok "limits.md 明说 per-key 限流未覆盖（不装懂）"
    else
        bad "limits.md 没写未覆盖项"
    fi
else
    bad "缺 deploy/limits.md"
fi

# --------------------------------------------------------------------------
head1 "C. 公开目录有界（/api/tasks.json）"
if [ -f "$API" ]; then
    if line_has "$API" '/api/tasks.json'; then
        ok "dashboard_api 暴露 /api/tasks.json"
    else
        bad "dashboard_api 没有 /api/tasks.json 路由"
    fi
    if line_has "$API" 'HARD_MAX_TASKS = 200'; then
        ok "目录硬上限 200 条（?limit 拉不穿）"
    else
        bad "目录没有 200 条硬上限"
    fi
    if line_has "$API" 'limit_clamped'; then
        ok "超上限时回 limit_clamped，调用方知道被夹过"
    else
        bad "没有 limit_clamped 标记"
    fi
else
    bad "缺 scripts/dashboard_api.py"
fi

# --------------------------------------------------------------------------
if [ "$RUN_TESTS" -eq 1 ]; then
    head1 "D. 护栏单测（tests/test_relay_guard.py）"
    # 注意：Windows 上 python3 常是应用商店占位符（能 command -v 到、跑不起来），
    # 所以要**真跑一次** -c 才认，不能只看 command -v。
    PY=""
    for _cand in python3 python; do
        if command -v "$_cand" >/dev/null 2>&1; then
            if "$_cand" -c 'import sys' >/dev/null 2>&1; then
                PY=$_cand
                break
            fi
        fi
    done
    if [ -n "$PY" ]; then
        if ( cd "$ROOT" && "$PY" -m pytest tests/test_relay_guard.py -q ) >/dev/null 2>&1; then
            ok "护栏单测全过（连接 503 / limit 夹紧 / 订阅 CLOSED / 事件截断 / 关闸透传）"
        else
            bad "护栏单测失败：在仓库根跑 python -m pytest tests/test_relay_guard.py -q 看详情"
        fi
    else
        printf '  [SKIP] 没找到 python，跳过单测（结构断言仍然有效）\n'
    fi
else
    printf '\n（--no-tests：跳过单测）\n'
fi

head1 "汇总"
printf '  通过 %s / 失败 %s\n' "$PASS" "$FAIL"
if [ "$FAIL" -eq 0 ]; then
    printf '  结论：PASS —— 三条只读上限有落地代码、deploy 可换上游且一条命令回滚、目录有界\n'
    exit 0
fi
printf '  结论：FAIL —— 见上面的 [FAIL] 行\n'
exit 1
