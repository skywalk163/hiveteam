#!/bin/sh
# T-0807 发布校验闸门：线上到底是不是这版代码？
#
# 判据以 **commit sha 匹配**为准，字节数只作辅助输出：构建戳注入后字节数每次都会变，
# 拿它当相等判据等于每次都要人工确认。
#
# 用法：
#   sh scripts/release_verify.sh --base https://hiveteam.quye.com --expect-commit <sha>
#   sh scripts/release_verify.sh --base http://127.0.0.1:8099 --expect-commit <sha> --tid T-0806
#   sh scripts/release_verify.sh --selftest          # 用本地静态站自检闸门本身
#
# 检查项（--selftest 只跑前两项）：
#   1 /dashboard 的构建戳（meta[name=hiveteam-build]）与 --expect-commit 一致
#   2 /api/version 的 commit 与页面构建戳一致（页面旧、API 新也算漂移）
#   3 /api/healthz = 200
#   4 根域 Accept: text/html 仍是 302/308（http→https，不被 SPA 抢走）
#   5 根域 Accept: application/nostr+json = 200 且是 JSON（NIP-11 没被 302 抢走）
#   6 /zh-stack.html = 200
#   7 /api/card/<tid> = 200
#
# G3-T05 接入（只此一处）：客户端互操作一致性套件挂在这里，发布前先跑 conformance，
# 再谈「线上是不是这版代码」——先把客户端能不能接上验了。
#
#   sh scripts/release_verify.sh --conformance mcp --conformance-only   # 纯离线，不需要 --base
#   sh scripts/release_verify.sh --base <url> --expect-commit <sha> --conformance cli
#
# 退出码：0 全绿；1 有 FAIL；2 用法/环境错误。

set -u

BASE=""
EXPECT=""
TID="T-0001"
SELFTEST=0
STAMP_ONLY=0
CONFORMANCE=""
CONF_ONLY=0
PYTHON=${PYTHON:-python3}

usage() {
    cat <<'USAGE'
用法：sh scripts/release_verify.sh --base <url> --expect-commit <sha> [选项]

  --base <url>           线上地址（如 https://hiveteam.quye.com）
  --expect-commit <sha>  期望上线的 commit（完整或前 7+ 位均可）
  --tid <T-xxxx>         用来探 /api/card/<tid> 的已知卡号（默认 T-0001）
  --stamp-only           只核对构建戳与 /api/version（selftest 用）
  --conformance <t>      先跑互操作一致性套件（mcp|cli|all），失败即 FAIL
  --conformance-only     只跑一致性套件（纯离线，不需要 --base）
  --selftest             起本地静态站 + 故意旧版页面，验证闸门会红
  -h, --help             本帮助
USAGE
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --base) [ "$#" -ge 2 ] || { printf -- '--base 缺少取值\n' >&2; exit 2; }
                BASE="$2"; shift 2 ;;
        --base=*) BASE="${1#*=}"; shift ;;
        --expect-commit) [ "$#" -ge 2 ] || { printf -- '--expect-commit 缺少取值\n' >&2; exit 2; }
                EXPECT="$2"; shift 2 ;;
        --expect-commit=*) EXPECT="${1#*=}"; shift ;;
        --tid) [ "$#" -ge 2 ] || { printf -- '--tid 缺少取值\n' >&2; exit 2; }
                TID="$2"; shift 2 ;;
        --tid=*) TID="${1#*=}"; shift ;;
        --stamp-only) STAMP_ONLY=1; shift ;;
        --conformance) [ "$#" -ge 2 ] || { printf -- '--conformance 缺少取值\n' >&2; exit 2; }
                       CONFORMANCE="$2"; shift 2 ;;
        --conformance=*) CONFORMANCE="${1#*=}"; shift ;;
        --conformance-only) CONF_ONLY=1; shift ;;
        --selftest) SELFTEST=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数：%s\n\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

PASS=0
FAIL=0
SKIP=0

ok()  { PASS=$((PASS + 1)); printf '  PASS  %s\n' "$*"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL  %s\n' "$*"; }
skip() { SKIP=$((SKIP + 1)); printf '  SKIP  %s\n' "$*"; }

have_curl() { command -v curl >/dev/null 2>&1; }

# get <url> [curl 额外参数...]：打印 body；失败返回非零
get() {
    url="$1"; shift || true
    curl -sS -m 15 "$@" "${url}" 2>/dev/null
}

code_of() {
    url="$1"; shift || true
    out=$(curl -s -o /dev/null -m 15 -w '%{http_code}' "$@" "${url}" 2>/dev/null) || true
    [ -n "${out}" ] || out=000
    printf '%s' "${out}"
}

# sha_match <live> <expected>：互相前缀即视为同一 commit（短 sha vs 完整 sha）
sha_match() {
    live="$1"; want="$2"
    [ -n "${live}" ] && [ -n "${want}" ] || return 1
    [ "${live}" = "unknown" ] && return 1
    case "${want}" in
        "${live}"*) return 0 ;;
    esac
    case "${live}" in
        "${want}"*) return 0 ;;
    esac
    return 1
}

json_commit() {
    "${PYTHON}" -c 'import json,sys
try:
    data = json.load(sys.stdin)
except Exception:
    print(""); raise SystemExit(0)
print(str(data.get("commit") or ""))' 2>/dev/null
}

page_stamp() {
    # 从 /dashboard 的 HTML 里取 meta content（commit/contract）；
    # 纯静态站没有 /dashboard 路由时退回 /dashboard.html（selftest 就是这种站）。
    html=$(get "$1/dashboard" -H "Accept: text/html")
    stamp=$(printf '%s' "${html}" | sed -n 's/.*<meta[^>]*name="hiveteam-build"[^>]*content="\([^"]*\)".*/\1/p' | head -n 1)
    if [ -z "${stamp}" ]; then
        html=$(get "$1/dashboard.html" -H "Accept: text/html")
        stamp=$(printf '%s' "${html}" | sed -n 's/.*<meta[^>]*name="hiveteam-build"[^>]*content="\([^"]*\)".*/\1/p' | head -n 1)
    fi
    printf '%s' "${stamp}"
}

check_stamp() {
    stamp=$(page_stamp "${BASE}")
    if [ -z "${stamp}" ]; then
        bad "页面缺构建戳 meta[name=hiveteam-build]（${BASE}/dashboard）"
        return 1
    fi
    page_commit=${stamp%%/*}
    page_contract=${stamp#*/}
    printf '        页面构建戳：%s（契约 %s）\n' "${page_commit}" "${page_contract}"

    version=$(get "${BASE}/api/version" -H "Accept: application/json")
    api_commit=$(printf '%s' "${version}" | json_commit)
    api_contract=$(printf '%s' "${version}" | "${PYTHON}" -c 'import json,sys
try:
    print(str((json.load(sys.stdin) or {}).get("contract_version") or ""))
except Exception:
    print("")' 2>/dev/null)
    printf '        /api/version：%s（契约 %s）\n' "${api_commit:-<空>}" "${api_contract:-<空>}"

    if [ "${page_commit}" = "unknown" ] || [ -z "${page_commit}" ]; then
        bad "页面构建戳是 unknown —— 不默认绿灯（先跑 scripts/stamp_build.py 再发布）"
        return 1
    fi
    if [ "${api_commit}" = "unknown" ] || [ -z "${api_commit}" ]; then
        bad "/api/version 的 commit 是 unknown —— 不默认绿灯"
        return 1
    fi
    if ! sha_match "${api_commit}" "${page_commit}"; then
        bad "页面与 API 不是同一版：页面 ${page_commit}，API ${api_commit}"
        return 1
    fi
    if [ -n "${EXPECT}" ] && ! sha_match "${page_commit}" "${EXPECT}"; then
        bad "线上 commit 与期望不一致：线上 ${page_commit}，期望 ${EXPECT}"
        return 1
    fi
    ok "构建戳一致：线上 ${page_commit}（期望 ${EXPECT:-未指定}）"
}

check_live_extras() {
    c=$(code_of "${BASE}/api/healthz")
    [ "${c}" = "200" ] && ok "/api/healthz = 200" || bad "/api/healthz = ${c}（期望 200）"

    c=$(code_of "${BASE}/" -H "Accept: text/html")
    case "${c}" in
        301|302|307|308) ok "根域 http→https 跳转（${c}）" ;;
        200) bad "根域返回 200 —— 302 跳转被页面抢走了" ;;
        *) bad "根域返回 ${c}（期望 301/302/307/308）" ;;
    esac

    body=$(get "${BASE}/" -H "Accept: application/nostr+json")
    c=$(code_of "${BASE}/" -H "Accept: application/nostr+json")
    if [ "${c}" != "200" ]; then
        bad "NIP-11 请求返回 ${c}（期望 200，不能被 302 抢走）"
    elif printf '%s' "${body}" | "${PYTHON}" -c 'import json,sys
try:
    data = json.load(sys.stdin)
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if isinstance(data, dict) and data.get("name") else 1)' 2>/dev/null; then
        ok "NIP-11 文档可解析（含 name）"
    else
        bad "NIP-11 响应不是带 name 的 JSON"
    fi

    c=$(code_of "${BASE}/zh-stack.html")
    [ "${c}" = "200" ] && ok "/zh-stack.html = 200" || bad "/zh-stack.html = ${c}（期望 200）"

    c=$(code_of "${BASE}/api/card/${TID}")
    [ "${c}" = "200" ] && ok "/api/card/${TID} = 200" || bad "/api/card/${TID} = ${c}（期望 200）"
}

check_conformance() {
    target="$1"
    [ -n "${target}" ] || target=mcp
    conf_report=$(mktemp "${TMPDIR:-/tmp}/conf-report.XXXXXX") || return 1
    conf_log="${conf_report}.log"
    printf '        一致性套件：target=%s（离线，报告 %s）\n' "${target}" "${conf_report}"
    "${PYTHON}" scripts/conformance.py --target "${target}" --report "${conf_report}" \
        > "${conf_log}" 2>&1
    conf_rc=$?
    tail -n 12 "${conf_log}"
    if [ "${conf_rc}" -eq 0 ]; then
        ok "conformance ${target}：全部用例通过"
        return 0
    fi
    bad "conformance ${target}：有用例失败（报告 ${conf_report}，hint 见报告与 docs/G3一致性报告-v0.md）"
    return 1
}

run_checks() {
    if [ "${CONF_ONLY}" -eq 1 ] || [ -n "${CONFORMANCE}" ]; then
        printf '\n[release_verify] ---- 互操作一致性（G3-T05）----\n'
        check_conformance "${CONFORMANCE:-mcp}" || true
    fi
    [ "${CONF_ONLY}" -eq 1 ] && return 0
    printf '\n[release_verify] base=%s expect=%s tid=%s\n' "${BASE}" "${EXPECT:-<未指定>}" "${TID}"
    check_stamp || true
    [ "${STAMP_ONLY}" -eq 1 ] && return 0
    check_live_extras
    return 0
}

# ---------------------------------------------------------------- selftest --
selftest() {
    have_curl || { printf '[release_verify] 需要 curl 才能自检\n' >&2; exit 2; }
    have_py=$("${PYTHON}" -c 'print(1)' 2>/dev/null) || { printf '[release_verify] 需要 python3\n' >&2; exit 2; }

    WORK=$(mktemp -d "${TMPDIR:-/tmp}/release-verify.XXXXXX") || exit 2
    trap 'rm -rf "${WORK}"; [ -n "${SRV_PID:-}" ] && kill "${SRV_PID}" 2>/dev/null' EXIT INT TERM
    SITE="${WORK}/site"
    mkdir -p "${SITE}/api"
    OLD_COMMIT=aaaaaaaaaaaa
    NEW_COMMIT=bbbbbbbbbbbb
    cat > "${SITE}/dashboard.html" <<HTML
<!doctype html><html><head>
<meta name="hiveteam-build" content="${OLD_COMMIT}/hive.v0">
</head><body>old build</body></html>
HTML
    cat > "${SITE}/api/version" <<JSON
{"commit":"${OLD_COMMIT}","contract_version":"hive.v0","build_time":"2026-12-01T00:00:00Z","api_version":"1"}
JSON

    PORT_FILE="${WORK}/port"
    "${PYTHON}" -c 'import functools, http.server, socketserver, sys
class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass
handler = functools.partial(Quiet, directory=sys.argv[1])
server = socketserver.TCPServer(("127.0.0.1", 0), handler)
open(sys.argv[2], "w").write(str(server.server_address[1]))
server.serve_forever()' "${SITE}" "${PORT_FILE}" &
    SRV_PID=$!

    i=0
    while [ ! -s "${PORT_FILE}" ] && [ "${i}" -lt 100 ]; do
        sleep 0.1; i=$((i + 1))
    done
    [ -s "${PORT_FILE}" ] || { printf '[release_verify] selftest 静态站没起来\n' >&2; exit 2; }
    PORT=$(cat "${PORT_FILE}")
    LOCAL="http://127.0.0.1:${PORT}"

    printf '\n[release_verify] selftest 1/2：故意旧版页面 vs 期望 %s —— 必须非零\n' "${NEW_COMMIT}"
    OUT=$(sh "$0" --base "${LOCAL}" --expect-commit "${NEW_COMMIT}" --stamp-only 2>&1)
    RC=$?
    printf '%s\n' "${OUT}"
    if [ "${RC}" -eq 0 ]; then
        printf '  FAIL  selftest：旧版页面被放行了（闸门无效）\n' >&2
        exit 1
    fi
    case "${OUT}" in
        *"${NEW_COMMIT}"*) : ;;
        *) printf '  FAIL  selftest：报错里没有期望 commit %s\n' "${NEW_COMMIT}" >&2; exit 1 ;;
    esac
    case "${OUT}" in
        *"${OLD_COMMIT}"*) : ;;
        *) printf '  FAIL  selftest：报错里没有线上 commit %s\n' "${OLD_COMMIT}" >&2; exit 1 ;;
    esac
    printf '  PASS  selftest：旧版被拦下，且两边 sha 都打印了\n'

    printf '\n[release_verify] selftest 2/2：期望与页面一致 —— 必须零\n'
    OUT2=$(sh "$0" --base "${LOCAL}" --expect-commit "${OLD_COMMIT}" --stamp-only 2>&1)
    RC2=$?
    printf '%s\n' "${OUT2}"
    if [ "${RC2}" -ne 0 ]; then
        printf '  FAIL  selftest：版本一致却报红（假红）\n' >&2
        exit 1
    fi
    printf '  PASS  selftest：一致时零退出\n'
    printf '\n[release_verify] selftest 全过：闸门既会红也会绿\n'
    return 0
}

if [ "${SELFTEST}" -eq 1 ]; then
    have_curl || { printf '[release_verify] selftest 需要 curl\n' >&2; exit 2; }
    selftest
    exit $?
fi

if [ "${CONF_ONLY}" -eq 0 ]; then
    [ -n "${BASE}" ] || { printf '缺少 --base <url>（或 --selftest / --conformance-only）\n\n' >&2; usage >&2; exit 2; }
    have_curl || { printf '[release_verify] 需要 curl\n' >&2; exit 2; }
fi
command -v "${PYTHON}" >/dev/null 2>&1 || { printf '[release_verify] 需要 python3（PYTHON=...）\n' >&2; exit 2; }

run_checks

printf '\n[release_verify] ---- 汇总 ----\n'
printf '[release_verify] PASS=%s  SKIP=%s  FAIL=%s\n' "${PASS}" "${SKIP}" "${FAIL}"
[ "${FAIL}" -eq 0 ] || exit 1
exit 0