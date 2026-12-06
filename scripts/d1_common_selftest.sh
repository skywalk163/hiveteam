#!/bin/sh
# T-0653：d1_common.sh 的可移植性自检（离线、秒级、不改任何东西）。
#
# 做法：用 PATH 前置的假 stat / getent / pw 模拟"GNU 工具链 + 没有 pw 的 Linux 容器"，
# 逐条验证 d1_common.sh 的方言分派、账户校验、影子副本、relay 探测与 78 退出码。
# 这不替代在真 Linux 容器上跑 d1d3_accept.sh，但能在 FreeBSD 上把 Linux 分支跑通。
#
# 用法：sh scripts/d1_common_selftest.sh
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
. "$ROOT/scripts/d1_common.sh"

TMP=$(mktemp -d "${TMPDIR:-/tmp}/d1port.XXXXXX")
trap 'rm -rf "$TMP"' EXIT INT TERM HUP
PASS=0
FAIL=0

ok() { PASS=$((PASS + 1)); printf '[selftest] ok   %s\n' "$*"; }
no() { FAIL=$((FAIL + 1)); printf '[selftest] FAIL %s（期望 %s，实际 %s）\n' "$1" "$2" "$3"; }
check_eq() { if [ "$2" = "$3" ]; then ok "$1"; else no "$1" "$2" "$3"; fi; }

# ---- 假工具链：GNU stat / getent 可用、pw 不可用 ---------------------------- #
mkdir -p "$TMP/gnubin"
cat > "$TMP/gnubin/stat" <<'SH'
#!/bin/sh
# 模拟 GNU coreutils stat：只支持 -c FORMAT
case "$1" in
  -c)
    fmt=$2
    shift 2
    case "$fmt" in
      %U) exec /usr/bin/stat -f %Su "$@" ;;
      %s) exec /usr/bin/stat -f %z "$@" ;;
      %a) exec /usr/bin/stat -f %Lp "$@" ;;
      *) echo "shim stat: unsupported $fmt" >&2; exit 1 ;;
    esac
    ;;
  *) echo "shim stat: only -c is supported" >&2; exit 1 ;;
esac
SH
cat > "$TMP/gnubin/getent" <<'SH'
#!/bin/sh
# 模拟 Linux getent passwd <user>：name:x:uid:gid:gecos:home:shell
[ "${1:-}" = passwd ] || exit 2
/usr/sbin/pw usershow -n "$2" 2>/dev/null | awk -F: '{print $1":x:"$3":"$4":"$8":"$9":"$10; exit}'
SH
cat > "$TMP/gnubin/pw" <<'SH'
#!/bin/sh
echo "shim pw: not found" >&2
exit 1
SH
chmod +x "$TMP/gnubin/stat" "$TMP/gnubin/getent" "$TMP/gnubin/pw"

SRC=/home/workbuddy/buzz
[ -d "$SRC" ] || SRC=$HOME

# 1) BSD 方言（本机真实环境）
if [ "$D1_OS" = FreeBSD ]; then
    check_eq "d1_owner_of(bsd)" "$(d1_owner_of "$SRC")" "$(stat -f %Su "$SRC")"
fi

# 2) GNU 方言（PATH 前置 shim）：方言自动分派后仍能取对属主
_owner_gnu=$(PATH="$TMP/gnubin:$PATH" D1_STAT_STYLE=auto sh -c ". '$ROOT/scripts/d1_common.sh'; d1_owner_of '$SRC'")
_owner_real=$(stat -f %Su "$SRC" 2>/dev/null || stat -c %U "$SRC")
check_eq "d1_owner_of(gnu shim)" "$_owner_gnu" "$_owner_real"

# 3) 文件大小：两种方言必须一致
printf '%0.sx' $(seq 1 1234) > "$TMP/blob"
_size_bsd=$( ( D1_STAT_STYLE=bsd; export D1_STAT_STYLE; d1_file_size "$TMP/blob" ) )
_size_gnu=$(PATH="$TMP/gnubin:$PATH" D1_STAT_STYLE=gnu sh -c ". '$ROOT/scripts/d1_common.sh'; d1_file_size '$TMP/blob'")
_size_auto=$(PATH="$TMP/gnubin:$PATH" D1_STAT_STYLE=auto sh -c ". '$ROOT/scripts/d1_common.sh'; d1_file_size '$TMP/blob'")
check_eq "d1_file_size(bsd)" "$_size_bsd" "1234"
check_eq "d1_file_size(gnu)" "$_size_gnu" "1234"
check_eq "d1_file_size(auto+gnu)" "$_size_auto" "1234"

# 4) home 探测：getent 优先；只有 pw（FreeBSD）时也要能取到
if d1_account_exists "$_owner_real"; then
    _home_real=$(d1_home_of "$_owner_real")
    _home_gnu=$(PATH="$TMP/gnubin:$PATH" sh -c ". '$ROOT/scripts/d1_common.sh'; d1_home_of '$_owner_real'")
    check_eq "d1_home_of(pw)" "$_home_real" "$(pw usershow -n "$_owner_real" | awk -F: '{print $9}')"
    check_eq "d1_home_of(getent shim)" "$_home_gnu" "$_home_real"
fi

# 5) D1_AS_OWNER=0：哪怕属主是别人，也以当前用户执行
_me=$(id -un)
_as_me=$( ( D1_AS_OWNER=0; export D1_AS_OWNER; d1_as_owner "$SRC" sh -c 'id -un' ) )
check_eq "d1_as_owner(AS_OWNER=0) 用当前用户" "$_as_me" "$_me"

# 6) 属主无账户 → 78（环境缺失），不是 1；且必须死在子 shell 里，别带走自检
rc=0
( D1_OWNER=no-such-user; export D1_OWNER; d1_as_owner "$SRC" true ) >/dev/null 2>"$TMP/env.err" || rc=$?
check_eq "d1_as_owner(无账户) 退出码" "$rc" "78"
if grep -q "ENV:" "$TMP/env.err"; then ok "无账户时报 ENV: 并给出 D1_AS_OWNER=0 解法"; else no "无账户提示" "ENV:" "$(cat "$TMP/env.err")"; fi

# 7) relay 容器 IP：直给优先，D1_PODMAN=none 明确失败
_ip=$( ( D1_RELAY_CONTAINER_IP=10.9.8.7; export D1_RELAY_CONTAINER_IP; d1_relay_container_ip ) )
check_eq "d1_relay_container_ip(直给)" "$_ip" "10.9.8.7"
rc=0
( D1_PODMAN=none; export D1_PODMAN; d1_relay_container_ip ) >/dev/null 2>&1 || rc=$?
check_eq "d1_relay_container_ip(PODMAN=none) 退出码" "$rc" "1"

# 8) 影子副本：不复制 .git，落到可写目录，且能当构建根
mkdir -p "$TMP/src"
( cd "$TMP/src" \
  && git init -q . \
  && printf 'hello\n' > a.txt \
  && git add a.txt \
  && git -c user.email=t@t -c user.name=t commit -qm init ) >/dev/null 2>&1
_shadow=$( ( D1_SHADOW_ROOT="$TMP/shadow"; export D1_SHADOW_ROOT; d1_shadow_src "$TMP/src" ) 2>/dev/null )
if [ -f "$_shadow/a.txt" ] && [ ! -d "$_shadow/.git" ]; then
    ok "d1_shadow_src 生成可写副本且不带 .git"
else
    no "d1_shadow_src" "a.txt 且无 .git" "$_shadow"
fi
_root=$( ( D1_AS_OWNER=0; D1_SHADOW_ROOT="$TMP/shadow"; export D1_AS_OWNER D1_SHADOW_ROOT; d1_build_root "$TMP/src" ) )
check_eq "d1_build_root(AS_OWNER=0, 可写) 用源码本身" "$_root" "$TMP/src"

# 9) 单调"不可写"判定 → 自动影子副本（用小仓库替身，避免整仓归档）
_root_ro=$(D1_AS_OWNER=0 D1_SHADOW_ROOT="$TMP/shadow2" sh -c "
  . '$ROOT/scripts/d1_common.sh'
  d1_writable_dir() { return 1; }
  d1_build_root '$TMP/src'
" 2>/dev/null || true)
case "$_root_ro" in
    "$TMP/shadow2/src") ok "d1_build_root(不可写) 退到影子副本" ;;
    *) no "d1_build_root(不可写)" "$TMP/shadow2/src" "$_root_ro" ;;
esac

printf '[selftest] 通过 %d，失败 %d\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
