#!/bin/sh
# 全链路统一验证入口：一条离线命令跑完「契约 → bridge 投影 → 看板 API → HTML → 看板可用性自检」。
#
# 设计口径：
#   * POSIX sh，不依赖 bash；只用仓里已有的 python3 与标准库；
#   * 顺序固定，任一段失败立刻退出，并打印「第几段、哪条命令、怎么复现」；
#   * SKIP 与 PASS 分开计数：没有 buzz 二进制时的 live smoke 只能算 SKIP；
#   * 全程不访问公网、不用生产密钥；端口由测试自己绑 0。
#
# 用法：
#   sh scripts/verify_all.sh                 # 默认 --offline
#   sh scripts/verify_all.sh --offline --report /tmp/verify.json
#   sh scripts/verify_all.sh --live          # 额外跑 d14_e2e.sh（缺 buzz 则 SKIP）
#
# 退出码：0 = 没有 FAIL；1 = 有 FAIL；2 = 用法错误。

set -u

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
MODE=offline
REPORT=""
PYTHON=${PYTHON:-python3}

usage() {
    cat <<'USAGE'
用法：sh scripts/verify_all.sh [--offline|--live] [--report <path>]

  --offline   默认。契约 / bridge 投影 / 看板 API / HTML / 看板可用性自检 五段，全离线。
  --live      在离线五段之后追加 scripts/d14_e2e.sh（真 relay + buzz 签名）；
              找不到 buzz 二进制时记 SKIP，不算 PASS。
  --report    把逐段结果写成 JSON（没有这个参数就只打印到终端）。

环境变量：PYTHON（默认 python3）
USAGE
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --offline) MODE=offline; shift ;;
        --live)    MODE=live; shift ;;
        --report)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { printf '--report 缺少路径\n' >&2; exit 2; }
            REPORT="$2"; shift 2 ;;
        --report=*) REPORT="${1#*=}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数：%s\n\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

command -v "$PYTHON" >/dev/null 2>&1 || {
    printf '[verify_all] 找不到 python：%s（用 PYTHON=... 指定）\n' "$PYTHON" >&2
    exit 2
}

WORK=$(mktemp -d "${TMPDIR:-/tmp}/verify-all.XXXXXX") || exit 2
RESULTS="$WORK/results.tsv"
: > "$RESULTS"
START_TS=$(date +%s)
FAILED=0
PASSED=0
SKIPPED=0

cleanup() { rm -rf "$WORK"; }
trap cleanup EXIT INT TERM

# record <stage> <name> <status> <code> <seconds>
record() {
    printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "$5" >> "$RESULTS"
}

# run_stage <序号> <名称> <命令...>
run_stage() {
    num="$1"; name="$2"; shift 2
    printf '\n[verify_all] === 第 %s 段：%s ===\n' "$num" "$name"
    printf '[verify_all] $ %s\n' "$*"
    t0=$(date +%s)
    "$@"
    code=$?
    t1=$(date +%s)
    secs=$((t1 - t0))
    if [ "$code" -eq 0 ]; then
        printf '[verify_all] PASS  第 %s 段 %s（%ss）\n' "$num" "$name" "$secs"
        PASSED=$((PASSED + 1))
        record "$num" "$name" pass "$code" "$secs"
        return 0
    fi
    printf '\n[verify_all] FAIL 第 %s 段：%s（exit=%s）\n' "$num" "$name" "$code" >&2
    printf '[verify_all] 复现：cd %s && %s\n' "$ROOT" "$*" >&2
    printf '[verify_all] 这一段之前的断言都已通过；从这里往下没有再跑。\n' >&2
    record "$num" "$name" fail "$code" "$secs"
    FAILED=$((FAILED + 1))
    finish
    exit 1
}

skip_stage() {
    num="$1"; name="$2"; why="$3"
    printf '\n[verify_all] === 第 %s 段：%s ===\n' "$num" "$name"
    printf '[verify_all] SKIP 第 %s 段：%s（%s）——SKIP 不计入 PASS\n' "$num" "$name" "$why"
    SKIPPED=$((SKIPPED + 1))
    record "$num" "$name" skip 0 0
}

finish() {
    TOTAL=$((PASSED + FAILED + SKIPPED))
    t1=$(date +%s)
    printf '\n[verify_all] ---- 汇总（mode=%s）----\n' "$MODE"
    printf '[verify_all] PASS=%s  SKIP=%s  FAIL=%s  （总 %s 段，%ss）\n' \
        "$PASSED" "$SKIPPED" "$FAILED" "$TOTAL" "$((t1 - START_TS))"
    if [ -n "$REPORT" ]; then
        mkdir -p "$(dirname -- "$REPORT")" 2>/dev/null || true
        "$PYTHON" - "$RESULTS" "$REPORT" "$MODE" "$((t1 - START_TS))" <<'PY'
import json, sys, time
src, dst, mode, elapsed = sys.argv[1:5]
stages = []
with open(src, encoding="utf-8") as fh:
    for line in fh:
        parts = line.rstrip("\n").split("\t")
        if len(parts) != 5:
            continue
        num, name, status, code, secs = parts
        stages.append({"stage": int(num), "name": name, "status": status,
                       "exit_code": int(code), "seconds": int(secs)})
summary = {
    "pass": sum(1 for s in stages if s["status"] == "pass"),
    "skip": sum(1 for s in stages if s["status"] == "skip"),
    "fail": sum(1 for s in stages if s["status"] == "fail"),
}
payload = {"tool": "verify_all", "mode": mode, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "elapsed_s": int(elapsed), "summary": summary, "stages": stages,
           "pass_is_not_skip": summary["pass"] == sum(1 for s in stages if s["status"] == "pass")}
with open(dst, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
PY
        printf '[verify_all] 报告已写入：%s\n' "$REPORT"
    fi
}

cd "$ROOT" || exit 2
printf '[verify_all] 仓库：%s\n[verify_all] 模式：%s\n[verify_all] Python：%s\n' \
    "$ROOT" "$MODE" "$PYTHON"

# 1 契约：schema / fixture / 签名 / 幂等 / 文档
run_stage 1 "契约校验（schema + fixture + 签名）" \
    "$PYTHON" scripts/validate_contract.py

# 2 bridge 投影：真 relay（假）+ 真 run_cycle + 假 relay 的 GET /events
run_stage 2 "bridge 投影（全链路 e2e + bridge 单测）" \
    "$PYTHON" -m pytest -q tests/test_pipeline_e2e.py bridge/tests

# 3 看板 API：聚合口径 + 缓存 + HTTP 契约 + 只读铁律
run_stage 3 "看板 API（聚合 / 缓存 / HTTP / 版本戳 / 运维指标）" \
    "$PYTHON" -m pytest -q tests/test_dashboard_api.py tests/test_release_verify.py tests/test_dashboard_metrics.py

# 4 HTML：单文件页面结构 / 五列 / KPI / 详情浮层
run_stage 4 "看板 HTML 结构与降级" \
    "$PYTHON" -m pytest -q tests/test_dashboard_html.py

# 5 看板可用性：只跑无浏览器自检（选择器 / 配置 / 基线清单），不依赖 Playwright
# 完整截图回归是 bash scripts/visual_check.sh（本段只跑 --selftest，保证 CI 不加浏览器依赖）
run_stage 5 "看板可用性自检（视觉回归选择器 + 基线清单）" \
    env PYTHON="$PYTHON" bash scripts/visual_check.sh --selftest

# 6（仅 --live）真签名 smoke：缺 buzz 只能 SKIP
if [ "$MODE" = "live" ]; then
    BUZZ_BIN=${BUZZ_BIN:-$(command -v buzz 2>/dev/null || true)}
    if [ -z "${BUZZ_BIN:-}" ] || [ ! -x "${BUZZ_BIN:-/nonexistent}" ]; then
        skip_stage 6 "live smoke（d14_e2e.sh）" "找不到 buzz 二进制（BUZZ_BIN 未设置或不可执行）"
    else
        BUZZ_BIN="$BUZZ_BIN" run_stage 6 "live smoke（d14_e2e.sh，真签名）" \
            env BUZZ_BIN="$BUZZ_BIN" sh scripts/d14_e2e.sh
    fi
fi

finish
if [ "$FAILED" -gt 0 ]; then
    exit 1
fi
exit 0