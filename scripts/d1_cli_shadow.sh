#!/bin/sh
# D1 兜底构建：在 shadow 副本里给 buzz-cli 补一条 FreeBSD 的 keyring 依赖后重编。
#
# 起因：上游 86511a9 的 crates/buzz-cli/src/desktop_provider.rs 无条件 use keyring，
# 但 crates/buzz-cli/Cargo.toml 只在 cfg(target_os="macos") 与 cfg(target_os="linux")
# 下声明了 keyring。FreeBSD 同属 unix，于是 lib 编译报 5 处 “cannot find module or
# crate `keyring`”。本卡禁止改 ~/buzz 源码，所以这里用 `git archive` 复制一份不带
# .git 的影子树，只对副本打最小补丁，原仓库保持干净。
#
# 用法：sh scripts/d1_cli_shadow.sh <原仓库> <影子目录> <cargo 子命令与参数...>
set -eu

SRC=$1
SHADOW=$2
shift 2

REV=$(git -C "$SRC" rev-parse HEAD)
MARK='# --- d1 shim (T-0648)'

if [ ! -f "$SHADOW/crates/buzz-cli/Cargo.toml" ]; then
    rm -rf "$SHADOW"
    mkdir -p "$SHADOW"
    printf '[d1_shadow] %s -> %s @ %s\n' "$SRC" "$SHADOW" "$REV" >&2
    git -C "$SRC" archive "$REV" | tar -x -C "$SHADOW"
fi

MANIFEST=$SHADOW/crates/buzz-cli/Cargo.toml
if ! grep -qF "$MARK" "$MANIFEST"; then
    {
        printf '\n%s: FreeBSD 也是 unix，desktop_provider 无条件用 keyring，\n' "$MARK"
        printf '%s: 上游只给 macos/linux 声明；仅在 shadow 副本补一条。\n' "$MARK"
        printf "[target.'cfg(target_os = \"freebsd\")'.dependencies]\n"
        printf 'keyring = { version = "=3.6.3", default-features = false }\n'
    } >> "$MANIFEST"
    printf '[d1_shadow] patched %s\n' "$MANIFEST" >&2
fi

CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$SRC/target}
export CARGO_TARGET_DIR
cd "$SHADOW"
exec cargo "$@"
