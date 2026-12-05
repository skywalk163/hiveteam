#!/bin/sh
# D1-2：编译 buzz-cli（release），把二进制路径与 --version 写入 .d1/。
# 用法：sh scripts/d1_cli_build.sh
#
# 两级策略：
#   1) 先在源码原位 `cargo build -p buzz-cli --release --locked`；
#   2) 若只在 FreeBSD 上失败于 `cannot find module or crate keyring`（上游 86511a9
#      的已知可移植性缺口：desktop_provider 无条件用 keyring，而 Cargo.toml 只在
#      macos/linux 声明），则转 scripts/d1_cli_shadow.sh，在 shadow 副本打最小补丁
#      重编。原仓库不改。cli.json 的 build_mode 会如实记录走的是哪条路。
set -u
. "$(dirname "$0")/d1_common.sh"

# fb98 直连 GitHub / static.crates.io 只有 ~20KB/s，整条依赖链会拖到数小时。
# 默认用 rsproxy 做 crates.io 源替换；有外网快线的机器可以设置 D1_CARGO_INDEX= 关掉。
# 注意 crates.io 不吃 CARGO_REGISTRIES_CRATES_IO_INDEX，只能用 [source] 替换，
# 这里通过 cargo --config 传进去，不落任何配置文件。
export CARGO_NET_GIT_FETCH_WITH_CLI=${CARGO_NET_GIT_FETCH_WITH_CLI:-true}
export CARGO_REGISTRIES_CRATES_IO_PROTOCOL=${CARGO_REGISTRIES_CRATES_IO_PROTOCOL:-sparse}
D1_IDX=${D1_CARGO_INDEX-https://rsproxy.cn/index/}
if [ -n "$D1_IDX" ]; then
    CARGO_INDEX_LABEL=$D1_IDX
    set -- --config 'source.crates-io.replace-with="rsproxy-sparse"' \
           --config "source.rsproxy-sparse.registry=\"sparse+$D1_IDX\""
else
    CARGO_INDEX_LABEL=crates.io
    set --
fi

SRC=$(d1_buzz_src) || d1_die "找不到 Buzz 源码：设置 BUZZ_SRC"
[ -f "$SRC/Cargo.toml" ] || d1_die "$SRC/Cargo.toml 不存在"
d1_evidence_init

LOG="$D1_EVIDENCE_DIR/cli_build.log"
BIN="$SRC/target/release/buzz"
SHADOW=${D1_SHADOW_SRC:-$SRC.d1-shadow}
start=$(date +%s)
src_rev=$(d1_as_owner "$SRC" git rev-parse --short HEAD 2>/dev/null | tr -d '\r')
[ -n "$src_rev" ] || src_rev=unknown
d1_log "cli build: $SRC @ $src_rev（属主 $(d1_owner_of "$SRC")）"

: > "$LOG"
echo "== d1_cli_build start $(date -u '+%Y-%m-%dT%H:%M:%SZ')" >> "$LOG"
echo "== BUZZ_SRC=$SRC rev=$src_rev" >> "$LOG"
d1_as_owner "$SRC" cargo --version >> "$LOG" 2>&1
d1_as_owner "$SRC" rustc --version >> "$LOG" 2>&1

build_mode=stock
echo "== [1/2] cargo build -p buzz-cli --release --locked $*" >> "$LOG"
d1_as_owner "$SRC" cargo build -p buzz-cli --release --locked "$@" >> "$LOG" 2>&1
rc=$?

if [ "$rc" -ne 0 ]; then
    if grep -q 'cannot find module or crate .keyring' "$LOG"; then
        build_mode=freebsd-keyring-shim
        d1_log "原位编译缺 keyring（上游 FreeBSD 缺口），转 shadow 副本构建：$SHADOW"
        echo "== [2/2] shadow build: $SHADOW" >> "$LOG"
        d1_as_owner "$SRC" sh "$D1_SCRIPT_DIR/d1_cli_shadow.sh" "$SRC" "$SHADOW" \
            build -p buzz-cli --release "$@" >> "$LOG" 2>&1
        rc=$?
        if [ "$rc" -eq 0 ]; then
            sed -n '/d1 shim (T-0648)/,$p' "$SHADOW/crates/buzz-cli/Cargo.toml" \
                > "$D1_EVIDENCE_DIR/cli_shim.patch" 2>/dev/null || true
        fi
    fi
fi

if [ "$rc" -ne 0 ]; then
    d1_log "buzz-cli 编译失败（rc=$rc），日志尾部："
    tail -30 "$LOG" >&2
    exit "$rc"
fi

[ -x "$BIN" ] || d1_die "编译返回 0，但找不到可执行文件 $BIN"
printf '%s\n' "$BIN" > "$D1_EVIDENCE_DIR/cli_path"
version=$("$BIN" --version 2>/dev/null | head -1 | tr -d '\r')
# 该版本 buzz-cli 没有 --version/version，退化为二进制摘要 + 帮助首行。
case "$version" in
    ""|*error*|*unexpected*)
        version="sha256:$(sha256 -q "$BIN" | cut -c1-12) / $("$BIN" --help 2>&1 | head -1 | tr -d '\r')" ;;
esac
[ -n "$version" ] || d1_die "$BIN 无法探测版本"
size=$(stat -f %z "$BIN")
elapsed=$(( $(date +%s) - start ))
cargo_v=$(d1_as_owner "$SRC" cargo --version 2>/dev/null | tr -d '\r')
rustc_v=$(d1_as_owner "$SRC" rustc --version 2>/dev/null | tr -d '\r')

D1_CLI_BIN="$BIN" D1_CLI_VERSION="$version" D1_CLI_SIZE="$size" \
D1_ELAPSED="$elapsed" D1_CARGO_V="$cargo_v" D1_RUSTC_V="$rustc_v" \
D1_BUILD_MODE="$build_mode" D1_SRC_REV="$src_rev" D1_SHADOW="$SHADOW" \
D1_CARGO_INDEX="${CARGO_INDEX_LABEL:-crates.io}" \
D1_GIT_FETCH_CLI="${CARGO_NET_GIT_FETCH_WITH_CLI:-false}" \
python3 - "$D1_EVIDENCE_DIR/cli.json" <<'PY'
import json, os, sys, datetime

out = sys.argv[1]
data = {
    "step": "d1_cli_build",
    "ok": True,
    "binary": os.environ["D1_CLI_BIN"],
    "version": os.environ["D1_CLI_VERSION"],
    "size_bytes": int(os.environ["D1_CLI_SIZE"]),
    "elapsed_s": int(os.environ["D1_ELAPSED"]),
    "cargo": os.environ["D1_CARGO_V"],
    "rustc": os.environ["D1_RUSTC_V"],
    "crates_index": os.environ["D1_CARGO_INDEX"],
    "git_fetch_with_cli": os.environ["D1_GIT_FETCH_CLI"],
    "build_mode": os.environ["D1_BUILD_MODE"],
    "buzz_rev": os.environ["D1_SRC_REV"],
    "shadow_src": os.environ["D1_SHADOW"],
    "finished_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
print(json.dumps(data, ensure_ascii=False))
PY

d1_log "buzz-cli 编译通过（$build_mode）：$BIN（$version，$size 字节，用时 ${elapsed}s）"
