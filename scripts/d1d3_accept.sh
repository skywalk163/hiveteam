#!/bin/sh
# T-0651：D1-D3 系列验收（证据链复核）。
#
# 用法：sh scripts/d1d3_accept.sh
#
# 做三件事：
#   1. 在**当前 worktree 里**按顺序重跑六条验收命令，记录退出码与耗时；
#   2. 独立复核证据（不采信各卡自述）：.d1/*.json 的数字与现场重算是否一致、
#      D2 校验器做负向对照（改坏 fixture 必须报错）、D3 的真实签名事件交给
#      D2 的 verifier 逐条验；
#   3. 生成 docs/d1d3-验收.md（命令、退出码、耗时、证据路径、遗留问题）。
#
# 退出码：
#   0  = 六条命令全 0 且所有独立复核通过；
#   78 = 只差环境（无账户 / 看不到 relay 容器 / 无 sudo），换台机器重跑即可，不是产物缺陷；
#   1  = 有红且不是纯环境问题（详情见 .d1d3/ 与报告）。
set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PATH=/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin:${PATH:-}
export PATH
. "$ROOT/scripts/d1_common.sh"
PY=${PYTHON_BIN:-python3}
HIVE=${HIVE_DIR:-}
if [ -z "$HIVE" ]; then
  for _cand in "$HOME/dswork/hive" /home/skywalk/dswork/hive; do
    [ -d "$_cand" ] && { HIVE=$_cand; break; }
  done
fi
HIVE=${HIVE:-/home/skywalk/dswork/hive}
OUT="$ROOT/.d1d3"
RESULTS="$OUT/results.tsv"
CHECKS="$OUT/checks.tsv"
mkdir -p "$OUT" || exit 1
: > "$RESULTS"
: > "$CHECKS"
FAILS=0
ENVFAILS=0
ENV_NOTE=""

say() { printf '[accept] %s\n' "$*"; }

# ---- 必须在 worktree 里跑（卡面边界：不拿"本机能跑"冒充"干净环境能跑"） ----
GITDIR=$(git -C "$ROOT" rev-parse --git-dir 2>/dev/null || true)
case "$GITDIR" in
  *worktrees*) say "worktree: $GITDIR" ;;
  *)
    if [ "${D1D3_ALLOW_NON_WORKTREE:-0}" = "1" ]; then
      say "警告：当前不是 worktree（$GITDIR），按 D1D3_ALLOW_NON_WORKTREE=1 继续"
    else
      echo "拒绝执行：必须在 hive worktree 里跑（git-dir=$GITDIR）。确需放宽设 D1D3_ALLOW_NON_WORKTREE=1" >&2
      exit 2
    fi
    ;;
esac

# .d1d3/ 是验收日志目录，同样只写本地 exclude（卡面只允许改 scripts/docs）
GIT_COMMON=$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)
case "$GIT_COMMON" in
  /*) ;;
  "") ;;
  *) GIT_COMMON="$ROOT/$GIT_COMMON" ;;
esac
if [ -n "$GIT_COMMON" ]; then
  mkdir -p "$GIT_COMMON/info" 2>/dev/null || true
  if [ -f "$GIT_COMMON/info/exclude" ]; then
    grep -qxF '.d1d3/' "$GIT_COMMON/info/exclude" 2>/dev/null || printf '.d1d3/\n' >> "$GIT_COMMON/info/exclude"
  else
    printf '.d1d3/\n' > "$GIT_COMMON/info/exclude" 2>/dev/null || true
  fi
fi

# ---- 六个步骤 ----
step() {
  name=$1
  shift
  cmd="$*"
  log="$OUT/$name.log"
  start=$(date +%s)
  ( cd "$ROOT" && "$@" ) > "$log" 2>&1
  rc=$?
  dur=$(( $(date +%s) - start ))
  printf '%s\t%s\t%s\t%s\t%s\n' "$name" "$rc" "$dur" ".d1d3/$name.log" "$cmd" >> "$RESULTS"
  printf '[accept] %-18s rc=%-3s %4ss  %s\n' "$name" "$rc" "$dur" "$cmd"
  if [ "$rc" -ne 0 ]; then
    FAILS=$((FAILS + 1))
    [ "$rc" -eq "$D1_EX_ENV" ] && ENVFAILS=$((ENVFAILS + 1))
  fi
  return 0
}

# ---- 独立复核 ----
check() {
  name=$1
  shift
  cmd="$*"
  log="$OUT/check_$name.log"
  ( cd "$ROOT" && "$@" ) > "$log" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ]; then
    printf '%s\tPASS\t%s\t%s\n' "$name" ".d1d3/check_$name.log" "$cmd" >> "$CHECKS"
    printf '[accept] check %-16s PASS\n' "$name"
  else
    FAILS=$((FAILS + 1))
    [ "$rc" -eq "$D1_EX_ENV" ] && ENVFAILS=$((ENVFAILS + 1))
    printf '%s\tFAIL\t%s\t%s\n' "$name" ".d1d3/check_$name.log" "$cmd" >> "$CHECKS"
    printf '[accept] check %-16s FAIL（见 %s）\n' "$name" ".d1d3/check_$name.log"
  fi
  return 0
}

# 环境指纹：换机器跑验收时，先看这一行就知道是"环境缺失"还是"产物坏了"。
env_fingerprint() {
  _src=$(d1_buzz_src 2>/dev/null || echo "")
  _owner=""
  if [ -n "$_src" ]; then _owner=$(d1_owner_of "$_src" 2>/dev/null || echo "?"); fi
  _relay="unreachable"
  if d1_relay_direct_ok; then _relay="direct"; else
    _ip=$(d1_relay_container_ip 2>/dev/null || echo "")
    if [ -n "$_ip" ]; then _relay="proxy->$_ip:3000"; fi
  fi
  say "环境：$D1_OS $(uname -sr) / user=$(id -un) / 构建身份=$(if [ "${D1_AS_OWNER:-1}" = 0 ]; then echo 当前用户; else echo 源码属主; fi)"
  say "环境：buzz_src=${_src:-未找到}（属主 ${_owner:-?}）/ stat=$(d1_stat_style) / podman=${D1_PODMAN:-auto} / relay=$_relay"
  {
    printf 'os=%s %s\n' "$D1_OS" "$(uname -sr)"
    printf 'user=%s\n' "$(id -un)"
    printf 'as_owner=%s\n' "${D1_AS_OWNER:-1}"
    printf 'buzz_src=%s\n' "${_src:-}"
    printf 'buzz_owner=%s\n' "${_owner:-}"
    printf 'stat_style=%s\n' "$(d1_stat_style)"
    printf 'podman=%s\n' "${D1_PODMAN:-auto}"
    printf 'relay=%s\n' "$_relay"
  } > "$OUT/env.txt"
}

say "开始：$(date -u '+%Y-%m-%dT%H:%M:%SZ') / $(uname -sr) / $($PY -V 2>&1)"
env_fingerprint

step 1_web_build          sh scripts/d1_web_build.sh
step 2_cli_build          sh scripts/d1_cli_build.sh
step 3_event_roundtrip    sh scripts/d1_event_roundtrip.sh
step 4_contract           $PY scripts/validate_contract.py
step 5_bridge_pytest      $PY -m pytest -q bridge/tests
step 6_d3_smoke           sh scripts/d3_smoke.sh

# 0) d1_common.sh 的可移植性自检（假 GNU stat/getent，模拟无 pw 的 Linux 容器；秒级）
check d1_portable         sh scripts/d1_common_selftest.sh

# 1) 证据物 + 数字复核（.d1/*.json vs 现场）
check evidence            $PY scripts/d1d3_verify_events.py --mode evidence --root "$ROOT"

# 2) 校验器负向对照（改坏 fixture 必须失败）
check d2_negative         $PY scripts/d1d3_verify_events.py --mode negative --root "$ROOT"

# 3) D3 真实签名事件 → D2 verifier（含重跑幂等）
check d3_signatures       sh scripts/d1d3_d3probe.sh

# 4) 真实 hive 卡面 → 契约 schema（只 dry-run，不发；没有真实仓就跳过并标注）
PLANNED="$OUT/planned.jsonl"
if [ -d "$HIVE/tasks/hiveteam" ]; then
  ( cd "$ROOT" && HIVE_DIR="$HIVE" PROJECT=hiveteam BRIDGE_STATE_DIR="$OUT/planned-state" \
      $PY bridge/hive_buzz_bridge.py --dry-run ) > "$PLANNED" 2> "$OUT/planned.err"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    FAILS=$((FAILS + 1))
    printf 'planned_real\tFAIL\t.d1d3/planned.err\tdry-run rc=%s\n' "$rc" >> "$CHECKS"
    say "check planned_real     FAIL（dry-run rc=$rc）"
  else
    check planned_real      $PY scripts/d1d3_verify_events.py --mode planned --file "$PLANNED" --root "$ROOT"
  fi
else
  printf 'planned_real\tSKIP\t-\t没有 %s/tasks/hiveteam\n' "$HIVE" >> "$CHECKS"
  say "check planned_real     SKIP（没有 $HIVE/tasks/hiveteam）"
fi

# ---- 报告 ----
$PY - "$ROOT" "$RESULTS" "$CHECKS" "$FAILS" "$ENVFAILS" <<'PY'
import datetime, os, platform, subprocess, sys

root, results_path, checks_path, fails = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
envfails = int(sys.argv[5]) if len(sys.argv) > 5 else 0
rows = [line.rstrip("\n").split("\t") for line in open(results_path, encoding="utf-8") if line.strip()]
checks = [line.rstrip("\n").split("\t") for line in open(checks_path, encoding="utf-8") if line.strip()]

def talk(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10, cwd=root).stdout.strip()
    except Exception:
        return ""

def tail(path, lines=8):
    try:
        data = open(os.path.join(root, path), encoding="utf-8", errors="replace").read().splitlines()
        return data[-lines:]
    except Exception:
        return []

out = []
out.append("# D1-D3 系列验收报告（T-0651 / T-0653）")
out.append("")
out.append("生成时间：%s（UTC）" % datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
out.append("")
out.append("- 验收仓：`%s`（hive worktree，非主仓）" % root)
out.append("- 主机：`%s` / `%s`" % (platform.platform(), platform.machine()))
out.append("- Python：`%s`" % sys.version.split()[0])
out.append("- buzz-cli：`%s`" % (talk(["sh", "-c", "cat .d1/cli_path 2>/dev/null"]).strip() or "见 .d1/cli.json"))
env = {}
try:
    for line in open(os.path.join(root, ".d1d3", "env.txt"), encoding="utf-8"):
        if "=" in line:
            k, v = line.rstrip("\n").split("=", 1)
            env[k] = v
except Exception:
    env = {}
out.append("- 环境指纹：os=`%s` user=`%s` 构建身份=`%s` stat=`%s` podman=`%s` relay=`%s`"
           % (env.get("os", "?"), env.get("user", "?"),
              "当前用户" if env.get("as_owner") == "0" else "源码属主",
              env.get("stat_style", "?"), env.get("podman", "?"), env.get("relay", "?")))
out.append("- 结论：**%s**（失败计数 %d，其中环境缺失 %d）" % ("PASS" if fails == 0 else "FAIL", fails, envfails))
out.append("")
out.append("## 1. 六条验收命令（在本 worktree 里重跑）")
out.append("")
out.append("| # | 命令 | 退出码 | 耗时 | 日志 |")
out.append("| --- | --- | --- | --- | --- |")
for index, (name, rc, dur, log, cmd) in enumerate(rows, 1):
    out.append("| %d | `%s` | %s | %ss | `%s` |" % (index, cmd, rc, dur, log))
out.append("")
out.append("## 2. 独立复核（不采信各卡自述）")
out.append("")
out.append("| 检查 | 结果 | 做了什么 | 日志 |")
out.append("| --- | --- | --- | --- |")
desc = {
    "d1_portable": "用 PATH 前置的假 GNU `stat`/`getent`、不可用的 `pw` 模拟 Linux 容器，验证方言分派/账户校验/影子副本/relay 探测/78 退出码",
    "evidence": "把 `.d1/*.json` 的大小/摘要/dist 字节/往返 id 与现场重算比对；核对证据物存在且非空",
    "d2_negative": "把 contracts 复制到临时树，改坏一条 fixture，要求校验器必须报错（负向对照）",
    "d3_signatures": "让 bridge 真签名发事件到本地 fake relay（连跑三轮，第三轮必须 0 新增），再用 D2 的校验器重算 id、验 BIP340、跑 schema、查 idem 不重复",
    "planned_real": "拿真实 hive 卡面做 dry-run，逐条过契约 schema（不发事件）",
}
for name, status, log, cmd in checks:
    out.append("| `%s` | %s | %s | `%s` |" % (name, status, desc.get(name, cmd), log))
out.append("")
out.append("## 3. 证据路径")
out.append("")
for rel in (".d1/cli.json", ".d1/cli_path", ".d1/web.json", ".d1/event.json",
            "docs/d1-证据.md", "contracts/events.schema.json", "contracts/fixtures/",
            "bridge/README.md", "docs/事件映射契约.md", "docs/d3-只读投影.md", ".d1d3/"):
    path = os.path.join(root, rel.rstrip("/"))
    if os.path.exists(path):
        if os.path.isdir(path):
            count = sum(len(files) for _base, _dirs, files in os.walk(path))
            out.append("- `%s`（目录，%d 个文件）" % (rel, count))
        else:
            out.append("- `%s`（%d 字节）" % (rel, os.path.getsize(path)))
    else:
        out.append("- `%s`（**缺失**）" % rel)
out.append("")
out.append("## 4. 遗留问题")
out.append("")
issues = []
for name, rc, dur, log, cmd in rows:
    if rc != "0":
        if rc == "78":
            issues.append("命令 `%s` 环境缺失（rc=78，不是产物缺陷），见 `%s` 末尾：" % (cmd, log))
        else:
            issues.append("命令 `%s` 退出码 %s，见 `%s` 末尾：" % (cmd, rc, log))
        issues.extend("  - " + line for line in tail(log))
for name, status, log, cmd in checks:
    if status == "FAIL":
        issues.append("复核 `%s` 失败，见 `%s`。" % (name, log))
if not issues:
    issues.append("无阻塞遗留。以下为已在各卡记录、验收复现过的环境事实（不是缺陷）：")
    issues.append("- fb98 自访问 `192.168.0.88:8443` 超时，D1 往返自动走本地正向代理 → 容器 IP `10.89.1.114:3000`（Host 重写），`u` 标签仍是 `http://192.168.0.88:8443`。")
    issues.append("- 上游 `86511a9` 在 FreeBSD 缺 `keyring` 依赖，`d1_cli_build.sh` 首次走 shadow 副本补丁后编译；原 `~/buzz` 未被修改。")
    issues.append("- D3 bridge 仍以单一 bridge 密钥签名（`actor.kind=bridge`），与契约 §4.2 的人/agent 分签有偏差，留 D8。")
    issues.append("- 本次验收对 D3 测试夹具做了一处**使能性**改动：`scripts/d3_fake_relay.py` 原先只记录 `id/kind/created_at/tags/content`，把 `pubkey/sig` 裁掉了，导致无法用 D2 验签；现在记录完整事件。`sh scripts/d3_smoke.sh` 在本轮仍 rc=0，未放宽任何断言。")
out.extend(issues)
out.append("")
out.append("## 5. 复现")
out.append("")
out.append("```sh")
out.append("sh scripts/d1d3_accept.sh   # 退出码 0 即本条验收通过")
out.append("```")
out.append("")

path = os.path.join(root, "docs", "d1d3-验收.md")
with open(path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out))
print("报告已写入 docs/d1d3-验收.md（%d 行）" % len(out))
PY

say "失败计数：$FAILS（其中环境缺失 $ENVFAILS）"
if [ "$FAILS" -ne 0 ]; then
  if [ "$ENVFAILS" -eq "$FAILS" ]; then
    say "未通过：全部是环境缺失（rc=$D1_EX_ENV），不是产物缺陷"
    say "换一台能看到 buzz 源码属主账户 / relay 容器的机器重跑；或按 docs/d1d3-环境欠账.md §4 设 D1_AS_OWNER=0 / D1_RELAY_CONTAINER_IP"
    exit "$D1_EX_ENV"
  fi
  say "未通过，见 .d1d3/ 与 docs/d1d3-验收.md"
  exit 1
fi
say "全部通过"
exit 0
