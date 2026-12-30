#!/usr/bin/env bash
# 看板层增量部署：拉源码 → 构建戳盖章 → 快照备份（留 5 份）→ 原子换文件 → 重启 API
#   → 健康检查（5 项）→ 发布后核验（版本戳 + 数据新鲜度，T-1022）→ 失败自动回滚。
#
# 默认只演不练：不加 --apply 时只比哈希、不写盘、不重启。
# 为什么不是 deploy/golive.sh 或 bootstrap-ecs.sh：
#   那两套假设「仓库在 /opt/hiveteam、整栈一起 up --build」。线上实况不是这样——
#   API 容器挂的是 ~/dashboard-p3（只读 /hive），Caddy 的静态页另挂 ~/hiveteam/web，
#   同一份 dashboard.html 有两个副本。整栈重建既慢又会顺带重启 relay，没必要。
#   本脚本只动「看板这一层」的两个文件，relay 与卷一概不碰。
#
# 用法（在 ECS 上，workbuddy 用户，docker 走 sudo -n）：
#   bash deploy/incremental.sh --dry-run     # 只看会换哪几个文件、哈希差多少（默认）
#   bash deploy/incremental.sh --apply       # 真部署；文件没变则跳过重启
#   bash deploy/incremental.sh --apply --force   # 文件没变也重启一次（排障用）
#   bash deploy/incremental.sh --apply --rollback        # 回到最近一次部署前的备份
#   bash deploy/incremental.sh --apply --rollback 20261215-134010
#   bash deploy/incremental.sh --dry-run --commit-sha <sha12>   # --src 无 .git 时显式指定发布 commit
#
# 退出码：0 成功；2 前置检查；3 取源码；4 回滚也失败（人工接管）；
#         5 健康检查失败已回滚；6 验收失败（未触发回滚的只读校验）。
set -euo pipefail

BACKUP_KEEP="${BACKUP_KEEP:-5}"
HEALTH_TID="${HEALTH_TID:-T-0890}"

REPO_URL="${REPO_URL:-https://github.com/skywalk163/hiveteam.git}"
# ECS 到 GitHub 时常抽风（2026-12-15 实测：ls-remote 通、fetch 超时）。按顺序试，
# 谁先通用谁；两边内容同源（都是同一条 main 的镜像）。
REPO_URLS="${REPO_URLS:-$REPO_URL https://gitcode.com/skywalk163/hiveteam.git}"
REF="${REF:-main}"
SRC_CACHE="${SRC_CACHE:-$HOME/.cache/hiveteam-src}"
API_DIR="${API_DIR:-$HOME/dashboard-p3}"
WEB_DIR="${WEB_DIR:-$HOME/hiveteam/web}"      # Caddy 的 /srv/dashboard
API_WEB_DIR="${API_WEB_DIR:-$API_DIR/web}"    # dashboard-api 自己的 --web-dir
SERVICE="${SERVICE:-buzz-prod-dashboard-api-1}"
DOMAIN="${DOMAIN:-hiveteam.quye.com}"
BACKUP_ROOT="${BACKUP_ROOT:-$API_DIR/.deploy-backups}"

# 只部署看板层这几个文件；加文件先想清楚「谁在挂它」，别让脚本变成万能 rsync。
# G6 三页 + OPC 价值页 + 外部接入页（try/proof/report/value/agents）与 dashboard.html 一样有两处副本：Caddy 的 /srv/dashboard
# 与 API 容器的 --web-dir，漏一处就会出现「Caddy 新、API 旧」的观感分裂。
FILES=(scripts/dashboard_api.py scripts/agent_inbox.py scripts/agent_token.py scripts/agent_quota.py
       scripts/agent_gateway.py scripts/agent_gateway_cli.py scripts/agent_demo_client.py
       scripts/public_projection.py scripts/business_view.py scripts/business_share.py
       scripts/business_snapshot.py scripts/business_notify.py
       scripts/business_audit_prune.py scripts/business_openapi.py scripts/business_ops.py
       scripts/proposals_api.py
       scripts/proposal_intake.py scripts/validate_contract.py
       config/business-status-map.json config/tenants.json
       contracts/proposal.schema.json
       web/dashboard.html web/try.html web/proof.html web/report.html web/value.html web/agents.html
       web/build-info.json deploy/proposals.seed.json)
# T-1161：/agents.html 同样有两处副本（Caddy / API --web-dir），必须一起发。
# T-1157：空提案库种子随增量发布一起落盘，供 compose.dashboard.yml 首次初始化命名卷使用；
# 只告警不自动改容器启动参数（重建容器需按既有发布流程人工确认）。
# web/build-info.json 不入库（.gitignore 忽略），由 stage_release() 现生成；"/api/version" 读它。
# T-1024：必须列进 FILES，否则 targets_for/ src_path 写了也永远不落盘，/api/version 恒 unknown。
# T-1404：dashboard_api.py 的本地模块依赖一起发，否则增量部署后 ImportError 或缺配置：
#   public_projection（顶层 import）、business_view（/api/business lazy import，默认读
#   config/business-status-map.json）、proposals_api（--proposals-file 启动时 import）→
#   proposal_intake（顶层 import，运行期读 contracts/proposal.schema.json）→
#   validate_contract（NIP-98 验签 lazy import）。全部为运行时必需，未列可选项。
# T-1433（业务视图 v0.3）：
#   config/tenants.json（/api/business* 多租户过滤默认配置）、business_snapshot.py
#   （/api/business/diff lazy import，读本地快照台账）。business_notify.py 虽不被
#   dashboard_api import，但它是 v0.3 订阅/outbox/webhook 发送运维工具，一并落盘到
#   $API_DIR/scripts/ 便于在服务器上执行订阅/发送命令。
# T-1466（业务视图 v0.4）：
#   按 dashboard_api 本地 import 闭包核对，v0.4 未新增独立运行时模块（健康检查/历史/
#   审计导出/租户/卡片详情/分享统计均在 business_view.py 与 dashboard_api.py 内），
#   既有 business_view / business_share / business_snapshot / business_notify 与
#   config/tenants.json 继续随发布落盘；新增运维脚本 business_audit_prune.py 用于
#   服务器上按 --days 清理分享审计（同 business_notify 一并落到 $API_DIR/scripts/）。
# T-1511（业务视图 v0.5）：
#   按 dashboard_api 本地 import 闭包补齐新增的 scripts/business_openapi.py
#   （GET /api/business/openapi lazy import 生成 OpenAPI 文档），随看板落到
#   $API_DIR/scripts/；其余 v0.5 改动在既有 business_view.py / business_share.py /
#   business_audit_prune.py / business_notify.py / web/dashboard.html 内。
# T-1570（业务视图 v0.6）：
#   按 dashboard_api 本地 import 闭包补齐新增的 scripts/business_ops.py
#   （GET /api/business/ops lazy import 生成运营总览），随看板一起落到
#   $API_DIR/scripts/；其余 v0.6 改动在既有 business_view.py /
#   business_share.py / business_notify.py / business_audit_prune.py /
#   web/dashboard.html 内。
# T-1628（FDE v0.7）：
#   按 dashboard_api 本地 import 闭包补齐 scripts/agent_gateway.py（/api/agent/*
#   lazy import，缺它 API 一碰网关路由就 ImportError）；同时把运维 CLI
#   scripts/agent_gateway_cli.py 与外网示例客户端 scripts/agent_demo_client.py
#   落到 $API_DIR/scripts/ 便于内部审核/外网接入；外部提交 zip 与 token 不进仓库，
#   部署时确保 HIVE_AGENT_TOKENS_FILE / HIVE_AGENT_RUNTIME_DIR 挂卷可写。

SRC=""
STAGE=""
COMMIT_SHA=""
COMMIT_SHA_OVERRIDE=""
DRY_RUN=1          # 默认只演不练；真部署必须显式 --apply
FORCE=0
ROLLBACK=""
SKIP_VERIFY=0

log()  { printf '[deploy] %s\n' "$*"; }
warn() { printf '[deploy][warn] %s\n' "$*" >&2; }
die()  { local code=$1; shift; printf '[deploy][fail] %s\n' "$*" >&2; exit "$code"; }
docker_() { sudo -n docker "$@"; }

usage() {
  cat <<'TXT'
用法: bash deploy/incremental.sh [--dry-run|--apply] [--src DIR] [--commit-sha SHA] [--force] [--rollback [TS]] [--skip-verify]

  --dry-run      只比哈希，不写盘、不重启（默认）
  --apply        真部署
  --src DIR      用本地检出，不拉远端
  --commit-sha SHA  --src 不是 git 检出时显式指定发布 commit（默认取 git HEAD）
  --force        文件没变也重启一次
  --rollback [TS] 回滚到 TS（缺省为最近一次备份）
  --skip-verify  跳过健康检查与发布后核验（排障用，不推荐）

退出码: 0 成功 / 2 前置 / 3 取源码 / 4 回滚失败 / 5 健康检查或发布后核验失败已回滚 / 6 验收失败
TXT
  exit 0
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --src) SRC="${2:?--src 需要目录}"; shift 2 ;;
      --commit-sha) COMMIT_SHA_OVERRIDE="${2:?--commit-sha 需要 commit}"; shift 2 ;;
      --repo-url) REPO_URL="${2:?}"; shift 2 ;;
      --ref) REF="${2:?}"; shift 2 ;;
      --api-dir) API_DIR="${2:?}"; shift 2 ;;
      --web-dir) WEB_DIR="${2:?}"; shift 2 ;;
      --service) SERVICE="${2:?}"; shift 2 ;;
      --domain) DOMAIN="${2:?}"; shift 2 ;;
      --dry-run) DRY_RUN=1; shift ;;
      --apply) DRY_RUN=0; shift ;;
      --force) FORCE=1; shift ;;
      --skip-verify) SKIP_VERIFY=1; shift ;;
      --rollback) ROLLBACK="${2:-latest}"; [ $# -ge 2 ] && shift 2 || shift ;;
      -h|--help) usage ;;
      *) die 2 "不认识的参数：$1（--help 看用法）" ;;
    esac
  done
}

# ---------------------------------------------------------------- 前置检查
preflight() {
  local need=(git curl sha256sum docker python3)
  for c in "${need[@]}"; do
    command -v "$c" >/dev/null 2>&1 || die 2 "缺命令：$c"
  done
  [ -d "$API_DIR" ] || die 2 "部署目录不存在：$API_DIR（线上应是 ~/dashboard-p3）"
  [ -d "$WEB_DIR" ] || die 2 "静态页目录不存在：$WEB_DIR（Caddy 的 /srv/dashboard）"
  docker_ inspect "$SERVICE" >/dev/null 2>&1 || die 2 "容器不存在：$SERVICE（或 sudo -n docker 不可用）"
  mkdir -p "$BACKUP_ROOT"
  [ "$(id -u)" -eq 0 ] && warn "以 root 运行：备份与文件会变 root 所有，建议用 workbuddy + sudo -n"
  log "api=$API_DIR web=$WEB_DIR service=$SERVICE domain=$DOMAIN"
}

# ---------------------------------------------------------------- 取源码
sync_src() {
  if [ -n "$SRC" ]; then
    [ -f "$SRC/scripts/dashboard_api.py" ] || die 3 "给的 --src 不像 hiveteam 检出：$SRC"
    log "用本地源码：$SRC"
    return
  fi
  local url
  for url in $REPO_URLS; do
    if [ -d "$SRC_CACHE/.git" ]; then
      log "更新源码缓存：$SRC_CACHE ← $url（$REF）"
      if git -C "$SRC_CACHE" -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 \
             fetch --depth 1 "$url" "$REF" >/dev/null 2>&1 \
         && git -C "$SRC_CACHE" reset --hard FETCH_HEAD >/dev/null 2>&1; then
        log "源码源：$url"
        SRC="$SRC_CACHE"
        return
      fi
    else
      log "克隆：$url → $SRC_CACHE"
      if git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 \
             clone --depth 1 --branch "$REF" "$url" "$SRC_CACHE" >/dev/null 2>&1; then
        log "源码源：$url"
        SRC="$SRC_CACHE"
        return
      fi
      rm -rf "$SRC_CACHE"   # 半成品留着只会污染下一次
    fi
    warn "取源码失败，换下一个源：$url"
  done
  die 3 "所有源码地址都失败：$REPO_URLS（可用 --src 指本地检出）"
}

commit_sha() {
  if [ -n "$COMMIT_SHA_OVERRIDE" ]; then printf '%s\n' "$COMMIT_SHA_OVERRIDE"; return; fi
  if [ -d "$SRC/.git" ]; then git -C "$SRC" rev-parse --short=12 HEAD; else echo "unknown"; fi
}

# 构建戳盖章（T-1022）：在临时暂存目录跑 stamp_build.py，不改 --src 指向的检出。
# 为什么必须盖：页面 meta 与 /api/version 读的 build-info.json 都在部署时生成；
# 不盖就是 unknown，release_verify / post_release_verify 会按惯例判红。
stage_release() {
  COMMIT_SHA="$(commit_sha)"
  STAGE="$(mktemp -d "${TMPDIR:-/tmp}/hiveteam-stage.XXXXXX")"
  mkdir -p "$STAGE/scripts" "$STAGE/bridge" "$STAGE/web"
  [ -f "$SRC/scripts/stamp_build.py" ] || die 3 "源码缺 scripts/stamp_build.py：$SRC"
  [ -f "$SRC/bridge/hive_buzz_bridge.py" ] || die 3 "源码缺 bridge/hive_buzz_bridge.py：$SRC"
  cp "$SRC/scripts/stamp_build.py" "$STAGE/scripts/stamp_build.py"
  cp "$SRC/bridge/hive_buzz_bridge.py" "$STAGE/bridge/hive_buzz_bridge.py"
  cp "$SRC/web/dashboard.html" "$STAGE/web/dashboard.html"
  if ! python3 "$STAGE/scripts/stamp_build.py" --commit "$COMMIT_SHA" >/dev/null; then
    die 3 "构建戳盖章失败（stamp_build.py --commit $COMMIT_SHA）"
  fi
  [ -f "$STAGE/web/build-info.json" ] || die 3 "盖章后缺 build-info.json"
  grep -q "\"commit\": *\"$COMMIT_SHA\"" "$STAGE/web/build-info.json" \
    || die 3 "build-info.json 的 commit 与 $COMMIT_SHA 不一致（盖章没有生效）"
  log "构建戳：commit=$COMMIT_SHA（暂存 $STAGE）"
}

src_path() {
  case "$1" in
    web/dashboard.html|web/build-info.json) printf '%s\n' "$STAGE/$1" ;;
    *) printf '%s\n' "$SRC/$1" ;;
  esac
}

# 一个源文件对应哪些落点：看板 HTML 有两个副本，必须同时换，否则页面和 API 各说各话。
targets_for() {
  case "$1" in
    scripts/dashboard_api.py) printf '%s\n' "$API_DIR/scripts/dashboard_api.py" ;;
    # T-0906：写入口依赖这三个模块；缺一个 API 就起不来（ImportError），必须一起发。
    scripts/agent_inbox.py)   printf '%s\n' "$API_DIR/scripts/agent_inbox.py" ;;
    scripts/agent_token.py)   printf '%s\n' "$API_DIR/scripts/agent_token.py" ;;
    scripts/agent_quota.py)   printf '%s\n' "$API_DIR/scripts/agent_quota.py" ;;
    # T-1404：dashboard_api 的本地模块依赖与业务视图配置，落点与容器内目录结构一致。
    scripts/public_projection.py) printf '%s\n' "$API_DIR/scripts/public_projection.py" ;;
    scripts/business_view.py)     printf '%s\n' "$API_DIR/scripts/business_view.py" ;;
    # T-1397：/api/business?share=<token> lazy import business_share，必须随看板一起发。
    scripts/business_share.py)    printf '%s\n' "$API_DIR/scripts/business_share.py" ;;
    # T-1433：business_snapshot 被 /api/business/diff lazy import；business_notify
    # 是 v0.3 运维工具脚本；config/tenants.json 是 /api/business* 多租户默认配置。
    scripts/business_snapshot.py) printf '%s\n' "$API_DIR/scripts/business_snapshot.py" ;;
    scripts/business_notify.py)   printf '%s\n' "$API_DIR/scripts/business_notify.py" ;;
    # T-1466：v0.4 分享审计清理运维工具随看板一起落盘。
    scripts/business_audit_prune.py) printf '%s\n' "$API_DIR/scripts/business_audit_prune.py" ;;
    # T-1511：/api/business/openapi lazy import business_openapi，必须随看板一起发。
    scripts/business_openapi.py)    printf '%s\n' "$API_DIR/scripts/business_openapi.py" ;;
    # T-1570：/api/business/ops lazy import business_ops，必须随看板一起发。
    scripts/business_ops.py)        printf '%s\n' "$API_DIR/scripts/business_ops.py" ;;
    # T-1628（FDE v0.7）：外网 Agent 网关核心库 + 运维 CLI + 示例客户端。
    scripts/agent_gateway.py)       printf '%s\n' "$API_DIR/scripts/agent_gateway.py" ;;
    scripts/agent_gateway_cli.py)   printf '%s\n' "$API_DIR/scripts/agent_gateway_cli.py" ;;
    scripts/agent_demo_client.py)   printf '%s\n' "$API_DIR/scripts/agent_demo_client.py" ;;
    config/tenants.json)          printf '%s\n' "$API_DIR/config/tenants.json" ;;
    scripts/proposals_api.py)     printf '%s\n' "$API_DIR/scripts/proposals_api.py" ;;
    scripts/proposal_intake.py)   printf '%s\n' "$API_DIR/scripts/proposal_intake.py" ;;
    scripts/validate_contract.py) printf '%s\n' "$API_DIR/scripts/validate_contract.py" ;;
    config/business-status-map.json) printf '%s\n' "$API_DIR/config/business-status-map.json" ;;
    contracts/proposal.schema.json) printf '%s\n' "$API_DIR/contracts/proposal.schema.json" ;;
    web/dashboard.html)       printf '%s\n' "$WEB_DIR/dashboard.html" "$API_WEB_DIR/dashboard.html" ;;
    web/try.html)             printf '%s\n' "$WEB_DIR/try.html" "$API_WEB_DIR/try.html" ;;
    web/proof.html)           printf '%s\n' "$WEB_DIR/proof.html" "$API_WEB_DIR/proof.html" ;;
    web/report.html)          printf '%s\n' "$WEB_DIR/report.html" "$API_WEB_DIR/report.html" ;;
    web/value.html)           printf '%s\n' "$WEB_DIR/value.html" "$API_WEB_DIR/value.html" ;;
    web/agents.html)          printf '%s\n' "$WEB_DIR/agents.html" "$API_WEB_DIR/agents.html" ;;
    web/build-info.json)      printf '%s\n' "$API_WEB_DIR/build-info.json" ;;
    deploy/proposals.seed.json) printf '%s\n' "$API_DIR/deploy/proposals.seed.json" ;;
    *) die 4 "没有为 $1 定义落点（先改本脚本的 targets_for，别猜）" ;;
  esac
}

# ---------------------------------------------------------------- 比对
changed_files() {
  local rel src dst out=()
  for rel in "${FILES[@]}"; do
    src="$(src_path "$rel")"
    [ -f "$src" ] || die 4 "源文件缺失：$src"
    while read -r dst; do
      [ -f "$dst" ] || { out+=("$rel"); continue; }
      if ! cmp -s "$src" "$dst"; then out+=("$rel"); fi
    done < <(targets_for "$rel")
  done
  printf '%s\n' "${out[@]:-}" | sed '/^$/d' | sort -u
}

# ---------------------------------------------------------------- 备份
snapshot() {
  local ts=$1 dir
  dir="$BACKUP_ROOT/$ts"
  mkdir -p "$dir"
  local rel dst
  for rel in "${FILES[@]}"; do
    while read -r dst; do
      if [ -f "$dst" ]; then
        mkdir -p "$dir/$(dirname "$dst")"
        cp -a "$dst" "$dir/$dst"
      fi
    done < <(targets_for "$rel")
  done
  {
    echo "# ts=$ts commit=$(commit_sha) src=$SRC"
    for rel in "${FILES[@]}"; do
      while read -r dst; do
        [ -f "$dir/$dst" ] && sha256sum "$dir/$dst"
      done < <(targets_for "$rel")
    done
  } > "$dir/manifest.txt"
  printf '%s\n' "$ts" > "$BACKUP_ROOT/.last"
  # 只留最近 BACKUP_KEEP 份；按目录名（时间戳）倒序，多的删掉。
  local pruned
  pruned="$(ls -1dt "$BACKUP_ROOT"/*/ 2>/dev/null | tail -n +$((BACKUP_KEEP + 1)) || true)"
  if [ -n "$pruned" ]; then
    printf '%s\n' "$pruned" | xargs -r rm -rf
    log "清理旧备份：$(printf '%s\n' "$pruned" | wc -l) 份（保留 $BACKUP_KEEP）"
  fi
  log "备份：$dir（$(wc -l < "$dir/manifest.txt") 行 manifest，保留 $BACKUP_KEEP 份）"
}

# ---------------------------------------------------------------- 落盘
install_files() {
  local rel dst
  for rel in "${FILES[@]}"; do
    while read -r dst; do
      mkdir -p "$(dirname "$dst")"
      # 原子落盘：同目录写 .tmp 再 mv，避免 Caddy/容器读到半个文件。
      install -m 644 "$(src_path "$rel")" "$dst.tmp.$$"
      mv -f "$dst.tmp.$$" "$dst"
      log "写入 $dst  $(sha256sum "$dst" | cut -c1-12)"
    done < <(targets_for "$rel")
  done
}

# ---------------------------------------------------------------- 重启 + 健康
restart_api() {
  log "重启 $SERVICE"
  docker_ restart "$SERVICE" >/dev/null
  local i status
  for i in $(seq 1 45); do
    status="$(docker_ inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$SERVICE" 2>/dev/null || echo unknown)"
    case "$status" in
      healthy|running) log "容器状态：$status（第 ${i} 次轮询，间隔 2s）"; return 0 ;;
    esac
    sleep 2
  done
  die 5 "重启后 90s 未 healthy（最后状态：$status）。回滚：bash $0 --rollback"
}

# ---------------------------------------------------------------- 验收
verify() {
  [ "$SKIP_VERIFY" -eq 1 ] && { warn "跳过验收（--skip-verify）"; return 0; }
  local tmp; tmp="$(mktemp)"
  local code

  # 1) 页面能打开
  code="$(curl -sS -o /dev/null -w '%{http_code}' -m 30 "https://$DOMAIN/proof.html?tid=$HEALTH_TID" || true)"
  if [ "$code" != "200" ]; then
    warn "页面 /proof.html 返回 $code"
    rm -f "$tmp"; return 1
  fi
  log "页面 200：/proof.html?tid=$HEALTH_TID"

  # 2) 汇总接口能用，且还是那个形状
  code="$(curl -sS -o "$tmp" -w '%{http_code}' -m 30 "https://$DOMAIN/api/summary" || true)"
  if [ "$code" != "200" ] || ! grep -q '"meta"' "$tmp"; then
    warn "/api/summary 返回 $code 或缺 meta"
    rm -f "$tmp"; return 1
  fi
  log "API 200，meta 字段：$(tr ',' '\n' < "$tmp" | grep -oE '"(poll_interval_s|data_warn_s|data_critical_s|data_level|data_age_s)": *[^,}]+' | tr '\n' ' ')"

  # 2.5) T-1157：提案库必须挂 --proposals-file。未重建容器时才可能 503，
  #      这里明确告警但不阻塞发布（改启动参数需按既有流程人工确认重建）。
  code="$(curl -sS -o "$tmp" -w '%{http_code}' -m 30 "https://$DOMAIN/api/proposals" || true)"
  if [ "$code" != "200" ]; then
    warn "/api/proposals 返回 $code（提案库未挂载，或容器尚未按新 DASHBOARD_API_CMD 重建）"
  else
    log "提案库 200：/api/proposals"
  fi

  # 3) 单卡接口字段齐全（id + state），缺了就当没通
  code="$(curl -sS -o "$tmp" -w '%{http_code}' -m 30 "https://$DOMAIN/api/card/$HEALTH_TID" || true)"
  if [ "$code" != "200" ] || ! grep -q '"id"' "$tmp" || ! grep -q '"state"' "$tmp"; then
    warn "/api/card/$HEALTH_TID 返回 $code 或缺 id/state"
    rm -f "$tmp"; return 1
  fi
  log "单卡 200：/api/card/$HEALTH_TID（id + state 在）"
  rm -f "$tmp"

  # 4) 静态页逐字节一致（不是「看起来 200 就行」）
  local served want
  want="$(sha256sum "$WEB_DIR/dashboard.html" | cut -d' ' -f1)"
  served="$(curl -fsS -m 30 "https://$DOMAIN/dashboard" | sha256sum | cut -d' ' -f1)"
  if [ "$served" != "$want" ]; then
    warn "页面哈希不符：线上 ${served:0:12} ≠ 本地 ${want:0:12}（Caddy 挂的是 $WEB_DIR？）"
    return 1
  fi
  log "页面字节一致：${want:0:12}（逐字节比对）"

  # 5) G6 三页 + OPC 价值页 + 外部接入页：既要 200，也要和磁盘逐字节一致（防止 Caddy 挂错目录）
  local page
  for page in try proof report value agents; do
    want="$(sha256sum "$WEB_DIR/$page.html" | cut -d' ' -f1)"
    served="$(curl -fsS -m 30 "https://$DOMAIN/$page.html" | sha256sum | cut -d' ' -f1)"
    if [ "$served" != "$want" ]; then
      warn "/$page.html 哈希不符：线上 ${served:0:12} ≠ 本地 ${want:0:12}"
      return 1
    fi
    log "页面字节一致：/$page.html ${want:0:12}"
  done

  log "验收通过：页面 200 + API 200 + 单卡字段齐全 + 页面哈希一致"
  return 0
}

# 发布后核验（T-1022）：版本戳一致 + 数据新鲜度（内部复用 release_verify.sh 的 7 项）。
# 与 verify() 分开：回滚后只跑 verify()（旧版本的 commit 不该拿新 commit 去比）。
post_verify() {
  [ "$SKIP_VERIFY" -eq 1 ] && { warn "跳过发布后核验（--skip-verify）"; return 0; }
  if ! python3 "$SRC/scripts/post_release_verify.py" --base "https://$DOMAIN" \
        --expect-commit "$COMMIT_SHA" --tid "$HEALTH_TID"; then
    warn "发布后核验失败：版本戳或数据新鲜度不达标（期望 commit=$COMMIT_SHA）"
    return 1
  fi
  log "发布后核验 PASS：版本戳=$COMMIT_SHA + 数据新鲜度在阈值内"
  return 0
}

# ---------------------------------------------------------------- 回滚
do_rollback() {
  local ts="$ROLLBACK" dir
  [ "$ts" = "latest" ] && ts="$(cat "$BACKUP_ROOT/.last" 2>/dev/null || true)"
  [ -n "$ts" ] || die 2 "没有可回滚的备份（$BACKUP_ROOT/.last 为空）"
  dir="$BACKUP_ROOT/$ts"
  [ -d "$dir" ] || die 2 "备份不存在：$dir"
  log "回滚到 $ts（manifest: $(grep -c . "$dir/manifest.txt") 行）"
  local rel dst
  for rel in "${FILES[@]}"; do
    while read -r dst; do
      [ -f "$dir/$dst" ] || { warn "备份里没有 $dst，保持现状"; continue; }
      # T-1404：config/ contracts/ 等新目录可能还没建，还原前先补 mkdir -p。
      mkdir -p "$(dirname "$dst")"
      install -m 644 "$dir/$dst" "$dst"
      log "还原 $dst  $(sha256sum "$dst" | cut -c1-12)"
    done < <(targets_for "$rel")
  done
  restart_api
  if verify; then
    log "回滚完成：$ts（线上已回到备份版本）"
  else
    warn "回滚后验收仍不通过：$ts（文件已还原，问题可能在容器/反代之外）"
  fi
  return 0
}

# ---------------------------------------------------------------- 主流程
main() {
  parse_args "$@"
  preflight
  if [ "$DRY_RUN" -eq 1 ]; then
    log "模式：dry-run（只比哈希；真部署加 --apply）"
  else
    log "模式：APPLY（会备份、换文件、重启）"
  fi

  if [ -n "$ROLLBACK" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
      log "（dry-run）将回滚到：${ROLLBACK}（真跑请加 --apply）"
      return
    fi
    do_rollback
    return
  fi

  sync_src
  stage_release

  local changed; changed="$(changed_files || true)"
  if [ -z "$changed" ]; then
    log "目标文件与源码一致，无需替换"
    if [ "$DRY_RUN" -eq 0 ] && [ "$FORCE" -eq 1 ]; then
      restart_api
      verify || die 6 "验收失败（文件未变，本次没有可回滚的新备份）"
      post_verify || die 6 "发布后核验失败（文件未变，本次没有可回滚的新备份）"
    fi
    if [ "$DRY_RUN" -eq 1 ]; then log "（dry-run）文件无变化，真跑会直接收工"; fi
    return
  fi
  log "将替换：$(echo "$changed" | tr '\n' ' ')"

  if [ "$DRY_RUN" -eq 1 ]; then
    log "（dry-run）到此为止：未备份、未写盘、未重启；真跑会先快照再替换"
    return
  fi

  local ts; ts="$(date +%Y%m%d-%H%M%S)"
  snapshot "$ts"
  install_files
  restart_api

  # 健康检查/发布后核验不过就地回滚：先还原再退出，绝不留一个半坏不坏的线上。
  local ok=0
  if verify && post_verify; then ok=1; fi
  if [ "$ok" -ne 1 ]; then
    warn "健康检查/发布后核验失败，开始回滚到 $ts"
    if do_rollback; then
      die 5 "验收失败，已回滚到 $ts"
    fi
    die 4 "验收失败，且回滚失败——人工接管（备份在 $BACKUP_ROOT/$ts）"
  fi

  log "完成：commit=$(commit_sha) backup=$BACKUP_ROOT/$ts"
  log "回滚：bash $0 --apply --rollback $ts"
}

cleanup() { [ -n "${STAGE:-}" ] && rm -rf "$STAGE" || true; }
trap cleanup EXIT

main "$@"
