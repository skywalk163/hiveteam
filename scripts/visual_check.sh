#!/bin/sh
# T-0819 辩论页视觉/结构基线（POSIX 入口；Windows 用 scripts/visual_check.py，判据同一套）。
#
# --selftest：不需要浏览器。结构与可执行层检查（五状态渲染矩阵、XSS 反例、
#             链接白名单、390 宽不出横向滚动的静态约束）。
# --shots   ：需要浏览器。playwright 或 Edge/Chrome headless 都可；都没有就 SKIP 退 0。
set -eu
cd "$(dirname "$0")/.."

exec python3 scripts/visual_check.py "${1:---selftest}"
