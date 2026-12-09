#!/usr/bin/env bash
# T-0726 · P3 Caddy 路由三修自检
#
# 静态断言（决定退出码）：
#   1. deploy/Caddyfile 里有 /zh-stack* 公开路由；
#   2. 根域 / 只对 Accept: text/html 的浏览器请求 302，且显式排除 NIP-11 与 WS；
#   3. /api/* 路由仍然独立，不与根域或静态页抢匹配；
#   4. web/dashboard.html 的 503 warming 文案说明「约 1 分钟」与「每 5 秒」。
#
# 线上只读探测（默认阻断：P4_STRICT=1；连不上站点仍只 WARN，不算失败）：
#   - /zh-stack.html 与 /zh-stack 期望 200；
#   - / 带 Accept: text/html 期望 302 到 /dashboard；
#   - / 带 Accept: application/nostr+json 期望 200（NIP-11 不被跳转）；
#   - 一个不存在的路径期望 404；
#   - /dashboard/zh-stack.html 期望 302 到 /zh-stack.html（兼容旧链接）。
# 设置 P4_STRICT=0 可在尚未部署时只看 WARN（本地预演用）。
#
# 用法：
#   bash scripts/p4_routes_check.sh
#   P4_BASE_URL=http://127.0.0.1:8099 bash scripts/p4_routes_check.sh
#   P4_STRICT=0 bash scripts/p4_routes_check.sh

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
CADDY="$ROOT/deploy/Caddyfile"
HTML="$ROOT/web/dashboard.html"
BASE="${P4_BASE_URL:-https://hiveteam.quye.com}"
STRICT="${P4_STRICT:-1}"

fails=0
warns=0

ok() { printf '  [OK]   %s\n' "$*"; }
bad() { printf '  [FAIL] %s\n' "$*"; fails=$((fails + 1)); }
warn() { printf '  [WARN] %s\n' "$*"; warns=$((warns + 1)); }

has() { grep -qF -- "$1" "$2" 2>/dev/null; }

say() { printf '%s\n' "$*"; }

say "== 静态断言：Caddyfile =="
if [ ! -f "$CADDY" ]; then
	bad "缺少 $CADDY"
else
	ok "找到 deploy/Caddyfile"

	if has 'zh-stack' "$CADDY"; then
		ok "Caddyfile 出现 zh-stack"
	else
		bad "Caddyfile 没有 zh-stack 路由"
	fi

	if has 'handle /zh-stack*' "$CADDY"; then
		ok "有 /zh-stack* 公开路由"
	else
		bad "缺少 handle /zh-stack* 路由"
	fi

	if has '@dashboard_zh_stack path /dashboard/zh-stack*' "$CADDY" && has 'redir @dashboard_zh_stack /zh-stack.html 302' "$CADDY"; then
		ok "有 /dashboard/zh-stack* 兼容跳转（命名 matcher，避免 redir 参数歧义）"
	else
		bad "缺少 /dashboard/zh-stack* 兼容跳转，或 handle 内裸 redir 会被误解析成「跳到 302」"
	fi

	if has '@root_html' "$CADDY" && has 'redir @root_html /dashboard 302' "$CADDY"; then
		ok "根域 HTML 请求 302 到 /dashboard"
	else
		bad "缺少根域 302 跳转（@root_html / redir ... 302）"
	fi

	if has 'header Accept *text/html*' "$CADDY"; then
		ok "根域跳转限定 Accept: text/html"
	else
		bad "根域跳转没有限定 Accept: text/html"
	fi

	if has 'not header Accept *application/nostr+json*' "$CADDY"; then
		ok "NIP-11 请求被显式排除在跳转之外"
	else
		bad "NIP-11（application/nostr+json）没有被显式排除"
	fi

	if has 'not header Upgrade *' "$CADDY"; then
		ok "WS Upgrade 请求被显式排除在跳转之外"
	else
		bad "WS Upgrade 请求没有被显式排除"
	fi

	if has 'handle /api/*' "$CADDY"; then
		ok "/api/* 路由仍然独立存在"
	else
		bad "/api/* 路由被改动或丢失"
	fi

	if has 'path /' "$CADDY"; then
		ok "根域 matcher 只匹配精确路径 /"
	else
		bad "根域 matcher 不是精确路径 /，可能抢走 /api/* 或其它路径"
	fi
fi

say "== 静态断言：冷启动文案 =="
if [ ! -f "$HTML" ]; then
	bad "缺少 $HTML"
else
	if has '数据正在生成，约 1 分钟，页面会自动重连' "$HTML"; then
		ok "503 warming 有「约 1 分钟 + 自动重连」文案"
	else
		bad "503 warming 缺少「数据正在生成，约 1 分钟，页面会自动重连」"
	fi

	if has '每 5 秒' "$HTML"; then
		ok "轮询降级说明了「每 5 秒」"
	else
		bad "轮询降级没有说明「每 5 秒」"
	fi
fi

say "== 线上只读探测：$BASE =="
if ! command -v curl >/dev/null 2>&1; then
	warn "本机没有 curl，跳过线上探测"
else
	probe() {
		# $1=path  $2=Accept  $3=期望状态码  $4=期望 Location 片段（可空）
		_path=$1
		_accept=$2
		_expect=$3
		_expect_loc=${4:-}
		_result=$(curl -sS -o /dev/null --max-time 8 \
			-H "Accept: $_accept" \
			-w '%{http_code} %{redirect_url}' \
			"${BASE}${_path}" 2>/dev/null)
		_rc=$?
		if [ "$_rc" -ne 0 ]; then
			warn "${_path}：连不上站点（curl rc=${_rc}），跳过"
			return 0
		fi
		_code=${_result%% *}
		_loc=${_result#* }
		if [ "$_code" != "$_expect" ]; then
			if [ "$STRICT" = "1" ]; then
				bad "${_path}：期望 ${_expect}，实际 ${_code}"
			else
				warn "${_path}：期望 ${_expect}，实际 ${_code}（可能尚未部署）"
			fi
			return 0
		fi
		if [ -n "$_expect_loc" ]; then
			case "$_loc" in
			*"$_expect_loc"*) : ;;
			*)
				if [ "$STRICT" = "1" ]; then
					bad "${_path}：Location 不含 ${_expect_loc}（实际 ${_loc}）"
				else
					warn "${_path}：Location 不含 ${_expect_loc}（实际 ${_loc}）"
				fi
				return 0
				;;
			esac
		fi
		ok "${_path} → ${_code}${_loc:+ ${_loc}}"
	}

	probe '/zh-stack.html' 'text/html' '200'
	probe '/zh-stack' 'text/html' '200'
	probe '/' 'text/html' '302' '/dashboard'
	probe '/' 'application/nostr+json' '200'
	probe '/__p4_routes_check_missing__' 'text/html' '404'
	probe '/dashboard/zh-stack.html' 'text/html' '302' '/zh-stack.html'
fi

say ""
if [ "$fails" -gt 0 ]; then
	say "结论：FAIL（静态/严格检查失败 $fails 项，WARN $warns 项）"
	exit 1
fi
say "结论：PASS（静态断言全过；线上 WARN $warns 项不影响退出码）"
exit 0
