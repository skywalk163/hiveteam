#!/usr/bin/env bash
# 薄包装：`bash scripts/join.sh --adapter fake --agent <id> --once` 等价于 python3 cli/join.py 同名参数
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$HERE/cli/join.py" "$@"
