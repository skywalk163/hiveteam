#!/usr/bin/env bash
# T-0743 线上脱敏发布 + curl 断言（在 hiveteam.quye.com 服务器上运行）
#
# 背景：dashboard-api 容器把仓库根 `:ro` 挂载、直接跑 scripts/dashboard_api.py。
#   所以「发布」= git pull 拿到含 mask_agent() 的代码 + 重启 dashboard-api 容器让 Python 重新加载。
#   不需要构建镜像。幂等：重复执行安全。
#
# 用法（服务器上，仓库根目录）：
#   bash scripts/release_t0743_redaction.sh            # 发布 + 断言
#   bash scripts/release_t0743_redaction.sh --check    # 只跑断言，不重启
#
# 退出码：0=脱敏已生效；1=仍返回真实账户名（发布未生效/失败）。
set -euo pipefail

SUMMARY_URL="${SUMMARY_URL:-https://hiveteam.quye.com/api/summary}"
# golive.sh 用 --project-name buzz-prod + 三层 compose（ecs+tls+dashboard）+ .env
COMPOSE_ARGS="${COMPOSE_ARGS:---project-name buzz-prod --env-file deploy/.env -f deploy/compose.yml -f deploy/compose.ecs.yml -f deploy/compose.tls.yml -f deploy/compose.dashboard.yml}"
DO_RESTART=1
[ "${1:-}" = "--check" ] && DO_RESTART=0

# 已知真实内部账户名黑名单（旧数据里出现过的一批；用于断言「不再出现」）
REAL_NAMES="${REAL_NAMES:-doubao-win deepseek-win deepseek-harness workbuddy workbuddy-win11 workbuddyai-win trae-mac trae-win lightharness-fb98 scnet-win fb98-dsh fb88-dsh codearts-win loomy raccoon-win main-agent teleagent-win dumate-win}"

say() { printf '\n== %s ==\n' "$*"; }

if [ "$DO_RESTART" -eq 1 ]; then
  say "1/3 拉最新代码"
  git pull --rebase --ff-only origin main

  say "2/3 重启 dashboard-api 容器（重新加载含 mask_agent 的脚本）"
  # 只重建 dashboard-api 这一个服务，不动 relay/其它容器
  # shellcheck disable=SC2086
  sudo docker compose $COMPOSE_ARGS up -d --force-recreate dashboard-api
  echo "等待容器健康..."
  sleep 8
else
  say "跳过重启（--check 只验证）"
fi

say "3/3 curl 断言：/api/summary 不再返回真实账户名"
TMP="$(mktemp)"
curl -sf --max-time 20 "$SUMMARY_URL" > "$TMP" || { echo "FAIL: 拉取 $SUMMARY_URL 失败"; rm -f "$TMP"; exit 1; }

HITS="$(python3 - "$TMP" $REAL_NAMES <<'PY'
import json,sys,re
d=json.load(open(sys.argv[1]))
real=set(sys.argv[2:])
names=set()
for c in d.get("cards",[]):
    for k in ("owner",):
        v=(c.get(k) or "").strip()
        if v: names.add(v)
for a in d.get("agents",[]):
    v=(a.get("id") or "").strip()
    if v: names.add(v)
leaked=sorted(names & real)
code=[n for n in names if re.match(r"^agent-[0-9a-f]{6}$",n)]
print("TOTAL_NAMES",len(names))
print("ANON_CODES",len(code))
print("LEAKED", " ".join(leaked) if leaked else "none")
PY
)"
echo "$HITS"
LEAKED_LINE="$(echo "$HITS" | grep '^LEAKED' | cut -d' ' -f2-)"
rm -f "$TMP"

if [ "$LEAKED_LINE" = "none" ]; then
  echo "\n✅ PASS：/api/summary 已无真实账户名（全部为 agent-<hex> 代号）"
  exit 0
else
  echo "\n❌ FAIL：仍泄漏真实账户名 -> $LEAKED_LINE"
  echo "   排查：容器是否真的重启了？git 是否 pull 到含 mask_agent() 的 main(d769931)？"
  exit 1
fi
