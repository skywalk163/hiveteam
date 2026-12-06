#!/bin/sh
# D1 共用工具：定位 Buzz 源码、跨平台探测账户与文件属性、以源码属主身份构建、准备证据目录。
# 只用 POSIX sh（FreeBSD /bin/sh 与 Linux dash 均可跑），不依赖 bash。
#
# 可移植性契约（T-0653，设计见 docs/d1d3-环境欠账.md §4）：
#   D1_AS_OWNER=1|0        1=允许跨用户 sudo 构建（默认）；0=一律以当前用户构建，源码不可写时走影子副本
#   D1_OWNER=auto|<用户>    显式指定源码属主，跳过探测
#   D1_STAT_STYLE=auto|gnu|bsd   stat 方言；auto 先 GNU（-c）再 BSD（-f）
#   D1_PODMAN=auto|sudo|none    relay 容器 IP 的探测方式；none = 不做探测
#   D1_RELAY_CONTAINER_IP=<ip>  直给容器 IP，跳过 podman/docker
#   D1_SHADOW_ROOT=<dir>    影子副本根目录（默认 $HOME/.hive-d1-shadow）
#   D1_EX_ENV=78            环境缺失的退出码（与产物失败的 1 区分）
#
# 两个环境都成立：FreeBSD 15.1 + workbuddy；Linux 容器（无 workbuddy、podman 需 root）。

D1_SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
D1_REPO_ROOT=$(cd "$D1_SCRIPT_DIR/.." && pwd)
D1_EVIDENCE_DIR=${D1_EVIDENCE_DIR:-$D1_REPO_ROOT/.d1}

D1_RELAY_URL=${D1_RELAY_URL:-http://192.168.0.88:8443}
D1_RELAY_HOST_HEADER=${D1_RELAY_HOST_HEADER:-192.168.0.88:8443}
D1_RELAY_CONTAINER=${D1_RELAY_CONTAINER:-buzz-prod_relay_1}

D1_OS=$(uname -s 2>/dev/null || echo unknown)
D1_EX_ENV=${D1_EX_ENV:-78}
D1_SHADOW_ROOT=${D1_SHADOW_ROOT:-}

d1_log() { printf '[d1 %s] %s\n' "$(date '+%H:%M:%S')" "$*" >&2; }
d1_die() { d1_log "ERROR: $*"; exit 1; }
# 环境缺失（账户/容器/relay 链路不存在），不是产物缺陷：退出 78，让验收能区分。
d1_env_die() { d1_log "ENV: $*"; exit "$D1_EX_ENV"; }

d1_has() { command -v "$1" >/dev/null 2>&1; }

# Buzz 源码目录：BUZZ_SRC / D1_BUZZ_SRC → 当前用户 ~/buzz → D1_BUZZ_FALLBACK → /home/workbuddy/buzz。
d1_buzz_src() {
    if [ -n "${BUZZ_SRC:-}" ]; then
        printf '%s\n' "$BUZZ_SRC"
        return 0
    fi
    if [ -n "${D1_BUZZ_SRC:-}" ]; then
        printf '%s\n' "$D1_BUZZ_SRC"
        return 0
    fi
    if [ -d "$HOME/buzz" ]; then
        printf '%s\n' "$HOME/buzz"
        return 0
    fi
    if [ -n "${D1_BUZZ_FALLBACK:-}" ] && [ -d "$D1_BUZZ_FALLBACK" ]; then
        printf '%s\n' "$D1_BUZZ_FALLBACK"
        return 0
    fi
    if [ -d /home/workbuddy/buzz ]; then
        printf '%s\n' /home/workbuddy/buzz
        return 0
    fi
    return 1
}

d1_stat_style() {
    case ${D1_STAT_STYLE:-auto} in
        gnu|bsd) printf '%s\n' "$D1_STAT_STYLE" ;;
        *)
            case "$D1_OS" in
                FreeBSD) printf 'bsd\n' ;;
                *) printf 'gnu\n' ;;
            esac
            ;;
    esac
}

# 文件属主名：D1_OWNER 显式覆盖；否则按方言取，方言不符再互回退一次。
d1_owner_of() {
    if [ -n "${D1_OWNER:-}" ] && [ "${D1_OWNER}" != auto ]; then
        printf '%s\n' "$D1_OWNER"
        return 0
    fi
    _style=$(d1_stat_style)
    if [ "$_style" = gnu ]; then
        _owner=$(stat -c %U "$1" 2>/dev/null) || _owner=$(stat -f %Su "$1" 2>/dev/null)
    else
        _owner=$(stat -f %Su "$1" 2>/dev/null) || _owner=$(stat -c %U "$1" 2>/dev/null)
    fi
    [ -n "$_owner" ] || return 1
    printf '%s\n' "$_owner"
}

# 文件字节数（Linux 上 `stat -f %z` 是查文件系统，会吐出无关文本；ZFS 上 du 又因压缩低报）。
d1_file_size() {
    _style=$(d1_stat_style)
    if [ "$_style" = gnu ]; then
        _size=$(stat -c %s "$1" 2>/dev/null) || _size=$(stat -f %z "$1" 2>/dev/null)
    else
        _size=$(stat -f %z "$1" 2>/dev/null) || _size=$(stat -c %s "$1" 2>/dev/null)
    fi
    case "$_size" in
        ""|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$_size"
}

# SHA-256：Linux sha256sum / FreeBSD sha256 -q / 兜底 shasum -a 256。
d1_sha256() {
    if d1_has sha256sum; then
        sha256sum "$1" | cut -d' ' -f1
    elif d1_has sha256; then
        sha256 -q "$1"
    elif d1_has shasum; then
        shasum -a 256 "$1" | cut -d' ' -f1
    else
        return 1
    fi
}

# 用户 home：getent 优先（Linux），pw 次之（FreeBSD），最后 shell 展开。
d1_home_of() {
    _u=$1
    _h=$(getent passwd "$_u" 2>/dev/null | awk -F: '{print $6; exit}')
    [ -n "$_h" ] || _h=$(pw usershow -n "$_u" 2>/dev/null | awk -F: '{print $9; exit}')
    if [ -z "$_h" ]; then
        _h=$(eval "printf '%s' ~$_u" 2>/dev/null)
        case "$_h" in "~$_u"|"") _h="" ;; esac
    fi
    [ -n "$_h" ] || return 1
    printf '%s\n' "$_h"
}

d1_account_exists() {
    [ "$1" = "$(id -un 2>/dev/null)" ] && return 0
    getent passwd "$1" >/dev/null 2>&1 && return 0
    pw usershow -n "$1" >/dev/null 2>&1 && return 0
    return 1
}

d1_writable_dir() { [ -d "$1" ] && [ -w "$1" ]; }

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

# 以源码属主身份在指定目录执行剩余命令。
# 三个出口都显式：D1_AS_OWNER=0 / 属主就是自己 → 本用户直接跑；属主无账户 → 78 并给解法。
d1_as_owner() {
    _src=$1
    shift
    _me=$(id -un 2>/dev/null || echo "")
    if [ "${D1_AS_OWNER:-1}" = 0 ]; then
        ( cd "$_src" && "$@" )
        return $?
    fi
    d1_owner_of "$_src" >/dev/null 2>&1 || d1_env_die "无法探测 $_src 的属主：设 D1_OWNER=<用户> 或 D1_AS_OWNER=0"
    _owner=$(d1_owner_of "$_src")
    if [ "$_owner" = "$_me" ]; then
        ( cd "$_src" && "$@" )
        return $?
    fi
    d1_account_exists "$_owner" \
        || d1_env_die "源码属主 $_owner 在本机（$D1_OS）无账户：设 D1_AS_OWNER=0 以当前用户 + 影子副本构建"
    d1_has sudo || d1_env_die "需要 sudo -n -u $_owner 但本机没有 sudo：设 D1_AS_OWNER=0"
    _home=$(d1_home_of "$_owner" 2>/dev/null) || _home=""
    [ -n "$_home" ] || _home="$_src"
    _cargo_env=$(d1_cargo_env_pairs)
    d1_log "as $_owner: $* (cwd=$_src)"
    # shellcheck disable=SC2086  # 需要按换行拆分 KEY=VALUE
    sudo -n -u "$_owner" env HOME="$_home" \
        PATH=/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin \
        $_cargo_env \
        sh -c 'cd "$1" || exit 1; shift; exec "$@"' sh "$_src" "$@"
}

# 影子副本：源码目录不可写（容器里没有属主账户）时，从 git 归档一份可写副本，不动原仓。
d1_shadow_src() {
    _src=$1
    if [ -n "${2:-}" ]; then
        _dest=$2
    elif [ -n "${D1_SHADOW_ROOT:-}" ]; then
        _dest="$D1_SHADOW_ROOT/$(basename "$_src")"
    else
        # 默认落在当前用户的临时目录：跨用户场景下不能用 $HOME（属主写不进去）。
        _dest="${TMPDIR:-/tmp}/d1-shadow-$(id -un)/$(basename "$_src")"
    fi
    if [ -f "$_dest/Cargo.toml" ] || [ -f "$_dest/web/package.json" ]; then
        printf '%s\n' "$_dest"
        return 0
    fi
    rm -rf "$_dest"
    mkdir -p "$_dest" || d1_env_die "无法创建影子目录 $_dest"
    _rev=$(git -C "$_src" -c safe.directory="$_src" rev-parse HEAD 2>/dev/null) \
        || d1_env_die "无法读取 $_src 的 git 版本（影子副本需要 .git）"
    d1_log "影子副本：$_src@$_rev -> $_dest"
    git -C "$_src" -c safe.directory="$_src" archive "$_rev" | tar -x -C "$_dest" \
        || d1_env_die "git archive 解包失败：$_src -> $_dest"
    printf '%s\n' "$_dest"
}

# 构建根目录：跨用户模式下就是源码本身；本用户模式且源码不可写时自动退到影子副本。
d1_build_root() {
    _src=$1
    if [ "${D1_AS_OWNER:-1}" = 0 ] && ! d1_writable_dir "$_src"; then
        d1_shadow_src "$_src" "${D1_SHADOW_SRC:-}"
        return $?
    fi
    printf '%s\n' "$_src"
}

# .d1/ 是证据目录，不入库。本系列卡只允许改 scripts/ 与 docs/，
# 因此不改根 .gitignore，而是写 git-common-dir 的 info/exclude（同为本地忽略、不进 git）。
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

# relay 容器 IP：D1_RELAY_CONTAINER_IP 直给 > 本用户 podman/docker（rootless）> sudo podman。
# D1_PODMAN=none 时明确返回 1，调用方据此报"环境缺失"。
d1_relay_container_ip() {
    if [ -n "${D1_RELAY_CONTAINER_IP:-}" ]; then
        printf '%s\n' "$D1_RELAY_CONTAINER_IP"
        return 0
    fi
    [ "${D1_PODMAN:-auto}" = none ] && return 1
    _fmt='{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}'
    _ip=""
    if [ "${D1_PODMAN:-auto}" != sudo ]; then
        if d1_has podman; then
            _ip=$(podman inspect -f "$_fmt" "$D1_RELAY_CONTAINER" 2>/dev/null) || _ip=""
        fi
        if [ -z "$_ip" ] && d1_has docker; then
            _ip=$(docker inspect -f "$_fmt" "$D1_RELAY_CONTAINER" 2>/dev/null) || _ip=""
        fi
    fi
    if [ -z "$_ip" ] && d1_has sudo && d1_has podman; then
        _ip=$(sudo -n podman inspect -f "$_fmt" "$D1_RELAY_CONTAINER" 2>/dev/null) || _ip=""
    fi
    [ -n "$_ip" ] || return 1
    printf '%s\n' "$_ip"
}
