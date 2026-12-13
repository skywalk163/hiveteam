#!/bin/sh
# Conformance Kit 的薄包装（与 mcp_demo.sh / g1_gate.sh 同双入口做法）。
#   sh scripts/conformance.sh --target mcp
#   sh scripts/conformance.sh --selftest
# 退出码与 Python 入口一致：0 全绿 / 1 有用例失败 / 2 套件自身坏了。
set -u
PYTHON=${PYTHON:-python3}
exec "$PYTHON" scripts/conformance.py "$@"
