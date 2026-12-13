#!/usr/bin/env bash
# 薄包装：与 `python3 scripts/mcp_demo.py "$@"` 同判据、同退出码（G2 门禁的双入口做法）。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$HERE/mcp_demo.py" "$@"
