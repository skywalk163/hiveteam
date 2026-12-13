#!/bin/sh
# T-0809 开发期令牌领取：把明文写进 600 的本地文件，不经过聊天、不入文档。
#
# 用法：
#   sh scripts/devtoken.sh bootstrap --host mac-01 --agents mac-trae,trae-mac
#   sh scripts/devtoken.sh bootstrap --host mac-01 --from-hive-registry ../hive/agents
#   sh scripts/devtoken.sh list
#   sh scripts/devtoken.sh verify --token "$(cat ~/.hiveteam/devtokens/mac-01.token)" --agent mac-trae --pubkey <hex64>
#   sh scripts/devtoken.sh revoke --token-id <token_id> --agent mac-trae
#
# 落盘位置：$DEVTOKEN_HOME/<host>.token（默认 ~/.hiveteam/devtokens），权限 600。
# 只打印 token_id；明文也不回显到终端历史里。

set -eu

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON=${PYTHON:-python3}
DIR=${DEVTOKEN_HOME:-$HOME/.hiveteam/devtokens}

usage() {
    cat <<'USAGE'
用法：sh scripts/devtoken.sh <命令> [参数]

  bootstrap --host <id> [--agents a,b] [--from-hive-registry <dir>] [--env dev] [--ttl 12h]
      签发并把明文写进 $DEVTOKEN_HOME/<host>.token（600），终端只显示 token_id。
  list | verify | bind | revoke | renew
      原样转给 scripts/devtoken.py，参数见 `python3 scripts/devtoken.py <命令> -h`。

环境变量：DEVTOKEN_HOME（默认 ~/.hiveteam/devtokens）、PYTHON、DEVTOKEN_DIR（注册表目录）
USAGE
}

cmd=${1:-}
[ -n "$cmd" ] || { usage >&2; exit 2; }
shift || true

case "$cmd" in
    -h|--help|help) usage; exit 0 ;;
esac

if [ "$cmd" != "bootstrap" ]; then
    exec "$PYTHON" "$ROOT/scripts/devtoken.py" "$cmd" "$@"
fi

HOST=""
AGENTS=""
ENV_NAME="dev"
TTL="12h"
REGISTRY=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --host) [ "$#" -ge 2 ] || { printf -- '--host 缺少取值\n' >&2; exit 2; }
                HOST="$2"; shift 2 ;;
        --agents) [ "$#" -ge 2 ] || { printf -- '--agents 缺少取值\n' >&2; exit 2; }
                AGENTS="$2"; shift 2 ;;
        --from-hive-registry) [ "$#" -ge 2 ] || { printf -- '--from-hive-registry 缺少取值\n' >&2; exit 2; }
                REGISTRY="$2"; shift 2 ;;
        --env) [ "$#" -ge 2 ] || { printf -- '--env 缺少取值\n' >&2; exit 2; }
                ENV_NAME="$2"; shift 2 ;;
        --ttl) [ "$#" -ge 2 ] || { printf -- '--ttl 缺少取值\n' >&2; exit 2; }
                TTL="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数：%s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

[ -n "$HOST" ] || { printf 'bootstrap 需要 --host <id>\n' >&2; exit 2; }
[ -n "$AGENTS" ] || [ -n "$REGISTRY" ] || {
    printf 'bootstrap 需要 --agents a,b 或 --from-hive-registry <dir>\n' >&2; exit 2; }

mkdir -p "$DIR"
chmod 700 "$DIR" 2>/dev/null || true
OUT="$DIR/$HOST.token"

set -- issue --host "$HOST" --env "$ENV_NAME" --ttl "$TTL" --token-out "$OUT"
if [ -n "$AGENTS" ]; then
    set -- "$@" --agents "$AGENTS"
fi
if [ -n "$REGISTRY" ]; then
    set -- "$@" --from-hive-registry "$REGISTRY"
fi

"$PYTHON" "$ROOT/scripts/devtoken.py" "$@"
chmod 600 "$OUT"
printf '\n已领取：%s（600，明文不打印）\n' "$OUT"