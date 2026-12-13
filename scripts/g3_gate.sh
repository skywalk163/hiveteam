#!/usr/bin/env bash
# G3 组门禁薄包装：只找解释器再 exec，判据全在 scripts/g3_gate.py（Windows 无 bash 的教训见 docs/p4-G2门禁.md）
set -eu
here="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$here/scripts/g3_gate.py" "$@"
