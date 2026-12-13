#!/bin/sh
# 发布前负载基线：verify_all --offline 全绿 + 50 SSE 客户端内存峰值。
#   sh scripts/load_baseline.sh [--clients 50] [--seconds 30] [--report /tmp/load.json]
# 退出码：0 = 判据绿或待 2C4G 复跑（pending）；1 = 真 FAIL；2 = 环境问题。
set -u
PYTHON=${PYTHON:-python3}
ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
EXTRA="$*"

echo "== 第一段：verify_all --offline"
sh "$ROOT/scripts/verify_all.sh" --offline || { echo "verify_all --offline 失败，负载基线不跑"; exit 1; }

echo "== 第二段：SSE 负载"
set -- $EXTRA
if [ "$#" -eq 0 ]; then
    set -- --clients 50 --seconds 30
fi
exec "$PYTHON" "$ROOT/scripts/load_baseline.py" "$@"
