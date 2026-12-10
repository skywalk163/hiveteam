#!/bin/sh
# M0 担保注册自检（T-0750）：担保 SOP + kind:9000/9001 构造签名的可重复验证
#
# 用法：
#   bash scripts/m0_guarantee_check.sh
#   sh   scripts/m0_guarantee_check.sh        # POSIX sh 也能跑
#
# 检查什么（逐项 PASS / FAIL，任一 FAIL → 退出码 1）：
#   1) 交付物在位：scripts/m0_guarantee.py、docs/m0-担保注册SOP.md；
#   2) SOP 覆盖度：担保链、kind:9000 / 9001、撤销、最小权限、冲突 A 的 NIP-OA
#      粒度结论、「不改 relay 配置」、「未覆盖项」；
#   3) 脚本自检：python scripts/m0_guarantee.py self-test（含独立实现交叉验签）；
#   4) 端到端模拟（本机，不连线上）：人钥签 9000 → 外部钥读到卡；签 9001 →
#      该钥立刻读不到；期间对照钥不受影响；
#   5) M0 硬判据「全程无需改 relay 配置」：deploy/ 下工作区必须零改动；
#   6) 卫生：本卡新增的脚本与文档里不出现 nsec 明文。
#
# 不做什么（别把它吹成线上演练）：
#   - 不连线上 relay、不改成员表、不读任何真实人钥；
#   - 不证明「线上已生效」——线上由人按 SOP 执行并留证。
#
# 平台口径：POSIX sh + python 标准库；不用 grep/head/awk/sed，不用 `!` 与 `$()`。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..

# 选一个真能跑的 python（Windows 应用商店的 python3 占位会假成功）
PYTHON=${PYTHON:-}
if [ -z "$PYTHON" ]; then
    for _cand in python3 python; do
        if command -v "$_cand" >/dev/null 2>&1 && "$_cand" -c 'import sys' >/dev/null 2>&1; then
            PYTHON=$_cand
            break
        fi
    done
fi
if [ -z "$PYTHON" ]; then
    printf 'FAIL  找不到可用的 python（设 PYTHON=/path/to/python）\n'
    exit 1
fi

printf '== M0 担保注册自检 ==\n'
printf '   仓库根: %s\n' "$ROOT"
printf '   python: %s\n\n' "$PYTHON"

"$PYTHON" - "$ROOT" <<'PY'
import os
import subprocess
import sys

ROOT = sys.argv[1]
PASS = 0
FAIL = 0


def report(ok, label, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s%s" % (label, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (label, ("  " + detail) if detail else ""))


SCRIPT = os.path.join(ROOT, "scripts", "m0_guarantee.py")
SOP = os.path.join(ROOT, "docs", "m0-担保注册SOP.md")
DRILL = os.path.join(ROOT, "scripts", "p4_revoke_drill.sh")
MANUAL = os.path.join(ROOT, "docs", "m0-收紧档上线手册.md")

print("-- 1. 交付物在位 --")
for path, label in (
    (SCRIPT, "scripts/m0_guarantee.py"),
    (SOP, "docs/m0-担保注册SOP.md"),
):
    report(os.path.isfile(path), "存在：%s" % label)

print("\n-- 2. SOP 覆盖度 --")
sop_text = ""
if os.path.isfile(SOP):
    with open(SOP, encoding="utf-8") as fh:
        sop_text = fh.read()

requirements = [
    ("担保链完整（申请 → 人钥签 → 入会 → 能读）", ["外部 agent 申请", "人钥", "kind:9000"]),
    ("写到 kind:9000 的字段与 p tag 角色", ["kind:9000", "p", "member"]),
    ("撤销路径写清（kind:9001 / 移出成员）", ["kind:9001", "撤销"]),
    ("最小权限：只读 + 只领 open 卡", ["open", "读"]),
    ("冲突 A 粒度结论（NIP-OA 仅担保不可得 → 人工兜底）", ["NIP-OA", "粒度", "人工"]),
    ("M0 硬判据：全程不改 relay 配置", ["不改 relay 配置"]),
    ("未覆盖项与后续卡指向", ["T-0751", "T-0752"]),
]
for label, needles in requirements:
    missing = [n for n in needles if n not in sop_text]
    report(not missing, label, ("缺: " + " / ".join(missing)) if missing else "")

print("\n-- 3. 脚本自检（含独立实现交叉验签）--")
if os.path.isfile(SCRIPT):
    proc = subprocess.run(
        [sys.executable, SCRIPT, "self-test"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    tail = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1:] or ["(无输出)"]
    report(
        proc.returncode == 0,
        "python scripts/m0_guarantee.py self-test",
        "rc=%d · %s" % (proc.returncode, tail[0].strip()),
    )
    if proc.returncode != 0:
        for ln in proc.stdout.strip().splitlines():
            if ln.startswith("FAIL"):
                print("        " + ln)
else:
    report(False, "self-test 无法跑（脚本缺失）")

print("\n-- 4. 端到端模拟：担保 → 可读；撤销 → 读不到（本机，不连线上）--")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
try:
    import secrets

    import m0_guarantee as g

    class Gate:
        """收紧档门禁的最小模型：NIP-42 认证 + 频道成员表（kind:9000/9001 维护）。"""

        def __init__(self):
            self.members = set()
            self.cards = [{"id": "T-9001", "open": True}, {"id": "T-9002", "open": False}]

        def apply(self, evt):
            state, problems = g.check_event(evt)
            if not state:
                return False, problems
            pks = [t[1] for t in evt["tags"] if t[0] == "p"]
            if evt["kind"] == g.KIND_ADD_MEMBER:
                self.members.update(pks)
            else:
                self.members.difference_update(pks)
            return True, []

        def read(self, pubkey):
            if pubkey not in self.members:
                return []
            return [c for c in self.cards if c["open"]]

    human_sk = "%064x" % (secrets.randbelow(g.N_ORDER - 1) + 1)
    ext_sk = "%064x" % (secrets.randbelow(g.N_ORDER - 1) + 1)
    ext_pk = g.pubkey_hex(ext_sk)
    control_pk = g.pubkey_hex("%064x" % (secrets.randbelow(g.N_ORDER - 1) + 1))
    channel = "0b0b0b0b-1111-4222-8333-444455556666"

    gate = Gate()
    before = gate.read(ext_pk)
    report(before == [], "担保前：外部全新钥读不到任何卡", "got=%d" % len(before))

    evt_add = g.sign_event(g.build_member_event(channel, ext_pk), human_sk)
    accepted, problems = gate.apply(evt_add)
    after = gate.read(ext_pk)
    report(accepted, "人钥签的 kind:9000 被门禁接受（验签 + 结构）", "；".join(problems))
    report(len(after) == 1 and after[0]["open"], "担保后：该钥读到 open 卡（且只读到 1 张）", "got=%d" % len(after))
    report(human_sk not in str(evt_add), "事件里不含人钥私钥（只有 pubkey）")

    # 对照：另一把未担保的钥仍然读不到，证明授权是逐钥的
    report(gate.read(control_pk) == [], "对照：未担保的钥仍读不到（授权是逐钥的）")

    evt_del = g.sign_event(g.build_member_event(channel, ext_pk, kind=g.KIND_REMOVE_MEMBER), human_sk)
    accepted, problems = gate.apply(evt_del)
    gone = gate.read(ext_pk)
    report(accepted and gone == [], "人钥签的 kind:9001 → 该钥立刻读不到", "got=%d" % len(gone))

    # 回滚演练：重新担保即恢复（撤销是可逆的）
    gate.apply(g.sign_event(g.build_member_event(channel, ext_pk), human_sk))
    back = gate.read(ext_pk)
    report(len(back) == 1, "回滚：重新担保后立即恢复可读", "got=%d" % len(back))

    # 如实说明模型边界：门禁只验签，不校验「签名者是不是 owner」
    forged = g.sign_event(g.build_member_event(channel, control_pk), ext_sk)
    accepted, _ = gate.apply(forged)
    print("      说明：本机门禁模型只验签不认人（自签 9000 也会过，accepted=%s）；"
          "线上靠频道 role=owner 拦，属未线上实测项，见 SOP §6。" % accepted)
except Exception as exc:  # noqa: BLE001
    report(False, "端到端模拟跑不起来", str(exc))

print("\n-- 4b. WS 端到端（NIP-42 + 投递 9000/9001；需 websockets）--")
try:
    import websockets  # noqa: F401

    e2e = os.path.join(ROOT, "scripts", "m0_guarantee_e2e.py")
    proc = subprocess.run(
        [sys.executable, e2e, os.path.join(ROOT, "scripts")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    tail = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1:] or ["(无输出)"]
    report(
        proc.returncode == 0,
        "python scripts/m0_guarantee_e2e.py（mock relay + 真签名）",
        "rc=%d · %s" % (proc.returncode, tail[0].strip()),
    )
    if proc.returncode != 0:
        for ln in proc.stdout.strip().splitlines():
            if ln.startswith("FAIL"):
                print("        " + ln)
except ImportError:
    print("      跳过：本机没有 websockets，WS 投递路径未在本地证明")
    print("      已在 fb98（python3.12 + websockets 16.0）跑过，结果见 SOP §5.1")

print("\n-- 5. M0 判据：全程不改 relay 配置 --")
try:
    proc = subprocess.run(
        ["git", "-C", ROOT, "status", "--porcelain", "--", "deploy"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    dirty = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    report(proc.returncode == 0 and not dirty, "deploy/ 工作区零改动（relay 配置没被本卡动过）",
           "; ".join(dirty[:3]))
except Exception as exc:  # noqa: BLE001
    report(False, "无法检查 deploy/ 工作区", str(exc))

print("\n-- 6. 卫生：本卡新增文件不含 nsec 明文 --")
leaks = []
for path in (SCRIPT, SOP):
    if os.path.isfile(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            body = fh.read()
        if "nsec1" in body:
            leaks.append(os.path.basename(path))
report(not leaks, "脚本与 SOP 无 nsec 明文", "、".join(leaks))

print("\n== 汇总: PASS=%d FAIL=%d ==" % (PASS, FAIL))
if FAIL:
    print("== 有 FAIL：担保链路或文档不达标，先修再说 ==\n")
    sys.exit(1)
print("== 全部通过（本机模拟）==")
print("   线上真实担保仍需人按 docs/m0-担保注册SOP.md §2 用人钥执行并留证。")
sys.exit(0)
PY
exit $?
