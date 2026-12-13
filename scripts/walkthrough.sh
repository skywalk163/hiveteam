#!/bin/sh
# 代理走查（T-0814 §6.9 协议）：5 场景 × 3 视口 × 4 步 + 硬断言 + 4 个可读性代理指标。
#
# 状态口径：
#   * 退出 0 = machine-pass（全部断言绿）；
#   * 退出 1 = fail（有断言红，看输出里第一个 FAIL）；
#   * 退出 3 = SKIP（缺 node / 缺 playwright / 页面还是首访改造前的版本）—— SKIP 不是绿。
#
# 用法：
#   bash scripts/walkthrough.sh --against-dashboard                  # 自起静态站跑
#   bash scripts/walkthrough.sh --against-dashboard http://host:port/dashboard.html
#   bash scripts/walkthrough.sh --selftest                           # 不碰浏览器，自检声明与硬断言
#
# 环境变量：PYTHON、PW_MODULE（playwright 的 index.mjs 路径）、WT_JSON（结果落盘路径）。

set -u

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON=${PYTHON:-python3}
DRIVER="$ROOT/tests/gate/walkthrough.mjs"
MODE=""
TARGET=""
SELFTEST=0

usage() {
    cat <<'USAGE'
用法：bash scripts/walkthrough.sh [--against-dashboard [url]] [--selftest]

  --against-dashboard [url]  跑 5 场景 × 3 视口 × 4 步；不给 url 就自起本地静态站
  --selftest                 自检：驱动存在、5/3/4 声明正确、硬断言齐全（不需要浏览器）

退出码：0 machine-pass；1 fail；3 SKIP（缺浏览器/缺能力，不计 PASS）。
USAGE
}

while [ "$#" -gt 0 ]; do
    case $1 in
        --against-dashboard) MODE=run; shift ;;
        --selftest) SELFTEST=1; shift ;;
        http://*|https://*) TARGET=$1; MODE=run; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数：%s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

selftest() {
    _bad=0
    ok() { printf 'PASS %s\n' "$1"; }
    no() { printf 'FAIL %s\n' "$1"; _bad=$((_bad + 1)); }

    [ -f "$DRIVER" ] && ok "驱动在：tests/gate/walkthrough.mjs" || no "缺 tests/gate/walkthrough.mjs"

    if command -v node >/dev/null 2>&1; then
        _plan=$(node "$DRIVER" --plan 2>/dev/null)
        case $_plan in
            "SCENARIOS=5 VIEWPORTS=3 STEPS=4") ok "声明：$_plan" ;;
            *) no "声明不对：${_plan:-（空）}" ;;
        esac
    else
        # 没 node 也能自检：退回读取常量
        if grep -q "SCENARIO_COUNT = 5" "$DRIVER" && grep -q "VIEWPORT_COUNT = 3" "$DRIVER" \
            && grep -q "STEPS_PER_SCENARIO = 4" "$DRIVER"; then
            ok "声明（读源码）：5 场景 / 3 视口 / 4 步"
        else
            no "源码里的 5/3/4 声明不齐"
        fi
    fi

    # 七条硬断言必须在场，缺一条就是协议缩水
    for k in "0 console error" "无横向溢出" "3000ms" "证据位置" "负责人" "Enter" "无调试命令"; do
        if grep -q -- "$k" "$DRIVER"; then
            ok "硬断言在场：$k"
        else
            no "硬断言缺失：$k"
        fi
    done

    # 4 个可读性代理指标
    for k in "firstInteractiveMs" "visibleChips" "minTap" "minFont"; do
        grep -q -- "$k" "$DRIVER" && ok "代理指标在场：$k" || no "代理指标缺失：$k"
    done

    if [ "$_bad" -gt 0 ]; then
        printf '\n走查自检失败 %d 处\n' "$_bad"
        return 1
    fi
    printf '\n走查自检通过：5 场景 × 3 视口 × 4 步、七条硬断言、四个代理指标\n'
    return 0
}

[ "$SELFTEST" = 1 ] && { selftest; exit $?; }

[ "$MODE" = run ] || { usage >&2; exit 2; }

command -v node >/dev/null 2>&1 || {
    printf 'SKIP：没有 node（走查需要 node + playwright）\n'
    exit 3
}

PW="${PW_MODULE:-}"
if [ -z "$PW" ]; then
    for c in /tmp/pw/node_modules/playwright/index.mjs \
             "$HOME/.npm-global/lib/node_modules/playwright/index.mjs" \
             "$ROOT/node_modules/playwright/index.mjs"; do
        [ -f "$c" ] && { PW=$c; break; }
    done
fi
if [ -z "$PW" ]; then
    PW=$(node -e 'console.log(require.resolve("playwright"))' 2>/dev/null || true)
fi
[ -n "$PW" ] || {
    printf 'SKIP：没有 playwright（设 PW_MODULE 指向 index.mjs）\n'
    exit 3
}

STARTED_SERVER=0
if [ -z "$TARGET" ]; then
    # 默认起「静态站 + 只读 /api/* 夹具」：让详情走真取数，而不是缓存兜底
    FIXTURE="$ROOT/tests/gate/fixture_api.py"
    PORT=$("$PYTHON" - <<'PYEOF'
import socket
s = socket.socket()
s.bind(("127.0.0.1", 0))
print(s.getsockname()[1])
s.close()
PYEOF
)
    if [ -f "$FIXTURE" ]; then
        "$PYTHON" "$FIXTURE" "$PORT" >/dev/null 2>&1 &
        SRV=$!
        NOTE="夹具 API（只读，数据来自 web/sample-summary.json）"
    else
        "$PYTHON" -m http.server "$PORT" --directory "$ROOT/web" >/dev/null 2>&1 &
        SRV=$!
        NOTE="纯静态站（无 /api/*，详情走缓存兜底）"
    fi
    STARTED_SERVER=1
    TARGET="http://127.0.0.1:$PORT/dashboard.html"
    trap 'kill $SRV 2>/dev/null' EXIT
    sleep 1
    printf '服务：%s\n' "$NOTE"
fi

printf '走查目标：%s\n' "$TARGET"

# 能力探测：页面若还是首访改造前的版本，走查必然全红——这是「没合入」，记 SKIP
"$PYTHON" - "$TARGET" <<'PYEOF'
import sys, urllib.request
url = sys.argv[1]
try:
    html = urllib.request.urlopen(url, timeout=10).read().decode("utf-8", "replace")
except Exception as exc:
    print("读不到页面：%s" % exc)
    sys.exit(2)
need = ['id="searchInput"', 'data-filter="done"', 'id="guideOpen"', 'id="sandboxRun"']
missing = [n for n in need if n not in html]
if missing:
    print("页面缺首访能力：" + ", ".join(missing))
    sys.exit(3)
PYEOF
PROBE=$?
case $PROBE in
    0) : ;;
    3) printf 'SKIP：页面未含首访能力（T-0813 未合入本树），走查不冒充通过\n'; exit 3 ;;
    *) printf 'FAIL：页面读不到（%s），先确认服务在跑\n' "$TARGET"; exit 1 ;;
esac

JSON_OUT=${WT_JSON:-}
[ -n "$JSON_OUT" ] || JSON_OUT=$(mktemp 2>/dev/null || echo "/tmp/walkthrough-$$.json")

PW_MODULE="$PW" node "$DRIVER" "$TARGET" --json "$JSON_OUT"
CODE=$?

if [ -f "$JSON_OUT" ]; then
    printf '结果落盘：%s\n' "$JSON_OUT"
fi
if [ "$CODE" = 0 ]; then
    printf '结论：machine-pass（断言全绿；真人项不由此脚本关闭）\n'
elif [ "$CODE" = 3 ]; then
    printf '结论：SKIP（环境缺失，不计 PASS）\n'
else
    printf '结论：fail（先看上面第一个 FAIL）\n'
fi

exit "$CODE"
