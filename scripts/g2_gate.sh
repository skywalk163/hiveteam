#!/bin/sh
# G2 门禁的 bash 入口（T-0823）。判据只有一份：scripts/g2_gate.py。
#
# 这里**不重写任何判据**：只负责找到 python3、把参数原样转过去、把退出码原样带回来。
# 理由：同一套判据抄两遍，迟早两遍不一样；而 Windows 上没有 bash，python 入口必须能独立跑。
# 两个入口的差别只该是「谁来启动解释器」，不该是「谁说了算」。
#
# 用法与 python 入口完全一致：
#   bash scripts/g2_gate.sh
#   bash scripts/g2_gate.sh --only 1,4
#   bash scripts/g2_gate.sh --selftest
#   bash scripts/g2_gate.sh --mutate loose_kind
#
# 环境变量：PYTHON（默认 python3）、G2_GATE_ROOT（覆盖仓根）。
# 退出码：0 全 PASS；1 有 FAIL；2 有 SKIP（INCOMPLETE，不是绿）；127 找不到 python3。

set -u

SELF_DIR=$(cd -- "$(dirname -- "$0")" && pwd)
PYTHON=${PYTHON:-python3}

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    printf '%s\n' "找不到 ${PYTHON}：这个入口只负责找解释器，判据在 scripts/g2_gate.py" >&2
    printf '%s\n' "装 python3 或设 PYTHON=/path/to/python3 后重试；没有 bash 的机器直接用 python 入口。" >&2
    exit 127
fi

exec "$PYTHON" "$SELF_DIR/g2_gate.py" "$@"
