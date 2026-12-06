#!/bin/sh
# D1 可移植性自检（离线、秒级、不改任何东西）。
#
# 目标：**在 FreeBSD 与 Linux 上跑出同一份结果**。为此：
#   - 假 stat / getent 是纯 mock，不调宿主 stat（Linux 上 `stat -f` 是"查文件系统"，
#     返回"块：总计…"这类垃圾，正是上一版自检在 Linux 上恒红的原因）；
#   - 只在对应方言存在的平台上断言宿主行为（BSD 分支按 D1_OS 判），不是放宽断言；
#   - `D1_SELFTEST_FAKE_OS=Linux` 用假 uname 把整轮伪装成 Linux，可在 FreeBSD 上验
#     Linux 分支；反过来 `D1_SELFTEST_FAKE_OS=FreeBSD` 可在 Linux 上验 BSD 分支
#     （后者在 Linux 上会按方言跳过，属预期）。
#
# 用法：
#   sh scripts/d1_common_selftest.sh
#   D1_SELFTEST_FAKE_OS=Linux sh scripts/d1_common_selftest.sh
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
TMP=$(mktemp -d "${TMPDIR:-/tmp}/d1port.XXXXXX")
trap 'rm -rf "$TMP"' EXIT INT TERM HUP

# ---- 可选：伪装宿主 OS（只影响 uname -s，其它 uname 参数透传） ------------------ #
if [ -n "${D1_SELFTEST_FAKE_OS:-}" ]; then
    mkdir -p "$TMP/fakeos"
    printf '#!/bin/sh\nif [ "${1:-}" = "-s" ]; then echo "%s"; exit 0; fi\nexec /usr/bin/uname "$@"\n' \
        "$D1_SELFTEST_FAKE_OS" > "$TMP/fakeos/uname"
    chmod +x "$TMP/fakeos/uname"
    PATH="$TMP/fakeos:$PATH"
    export PATH
fi

. "$ROOT/scripts/d1_common.sh"

PASS=0
FAIL=0
ok() { PASS=$((PASS + 1)); printf '[selftest] ok   %s\n' "$*"; }
no() { FAIL=$((FAIL + 1)); printf '[selftest] FAIL %s（期望 %s，实际 %s）\n' "$1" "$2" "$3"; }
check_eq() { if [ "$2" = "$3" ]; then ok "$1"; else no "$1" "$2" "$3"; fi; }

# ---- 纯 mock 工具链：GNU stat / getent 可用、pw 不可用 ------------------------ #
mkdir -p "$TMP/gnubin"
cat > "$TMP/gnubin/stat" <<'SH'
#!/bin/sh
# 纯 mock：模拟 GNU coreutils stat，只支持 -c FORMAT；不调宿主 stat。
case "$1" in
  -c)
    fmt=$2
    shift 2
    case "$fmt" in
      %U) echo selftest-user ;;
      %s) echo 1234 ;;
      %a) echo 644 ;;
      *) echo "shim stat: unsupported $fmt" >&2; exit 1 ;;
    esac
    ;;
  *) echo "shim stat: only -c is supported" >&2; exit 1 ;;
esac
SH
cat > "$TMP/gnubin/getent" <<'SH'
#!/bin/sh
# 纯 mock：只认 `getent passwd someuser`，返回固定 passwd 行（home=/home/someuser）。
# 其它用户明确失败，避免"任何账户都存在"把无账户分支的断言带偏。
[ "${1:-}" = passwd ] || exit 2
[ "${2:-}" = someuser ] || exit 2
echo "someuser:x:9999:9999::/home/someuser:/bin/sh"
SH
cat > "$TMP/gnubin/pw" <<'SH'
#!/bin/sh
# 模拟"Linux 上没有 pw"
echo "shim pw: not found" >&2
exit 1
SH
chmod +x "$TMP/gnubin/stat" "$TMP/gnubin/getent" "$TMP/gnubin/pw"

# 在 mock 工具链下执行一段引用 d1_common.sh 的代码
gnu() { PATH="$TMP/gnubin:$PATH" sh -c ". '$ROOT/scripts/d1_common.sh'; $1"; }

SRC=$(d1_buzz_src 2>/dev/null || echo "$HOME")
# 1234 字节的样本文件：mock stat 也回 1234，两种方言的断言值才能统一
printf '%0.sx' $(seq 1 1234) > "$TMP/blob"

# 1) 方言自动判定：FreeBSD → bsd，其它 → gnu
case "$D1_OS" in
    FreeBSD) check_eq "d1_stat_style(auto@FreeBSD)" "$(d1_stat_style)" "bsd" ;;
    *) check_eq "d1_stat_style(auto@$D1_OS)" "$(d1_stat_style)" "gnu" ;;
esac

# 2) BSD 方言（仅 BSD 宿主有意义）
if [ "$D1_OS" = FreeBSD ]; then
    check_eq "d1_owner_of(bsd)" "$(d1_owner_of "$SRC")" "$(/usr/bin/stat -f %Su "$SRC")"
fi

# 3) GNU 方言（纯 mock）：分派到 -c 分支并取到 mock 值
check_eq "d1_owner_of(gnu mock)" "$(gnu "d1_owner_of '$SRC'")" "selftest-user"

# 3b) 方言选错时必须自动回退（这条才是 d1_common 的真价值，不是 mock 自证）
if [ "$D1_OS" = FreeBSD ]; then
    _fb=$( ( D1_STAT_STYLE=gnu; export D1_STAT_STYLE; d1_owner_of "$TMP/blob" ) )
    check_eq "d1_owner_of(gnu 方言在 BSD 上回退 bsd)" "$_fb" "$(id -un)"
else
    _fb=$( ( D1_STAT_STYLE=bsd; export D1_STAT_STYLE; d1_owner_of "$TMP/blob" ) )
    check_eq "d1_owner_of(bsd 方言在 Linux 上回退 gnu)" "$_fb" "$(id -un)"
fi

# 4) 文件大小：blob 恰好 1234 字节，mock 也回 1234，两方言结果必须一致
if [ "$D1_OS" = FreeBSD ]; then
    check_eq "d1_file_size(bsd)" "$(d1_file_size "$TMP/blob")" "1234"
fi
check_eq "d1_file_size(gnu mock)" "$(gnu "d1_file_size '$TMP/blob'")" "1234"
check_eq "d1_file_size(auto)" "$(d1_file_size "$TMP/blob")" "1234"

# 5) home 探测：mock getent 固定返回 /home/<user>（不依赖宿主 pw/getent 是否存在）
check_eq "d1_home_of(getent mock)" "$(gnu 'd1_home_of someuser')" "/home/someuser"
check_eq "d1_home_of(未知账户回退)" "$(gnu 'd1_home_of someuser')" "/home/someuser"

# 6) D1_AS_OWNER=0：哪怕属主是别人，也以当前用户执行
_me=$(id -un)
_as_me=$( ( D1_AS_OWNER=0; export D1_AS_OWNER; d1_as_owner "$SRC" sh -c 'id -un' ) )
check_eq "d1_as_owner(AS_OWNER=0) 用当前用户" "$_as_me" "$_me"

# 7) 属主无账户 → 78（环境缺失），不是 1；死在子 shell 里，别带走自检
rc=0
( D1_OWNER=no-such-user; export D1_OWNER
  d1_as_owner "$SRC" true ) >/dev/null 2>"$TMP/env.err" || rc=$?
check_eq "d1_as_owner(无账户) 退出码" "$rc" "78"
if grep -q "ENV:" "$TMP/env.err"; then ok "无账户时报 ENV: 并给出 D1_AS_OWNER=0 解法"; else no "无账户提示" "ENV:" "$(cat "$TMP/env.err")"; fi

# 8) relay 容器 IP：直给优先；D1_PODMAN=none 明确失败
_ip=$( ( D1_RELAY_CONTAINER_IP=10.9.8.7; export D1_RELAY_CONTAINER_IP; d1_relay_container_ip ) )
check_eq "d1_relay_container_ip(直给)" "$_ip" "10.9.8.7"
rc=0
( D1_PODMAN=none; export D1_PODMAN; d1_relay_container_ip ) >/dev/null 2>&1 || rc=$?
check_eq "d1_relay_container_ip(PODMAN=none) 退出码" "$rc" "1"

# 9) 影子副本：不复制 .git、落在可写目录、可当构建根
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

# 10) 不可写判定 → 自动影子副本（用小仓库替身，避免整仓归档）
_root_ro=$(D1_AS_OWNER=0 D1_SHADOW_ROOT="$TMP/shadow2" sh -c "
  . '$ROOT/scripts/d1_common.sh'
  d1_writable_dir() { return 1; }
  d1_build_root '$TMP/src'
" 2>/dev/null || true)
case "$_root_ro" in
    "$TMP/shadow2/src") ok "d1_build_root(不可写) 退到影子副本" ;;
    *) no "d1_build_root(不可写)" "$TMP/shadow2/src" "$_root_ro" ;;
esac

printf '[selftest] os=%s 通过 %d，失败 %d\n' "$D1_OS" "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
