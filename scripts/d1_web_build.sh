#!/bin/sh
# D1-1：构建 Buzz Web 客户端，产出 dist 体积与 index.html 证据。
# 用法：sh scripts/d1_web_build.sh
# 环境变量：BUZZ_SRC（默认 ~/buzz，见 d1_common.sh）
set -u
. "$(dirname "$0")/d1_common.sh"

SRC=$(d1_buzz_src) || d1_die "找不到 Buzz 源码：设置 BUZZ_SRC，或先确认 \$HOME/buzz 存在"
[ -f "$SRC/web/package.json" ] || d1_die "$SRC/web/package.json 不存在"
d1_evidence_init

LOG="$D1_EVIDENCE_DIR/web_build.log"
start=$(date +%s)
d1_log "web build: $SRC/web（属主 $(d1_owner_of "$SRC")）"

(
    echo "== d1_web_build start $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    echo "== BUZZ_SRC=$SRC"
    d1_as_owner "$SRC" node --version
    d1_as_owner "$SRC" pnpm --version
    echo "== pnpm install"
    d1_as_owner "$SRC" pnpm -C web install --filter buzz-web --frozen-lockfile
    echo "== pnpm build"
    d1_as_owner "$SRC" pnpm -C web build
) >> "$LOG" 2>&1
rc=$?

if [ "$rc" -ne 0 ]; then
    d1_log "web 构建失败（rc=$rc），日志尾部："
    tail -30 "$LOG" >&2
    exit "$rc"
fi

DIST="$SRC/web/dist"
[ -f "$DIST/index.html" ] || d1_die "构建返回 0，但缺少 $DIST/index.html"
elapsed=$(( $(date +%s) - start ))
index_bytes=$(stat -f %z "$DIST/index.html")
assets=$(find "$DIST" -type f | wc -l | tr -d ' ')
# fb98 的 /home 是 ZFS + 压缩，`du -sk` 报的是压缩后占用（实测 8KB），
# 不能当产物体积；这里按文件实际大小求和，再折算 KB。
dist_bytes=$(find "$DIST" -type f -exec stat -f %z {} + | awk '{s+=$1} END {print s+0}' 2>/dev/null)
[ -n "$dist_bytes" ] || dist_bytes=0
size_kb=$(( (dist_bytes + 1023) / 1024 ))
node_v=$(d1_as_owner "$SRC" node --version 2>/dev/null | tr -d '\r')
pnpm_v=$(d1_as_owner "$SRC" pnpm --version 2>/dev/null | tr -d '\r')

D1_WEB_SRC="$SRC" D1_WEB_DIST="$DIST" D1_SIZE_KB="$size_kb" \
D1_INDEX_BYTES="$index_bytes" D1_ASSETS="$assets" D1_ELAPSED="$elapsed" \
D1_DIST_BYTES="$dist_bytes" \
D1_NODE_V="$node_v" D1_PNPM_V="$pnpm_v" \
python3 - "$D1_EVIDENCE_DIR/web.json" <<'PY'
import json, os, sys, datetime

out = sys.argv[1]
data = {
    "step": "d1_web_build",
    "ok": True,
    "buzz_src": os.environ["D1_WEB_SRC"],
    "dist": os.environ["D1_WEB_DIST"],
    "dist_size_kb": int(os.environ["D1_SIZE_KB"]),
    "dist_bytes": int(os.environ["D1_DIST_BYTES"]),
    "index_html_bytes": int(os.environ["D1_INDEX_BYTES"]),
    "asset_files": int(os.environ["D1_ASSETS"]),
    "elapsed_s": int(os.environ["D1_ELAPSED"]),
    "node": os.environ["D1_NODE_V"],
    "pnpm": os.environ["D1_PNPM_V"],
    "finished_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(data, fh, ensure_ascii=False, indent=2)
print(json.dumps(data, ensure_ascii=False))
PY

d1_log "web 构建通过：dist=${size_kb}KB index.html=${index_bytes}B assets=${assets} 用时=${elapsed}s"
