#!/usr/bin/env bash
# G3 文档判据薄包装：判据在 scripts/g3_docs_check.py
set -eu
here="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$here/scripts/g3_docs_check.py" "$@"
