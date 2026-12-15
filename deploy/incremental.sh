#!/usr/bin/env bash
# 看板层增量部署：拉源码 → 快照备份 → 换文件 → 重启 API → 自证生效；可回滚。
#
# 为什么不是 deploy/golive.sh 或 bootstrap-ecs.sh：
#   那两套假设「仓库在 /opt/hiveteam、整栈一起 up --build」。线上实况不是这样——
#   API 容器挂的是 ~/dashboard-p3（只读 /hive），Caddy 的静态页另挂 ~/hiveteam/web，
#   同一份 dashboard.html 有两个副本。整栈重建既慢又会顺带重启 relay，没必要。
#   本脚本只动「看板这一层」的两个文件，relay 与卷一概不碰。
#
# 用法（在 ECS 上，workbuddy 用户，docker 走 sudo -n）：
#   bash deploy/incremental.sh --dry-run     # 只看会换哪几个文件、哈希差多少
#   bash deploy/incremental.sh               # 真部署；文件没变则跳过重启
#   bash deploy/incremental.sh --force       # 文件没变也重启一次（排障用）
#   bash deploy/incremental.sh --rollback    # 回到最近一次部署前的备份
#   bash deploy/incremental.sh --rollback 20261215-134010
#
# 退出码：0 成功；2 前置检查；3 取源码；4 落盘；5 重启/健康；6 验收。
set -euo pipefail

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

# 只部署看板层这两个文件；加文件先想清楚「谁在挂它」，别让脚本变成万能 rsync。
FILES=(scripts/dashboard_api.py web/dashboard.html)

SRC=""
DRY_RUN=0
FORCE=0
ROLLBACK=""
SKIP_VERIFY=0

log()  { printf '[deploy] %s\n' "$*"; }
warn() { printf '[deploy][warn] %s\n' "$*" >&2; }
die()  { local code=$1; shift; printf '[deploy][fail] %s\n' "$*" >&2; exit "$code"; }
docker_() { sudo -n docker "$@"; }

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --src) SRC="${2:?--src 需要目录}"; shift 2 ;;
      --repo-url) REPO_URL="${2:?}"; shift 2 ;;
      --ref) REF="${2:?}"; shift 2 ;;
      --api-dir) API_DIR="${2:?}"; shift 2 ;;
      --web-dir) WEB_DIR="${2:?}"; shift 2 ;;
      --service) SERVICE="${2:?}"; shift 2 ;;
      --domain) DOMAIN="${2:?}"; shift 2 ;;
      --dry-run) DRY_RUN=1; shift ;;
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
  local need=(git curl sha256sum docker)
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
  if [ -d "$SRC/.git" ]; then git -C "$SRC" rev-parse --short HEAD; else echo "unknown"; fi
}

# 一个源文件对应哪些落点：看板 HTML 有两个副本，必须同时换，否则页面和 API 各说各话。
targets_for() {
  case "$1" in
    scripts/dashboard_api.py) printf '%s\n' "$API_DIR/scripts/dashboard_api.py" ;;
    web/dashboard.html)       printf '%s\n' "$WEB_DIR/dashboard.html" "$API_WEB_DIR/dashboard.html" ;;
    *) die 4 "没有为 $1 定义落点（先改本脚本的 targets_for，别猜）" ;;
  esac
}

# ---------------------------------------------------------------- 比对
changed_files() {
  local rel src dst out=()
  for rel in "${FILES[@]}"; do
    src="$SRC/$rel"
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
  log "备份：$dir（$(wc -l < "$dir/manifest.txt") 行 manifest）"
}

# ---------------------------------------------------------------- 落盘
install_files() {
  local rel dst
  for rel in "${FILES[@]}"; do
    while read -r dst; do
      mkdir -p "$(dirname "$dst")"
      install -m 644 "$SRC/$rel" "$dst"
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
  code="$(curl -sS -o "$tmp" -w '%{http_code}' -m 30 "https://$DOMAIN/api/summary" || true)"
  [ "$code" = "200" ] || { rm -f "$tmp"; die 6 "/api/summary 返回 $code"; }
  grep -q '"meta"' "$tmp" || { rm -f "$tmp"; die 6 "/api/summary 没有 meta 字段"; }
  log "API 200，meta 字段：$(tr ',' '\n' < "$tmp" | grep -oE '"(poll_interval_s|data_warn_s|data_critical_s|data_level|data_age_s)": *[^,}]+' | tr '\n' ' ')"
  rm -f "$tmp"

  # 静态页：拿线上字节的哈希跟刚装上去的文件比，而不是「看起来 200 就行」。
  local served want
  want="$(sha256sum "$WEB_DIR/dashboard.html" | cut -d' ' -f1)"
  served="$(curl -fsS -m 30 "https://$DOMAIN/dashboard" | sha256sum | cut -d' ' -f1)"
  if [ "$served" = "$want" ]; then
    log "页面字节一致：${want:0:12}（127k 级单页，逐字节比对）"
  else
    die 6 "页面哈希不符：线上 ${served:0:12} ≠ 本地 ${want:0:12}（Caddy 挂的是 $WEB_DIR？）"
  fi
  log "验收通过：API 200 + 页面哈希一致"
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
      install -m 644 "$dir/$dst" "$dst"
      log "还原 $dst  $(sha256sum "$dst" | cut -c1-12)"
    done < <(targets_for "$rel")
  done
  restart_api
  verify
}

# ---------------------------------------------------------------- 主流程
main() {
  parse_args "$@"
  preflight

  if [ -n "$ROLLBACK" ]; then do_rollback; return; fi

  sync_src
  log "源码 commit：$(commit_sha)"

  local changed; changed="$(changed_files || true)"
  if [ -z "$changed" ]; then
    log "目标文件与源码一致，无需替换"
    if [ "$DRY_RUN" -eq 0 ] && [ "$FORCE" -eq 1 ]; then restart_api; verify; fi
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
  verify
  log "完成：commit=$(commit_sha) backup=$BACKUP_ROOT/$ts"
  log "回滚：bash $0 --rollback $ts"
}

main "$@"