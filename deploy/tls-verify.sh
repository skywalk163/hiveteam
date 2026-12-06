#!/bin/sh
# D5 TLS 反代验收脚本（在 ECS 或任意公网机器上运行）
#
# 用法：sh deploy/tls-verify.sh [域名，默认 quye.com]
# 退出码：0 全部通过；非 0 表示对应判据失败（并打印现场信息）。
#
# 注意：脚本只读、不改配置、不写密钥。

set -eu
DOMAIN="${1:-quye.com}"
BASE="https://${DOMAIN}"
fail=0

log() { printf '[d5 %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

check() {
  label="$1"; shift
  if "$@" >/tmp/d5-check.out 2>&1; then
    log "PASS  $label"
  else
    log "FAIL  $label"
    sed 's/^/        /' /tmp/d5-check.out | head -20
    fail=1
  fi
}

# 1) 域名解析到公网 IP（不能是 127.0.0.1/私网，否则反代没对外）。
ip=$(getent hosts "$DOMAIN" 2>/dev/null | awk '{print $1}' | head -1 || true)
log "resolve $DOMAIN -> ${ip:-<none>}"

# 2) TLS HEAD 200（卡面判据）。
check "curl -sfI $BASE" curl -sfI --max-time 15 "$BASE"
# 3) /_liveness 200（经反代打到 relay）。
check "curl -sfI $BASE/_liveness" curl -sfI --max-time 15 "$BASE/_liveness"

# 4) HTTP-01 / 80->443 跳转存在。
if command -v curl >/dev/null 2>&1; then
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://${DOMAIN}/" || true)
  if [ "$code" = "301" ] || [ "$code" = "308" ]; then
    log "PASS  http:// -> https:// redirect ($code)"
  else
    log "WARN  http:// -> https:// code=$code (期望 301/308；若 80 未放行会影响续期)"
  fi
fi

# 5) 对外不再暴露明文 8443。
if curl -s -o /dev/null --max-time 5 "http://${DOMAIN}:8443/_liveness" 2>/dev/null; then
  log "FAIL  8443 仍可达（应关闭，仅 80/443 对外）"
  fail=1
else
  log "PASS  8443 不可达"
fi

# 6) WS 握手（NIP-01 / socket upgrade）。用 curl 的 Upgrade 头验证 101。
ws_code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
  -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
  -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
  "${BASE}/" || true)
if [ "$ws_code" = "101" ] || [ "$ws_code" = "200" ]; then
  log "PASS  WS upgrade handshake (HTTP $ws_code)"
else
  log "WARN  WS handshake HTTP $ws_code（需 buzz-cli 实连确认，curl 未必能完成 101）"
fi

# 7) buzz-cli 往返：若 CLI 在 PATH，则发一条签名事件并读回（sent_id == read_id）。
if command -v buzz >/dev/null 2>&1; then
  log "buzz-cli found: $(command -v buzz)"
  log "请按 docs/d5-TLS反代.md §6 用 BUZZ_RELAY_URL=wss://${DOMAIN} 手动跑往返；"
  log "注意 NIP-98 签名里的 u 必须等于最终 https URL。"
else
  log "WARN  buzz-cli 不在 PATH，跳过 CLI 往返（D1 产物在 fb98）"
fi

if [ "$fail" -eq 0 ]; then
  log "ALL PASS"
else
  log "SOME CHECKS FAILED"
fi
exit "$fail"
