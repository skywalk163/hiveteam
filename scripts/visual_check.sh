#!/bin/sh
# T-0819 辩论页视觉/结构基线。
#
# --selftest：不需要浏览器。跑结构与可执行层检查（五状态渲染矩阵、XSS 反例、
#             链接白名单、390 宽不出横向滚动的静态约束）。
# --shots   ：需要浏览器。playwright 或 Edge/Chrome headless 都可；都没有就 SKIP 退 0。
set -eu
cd "$(dirname "$0")/.."

mode="${1:---selftest}"
case "$mode" in
  --selftest)
    exec python3 -m pytest -q tests/test_debate_view.py
    ;;
  --shots)
    exec python3 scripts/debate_view_shots.py
    ;;
  *)
    echo "用法: scripts/visual_check.sh [--selftest|--shots]"
    exit 2
    ;;
esac
