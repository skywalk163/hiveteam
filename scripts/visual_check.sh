#!/bin/sh
# T-0810 看板可用性回归入口：起本地静态站 + 跑 Playwright 结构断言与截图。
#
# 原则：
#   * 默认**只比对**基线，绝不静默覆盖；要更新必须显式 --update-baseline；
#   * 没有浏览器/Playwright 时 --selftest 仍可跑：只校验选择器、配置与基线清单；
#   * 像素不做零差异断言（字体渲染必假失败），用结构断言 + 尺寸/体积阈值。
#
# 用法：
#   bash scripts/visual_check.sh                      # 比对基线
#   bash scripts/visual_check.sh --update-baseline    # 重新拍基线（显式）
#   bash scripts/visual_check.sh --selftest           # 无浏览器环境自检
#   bash scripts/visual_check.sh --base http://127.0.0.1:8080   # 用已在跑的服务
#
# 退出码：0 通过；1 断言失败；2 用法/环境；3 缺浏览器（SKIP）

set -u

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON=${PYTHON:-python3}
BASE=""
UPDATE=0
SELFTEST=0

usage() {
    cat <<'USAGE'
用法：bash scripts/visual_check.sh [--update-baseline] [--base <url>] [--selftest]

  --update-baseline  重新生成 tests/visual/baseline/（默认禁止静默覆盖）
  --base <url>       用已在跑的服务，不再自起静态站
  --selftest         无浏览器自检：校验选择器、配置与基线清单
USAGE
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --update-baseline) UPDATE=1; shift ;;
        --base) [ "$#" -ge 2 ] || { printf -- '--base 缺少取值\n' >&2; exit 2; }
                BASE="$2"; shift 2 ;;
        --base=*) BASE="${1#*=}"; shift ;;
        --selftest) SELFTEST=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数：%s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

command -v node >/dev/null 2>&1 || { printf '[visual] 需要 node\n' >&2; exit 2; }
[ -f "$ROOT/tests/visual/check_dashboard.mjs" ] || { printf '[visual] 缺 check_dashboard.mjs\n' >&2; exit 2; }

if [ "$SELFTEST" -eq 1 ]; then
    printf '[visual] selftest：只校验选择器与配置（不启浏览器）\n'
    node --check "$ROOT/tests/visual/check_dashboard.mjs" || exit 2
    node "$ROOT/tests/visual/check_dashboard.mjs" --selftest || exit $?
    "$PYTHON" -m pytest -q "$ROOT/tests/test_visual_contract.py" || exit $?
    printf '[visual] selftest OK\n'
    exit 0
fi

# Playwright 位置：repo 自带 > 环境变量 > /tmp/pw 临时安装
PW_MODULE=${PLAYWRIGHT_MODULE:-}
if [ -z "$PW_MODULE" ] && [ -d "$ROOT/node_modules/playwright" ]; then
    PW_MODULE="$ROOT/node_modules/playwright"
fi
if [ -z "$PW_MODULE" ] && [ -d "/tmp/pw/node_modules/playwright" ]; then
    PW_MODULE="/tmp/pw/node_modules/playwright"
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/visual-check.XXXXXX") || exit 2
SRV_PID=""
cleanup() {
    [ -n "$SRV_PID" ] && kill "$SRV_PID" 2>/dev/null
    rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

if [ -z "$BASE" ]; then
    PORT_FILE="$WORK/port"
    # 必须多线程：Chromium 会并发 + keep-alive，单线程 TCPServer 会互相卡死
    "$PYTHON" -c 'import functools, http.server, sys
class Quiet(http.server.SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
handler = functools.partial(Quiet, directory=sys.argv[1])
server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
open(sys.argv[2], "w").write(str(server.server_address[1]))
server.serve_forever()' "$ROOT/web" "$PORT_FILE" &
    SRV_PID=$!
    i=0
    while [ ! -s "$PORT_FILE" ] && [ "$i" -lt 100 ]; do
        sleep 0.1; i=$((i + 1))
    done
    [ -s "$PORT_FILE" ] || { printf '[visual] 静态站没起来\n' >&2; exit 2; }
    BASE="http://127.0.0.1:$(cat "$PORT_FILE")"
    printf '[visual] 静态站：%s（web/）\n' "$BASE"
fi

ARGS="--base $BASE"
[ "$UPDATE" -eq 1 ] && ARGS="$ARGS --update-baseline"
if [ -n "$PW_MODULE" ]; then
    printf '[visual] Playwright：%s\n' "$PW_MODULE"
    PLAYWRIGHT_MODULE="$PW_MODULE" node "$ROOT/tests/visual/check_dashboard.mjs" $ARGS
else
    node "$ROOT/tests/visual/check_dashboard.mjs" $ARGS
fi
RC=$?

case "$RC" in
    0) printf '[visual] 通过\n' ;;
    1) printf '[visual] 有断言失败（见上面的 FAIL 行）\n' ;;
    3) printf '[visual] SKIP：没有可用的 Playwright 浏览器（先 npx playwright install chromium）\n' ;;
    *) printf '[visual] 出错（exit=%s）\n' "$RC" ;;
esac
exit "$RC"