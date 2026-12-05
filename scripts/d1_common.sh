#!/bin/sh
# D1 共用工具：定位 Buzz 源码、以源码属主身份构建、准备证据目录。
# 只用 POSIX sh（FreeBSD /bin/sh 可直接跑），不依赖 bash。

D1_SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
D1_REPO_ROOT=$(cd "$D1_SCRIPT_DIR/.." && pwd)
D1_EVIDENCE_DIR=${D1_EVIDENCE_DIR:-$D1_REPO_ROOT/.d1}

D1_RELAY_URL=${D1_RELAY_URL:-http://192.168.0.88:8443}
D1_RELAY_HOST_HEADER=${D1_RELAY_HOST_HEADER:-192.168.0.88:8443}
D1_RELAY_CONTAINER=${D1_RELAY_CONTAINER:-buzz-prod_relay_1}

d1_log() { printf '[d1 %s] %s\n' "$(date '+%H:%M:%S')" "$*" >&2; }
d1_die() { d1_log "ERROR: $*"; exit 1; }

# Buzz 源码目录：优先 BUZZ_SRC，其次当前用户 ~/buzz，最后 fb98 上 relay 属主 workbuddy 的 ~/buzz。
d1_buzz_src() {
    if [ -n "${BUZZ_SRC:-}" ]; then
        printf '%s\n' "$BUZZ_SRC"
        return 0
    fi
    if [ -d "$HOME/buzz" ]; then
        printf '%s\n' "$HOME/buzz"
        return 0
    fi
    if [ -d /home/workbuddy/buzz ]; then
        printf '%s\n' /home/workbuddy/buzz
        return 0
    fi
    return 1
}

d1_owner_of() { stat -f %Su "$1"; }

d1_home_of() { pw usershow -n "$1" 2>/dev/null | awk -F: '{print $9; exit}'; }

# 这些 CARGO_* 变量用于跨用户透传（源码属主 ≠ 当前用户时 sudo 会清空环境）。
d1_cargo_env_pairs() {
    for _v in CARGO_NET_GIT_FETCH_WITH_CLI CARGO_REGISTRIES_CRATES_IO_PROTOCOL \
              CARGO_REGISTRIES_CRATES_IO_INDEX CARGO_NET_RETRY CARGO_HTTP_TIMEOUT; do
        eval "_val=\${$_v:-}"
        if [ -n "$_val" ]; then
            printf '%s=%s\n' "$_v" "$_val"
        fi
    done
}

# 以源码属主身份在指定目录执行剩余命令。fb98 上 ~/buzz 属于 workbuddy，
# 而 hive agent 以 skywalk 运行；跨用户写 node_modules/target 需要 sudo -n。
d1_as_owner() {
    _src=$1
    shift
    _owner=$(d1_owner_of "$_src")
    if [ "$_owner" = "$(id -un)" ]; then
        ( cd "$_src" && "$@" )
        return $?
    fi
    _home=$(d1_home_of "$_owner")
    [ -n "$_home" ] || _home="$_src"
    _cargo_env=$(d1_cargo_env_pairs)
    d1_log "as $_owner: $* (cwd=$_src)"
    # shellcheck disable=SC2086  # 需要按换行拆分 KEY=VALUE
    sudo -n -u "$_owner" env HOME="$_home" \
        PATH=/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin \
        $_cargo_env \
        sh -c 'cd "$1" || exit 1; shift; exec "$@"' sh "$_src" "$@"
}

# .d1/ 是证据目录，不入库。本卡允许改的路径只有 scripts/ 与 docs/，
# 因此不改根 .gitignore，而是写 .git/info/exclude（同为本地忽略、不进 git）。
d1_evidence_init() {
    mkdir -p "$D1_EVIDENCE_DIR" || d1_die "无法创建 $D1_EVIDENCE_DIR"
    # worktree 里 --git-dir 指向 worktrees/<name>，而 git 只读 *common* dir 的
    # info/exclude，所以这里用 --git-common-dir。
    _gitdir=$(git -C "$D1_REPO_ROOT" rev-parse --git-common-dir 2>/dev/null) || return 0
    case "$_gitdir" in
        /*) ;;
        *) _gitdir="$D1_REPO_ROOT/$_gitdir" ;;
    esac
    _exclude="$_gitdir/info/exclude"
    mkdir -p "$(dirname "$_exclude")" 2>/dev/null || true
    if [ -f "$_exclude" ]; then
        grep -qxF '.d1/' "$_exclude" 2>/dev/null || printf '.d1/\n' >> "$_exclude"
    else
        printf '.d1/\n' > "$_exclude"
    fi
}

d1_http_code() { curl -s -m 5 -o /dev/null -w '%{http_code}' "$1" 2>/dev/null || echo 000; }

d1_relay_direct_ok() { [ "$(d1_http_code "$D1_RELAY_URL/health")" = 200 ]; }

d1_relay_container_ip() {
    sudo -n podman inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' \
        "$D1_RELAY_CONTAINER" 2>/dev/null
}
