#!/usr/bin/env bash
# T-0906：在宿主上生成 agent 写入口的验签密钥（给 compose secret 用）。
#
# 设计要点：
#   * 文件权限 0600、32 字节随机；已存在就**不覆盖**，只打印指纹（sha256 前 12 位）。
#   * 不把密钥内容打到终端、不写日志：终端截图和 shell history 都是泄漏面。
#   * 生成后要 `docker compose up -d dashboard-api` 才生效（本脚本不重启服务）。
#
# 用法：
#   bash deploy/agent_secret_init.sh                 # 默认 ~/.hive/agent_secret
#   bash deploy/agent_secret_init.sh --path /path    # 指定位置
#   bash deploy/agent_secret_init.sh --print-path    # 只打印将使用的路径
set -euo pipefail

PATH_FILE="${HIVE_AGENT_SECRET_FILE:-$HOME/.hive/agent_secret}"

while [ $# -gt 0 ]; do
  case "$1" in
    --path)       PATH_FILE="$2"; shift 2 ;;
    --print-path) echo "$PATH_FILE"; exit 0 ;;
    -h|--help)    sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

umask 077
mkdir -p "$(dirname "$PATH_FILE")"

if [ -e "$PATH_FILE" ]; then
  if [ ! -r "$PATH_FILE" ]; then
    echo "已存在但读不了（权限？）：$PATH_FILE" >&2
    exit 3
  fi
  fp=$(sha256sum "$PATH_FILE" | cut -c1-12)
  echo "已存在，不覆盖：$PATH_FILE（指纹 $fp）"
  echo "要换密钥：先 sudo rm '$PATH_FILE'，再跑一次本脚本，然后重启 dashboard-api。"
  exit 0
fi

if command -v openssl >/dev/null 2>&1; then
  openssl rand -base64 32 | tr -d '\n' > "$PATH_FILE"
else
  head -c 32 /dev/urandom | base64 | tr -d '\n' > "$PATH_FILE"
fi
chmod 600 "$PATH_FILE"
fp=$(sha256sum "$PATH_FILE" | cut -c1-12)
echo "已生成：$PATH_FILE（权限 600，指纹 $fp）"
echo "下一步：docker compose -f deploy/compose.yml -f deploy/compose.ecs.yml \\"
echo "        -f deploy/compose.tls.yml -f deploy/compose.dashboard.yml up -d dashboard-api"
echo "自检：curl -s -o /dev/null -w '%{http_code}\\n' https://<域名>/api/agent/report -X POST   # 期望 401（有路由、没令牌）"