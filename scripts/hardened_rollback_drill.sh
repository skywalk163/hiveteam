#!/bin/sh
# T-1023 收紧档可回滚演练（一条命令，本机模拟，不碰线上）
#
# 回答的问题：把认证档位从 demo 切到 hardened 之后，门禁是不是真的收紧了？
#            出问题时能不能一条命令退回 demo，并且退回去以后真的恢复？
#
# 用法：
#   bash scripts/hardened_rollback_drill.sh
#   bash scripts/hardened_rollback_drill.sh --json /tmp/hardened-drill.json
#   bash scripts/hardened_rollback_drill.sh --selftest      # 反例自检，证明闸门会红
#   P4_ROOT=/path/to/repo bash scripts/hardened_rollback_drill.sh
#
# 做什么（全程在临时目录里操作，不改仓库文件、不连线上、不读真实密钥）：
#   1) demo 基线：demo 模板四键自洽 + p4_auth_check.sh rc=0 + 模拟门禁匿名可读；
#   2) 切 hardened：把演练 .env 副本的四行整组换成 hardened 值（先留 .bak 备份）
#      → 四键断言 → p4_auth_check.sh rc=0 → 模拟门禁：
#      匿名读被拒（auth-required，0 事件）/ 未认证成员读不到 / 成员+认证可读可写 /
#      吊销成员后立刻读不到、写不进（restricted:）/ 其他成员不受影响；
#   3) 回滚：cp .env.bak .env（演练副本）→ 四键回到 demo → p4_auth_check.sh rc=0
#      → 模拟门禁匿名可读恢复；
#   4) 逐步 PASS/FAIL + 退出码 0 全过 / 1 有 FAIL / 2 用法错；--json 落机器可读报告。
#
# 不做什么：
#   - 不改线上 deploy/.env、不重启生产容器、不碰真实密钥/成员表；
#   - 不把演练写成「线上已收紧」——线上切档与真实吊销仍按
#     docs/m0-收紧档上线手册.md §3 / §4 由【人执行】。
#
# 平台口径：POSIX sh + python3 标准库；不联网，不依赖 GNU 扩展。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=${P4_ROOT:-$SDIR/..}

PYTHON=${PYTHON:-python3}
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    printf 'FAIL  找不到 python3（设 PYTHON=/path/to/python3）\n' >&2
    exit 2
fi

exec "$PYTHON" - "$ROOT" "$@" <<'PY'
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "hiveteam.hardened_rollback_drill.v1"
KEYS = [
    "BUZZ_AUTH_PROFILE",
    "BUZZ_REQUIRE_AUTH_TOKEN",
    "BUZZ_REQUIRE_RELAY_MEMBERSHIP",
    "BUZZ_ALLOW_NIP_OA_AUTH",
]
DEMO = {
    "BUZZ_AUTH_PROFILE": "demo",
    "BUZZ_REQUIRE_AUTH_TOKEN": "false",
    "BUZZ_REQUIRE_RELAY_MEMBERSHIP": "false",
    "BUZZ_ALLOW_NIP_OA_AUTH": "true",
}
HARDENED = {
    "BUZZ_AUTH_PROFILE": "hardened",
    "BUZZ_REQUIRE_AUTH_TOKEN": "true",
    "BUZZ_REQUIRE_RELAY_MEMBERSHIP": "true",
    "BUZZ_ALLOW_NIP_OA_AUTH": "false",
}
PKS = {  # 公开占位 pubkey（64 位 hex），不是私钥
    "drill": "a1" * 32,
    "other": "b2" * 32,
    "control": "c3" * 32,
}


def read_four(path):
    """读 .env 的四个认证键（第一处出现为准）。读不到返回 {}。"""
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key in KEYS and key not in out:
                    out[key] = value.strip()
    except OSError:
        return {}
    return out


def replace_four(text, values):
    """把 .env 文本里四个认证键对应的行整行替换掉；返回 (新文本, 命中的键)。"""
    matched = []
    out_lines = []
    for raw in text.splitlines(keepends=True):
        stripped = raw.strip()
        key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
        if key in values:
            body = raw.rstrip("\r\n")
            ending = raw[len(body):] or "\n"
            out_lines.append("%s=%s%s" % (key, values[key], ending))
            matched.append(key)
        else:
            out_lines.append(raw)
    return "".join(out_lines), matched


def run_auth_check(root, env_file):
    """调 p4_auth_check.sh 校验指定 .env（真实子进程）。返回 (rc, fail_lines)。"""
    script = Path(root) / "scripts" / "p4_auth_check.sh"
    if not script.is_file():
        return 127, ["缺 scripts/p4_auth_check.sh"]
    env = dict(os.environ)
    env["P4_ENV_FILE"] = str(env_file)
    env["P4_ROOT"] = str(root)
    # macOS 自带 bash 3.2 的已知问题：UTF-8 中文紧跟 $var 会被当成变量名的一部分
    # （p4_auth_check.sh 在 Linux/CI 正常，在 macOS 需 LC_ALL=C 才能跑通）。
    env["LC_ALL"] = "C"
    try:
        proc = subprocess.run(
            ["bash", str(script)], cwd=str(root), env=env,
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    except Exception as exc:  # noqa: BLE001
        return 126, ["p4_auth_check.sh 执行失败: %s" % exc]
    fails = [ln.strip() for ln in (proc.stdout or "").splitlines()
             if ln.strip().startswith("FAIL")]
    return proc.returncode, fails[:2]


class RelayGate:
    """认证门禁模型：hardened = 先 NIP-42 认证、再 relay 成员制；demo 两者都关。"""

    def __init__(self, flags):
        self.require_auth = flags.get("BUZZ_REQUIRE_AUTH_TOKEN") == "true"
        self.require_member = flags.get("BUZZ_REQUIRE_RELAY_MEMBERSHIP") == "true"
        self.allow_nip_oa = flags.get("BUZZ_ALLOW_NIP_OA_AUTH") == "true"
        self.members = set()
        self.authenticated = set()
        self.events = [{"author": PKS["control"], "kind": 1}]

    def authenticate(self, pubkey):
        self.authenticated.add(pubkey)

    def gate(self, pubkey):
        if self.require_auth and (pubkey is None or pubkey not in self.authenticated):
            return "auth-required:"
        if self.require_member and (pubkey is None or pubkey not in self.members):
            return "restricted:"
        return ""

    def read(self, pubkey):
        if self.gate(pubkey):
            return []
        return list(self.events)

    def write(self, pubkey, kind=1):
        if pubkey is None:
            return False, "auth-required:"
        reason = self.gate(pubkey)
        if reason:
            return False, reason
        self.events.append({"author": pubkey, "kind": kind})
        return True, ""

    def add_member(self, pubkey):
        self.members.add(pubkey)

    def remove_member(self, pubkey):
        self.members.discard(pubkey)


def run_drill(root, workdir, corrupt=None):
    """执行 3 步演练。corrupt 仅供 --selftest 注入反例，不对外暴露。"""
    root = Path(root).resolve()
    workdir = Path(workdir)
    steps = []
    state = {"failed_step": None}

    def new_step(sid, title):
        if state["failed_step"]:
            return
        steps.append({"id": sid, "title": title, "checks": [], "ok": True})

    def check(name, ok, detail=""):
        if state["failed_step"]:
            return
        ok = bool(ok)
        steps[-1]["checks"].append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            steps[-1]["ok"] = False
            state["failed_step"] = steps[-1]["id"]

    def diff_keys(got, want):
        return [k for k in KEYS if got.get(k) != want[k]]

    def fmt(flags):
        return "/".join(str(flags.get(k, "<缺>")) for k in KEYS)

    deploy_dir = root / "deploy"
    demo_tpl = deploy_dir / ".env.example"
    hardened_tpl = deploy_dir / ".env.hardened.example"
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    drill_env = workdir / "drill.env"
    backup = workdir / ("drill.env.bak-" + ts)

    # ---- 1) demo 基线 -----------------------------------------------------
    new_step("demo_baseline", "demo 基线")
    check("输入模板存在（deploy/.env.example 与 deploy/.env.hardened.example）",
          demo_tpl.is_file() and hardened_tpl.is_file(),
          "demo=%s hardened=%s" % (demo_tpl.is_file(), hardened_tpl.is_file()))
    demo_flags = read_four(demo_tpl)
    miss = diff_keys(demo_flags, DEMO)
    check("demo 模板四键 == demo", not miss,
          ("不一致: " + ",".join(miss)) if miss else fmt(demo_flags))
    rc, fails = run_auth_check(root, demo_tpl)
    check("p4_auth_check.sh（demo 模板）rc=0", rc == 0,
          "rc=%d%s" % (rc, ("；" + " | ".join(fails)) if fails else ""))
    if not state["failed_step"]:
        gate = RelayGate(demo_flags)
        got = len(gate.read(None))
        check("demo 门禁：匿名可读（基线）",
              got >= 1 and gate.gate(None) == "",
              "got=%d reason=%s" % (got, gate.gate(None) or "无"))

    # ---- 2) 切 hardened ---------------------------------------------------
    new_step("cut_hardened", "切 hardened（四行一起换）")
    if not state["failed_step"]:
        hardened_flags = read_four(hardened_tpl)
        miss = diff_keys(hardened_flags, HARDENED)
        check("hardened 模板四键 == hardened", not miss,
              ("不一致: " + ",".join(miss)) if miss else fmt(hardened_flags))

        try:
            demo_text = demo_tpl.read_text(encoding="utf-8")
        except OSError as exc:
            demo_text = ""
            check("读取 demo 模板", False, str(exc))
        if not state["failed_step"]:
            patched, matched = replace_four(demo_text, HARDENED)
            if corrupt == "half_profile":
                # 反例注入：只换了一部分开关（半档）
                patched, _ = replace_four(patched, {
                    "BUZZ_AUTH_PROFILE": "hardened",
                    "BUZZ_REQUIRE_AUTH_TOKEN": "true",
                    "BUZZ_REQUIRE_RELAY_MEMBERSHIP": "false",
                    "BUZZ_ALLOW_NIP_OA_AUTH": "true",
                })
            drill_env.write_text(patched, encoding="utf-8")
            backup.write_text(demo_text, encoding="utf-8")
            check("演练 .env 副本四行已替换（原文件已备份）",
                  len(set(matched)) == len(KEYS),
                  "matched=%d backup=%s" % (len(set(matched)), backup.name))
            got_flags = read_four(drill_env)
            miss = diff_keys(got_flags, HARDENED)
            check("演练 .env 四键 == hardened（四行一起换，不许混档）", not miss,
                  ("不一致: " + ",".join(miss)) if miss else fmt(got_flags))
            rc, fails = run_auth_check(root, drill_env)
            check("p4_auth_check.sh（演练 hardened .env）rc=0", rc == 0,
                  "rc=%d%s" % (rc, ("；" + " | ".join(fails)) if fails else ""))

        if not state["failed_step"]:
            gate = RelayGate(got_flags)
            got = len(gate.read(None))
            check("收紧后：匿名读被拒（0 事件，auth-required:）",
                  got == 0 and gate.gate(None) == "auth-required:",
                  "got=%d reason=%s" % (got, gate.gate(None) or "无"))

            gate.members.add(PKS["drill"])
            got_unauth = len(gate.read(PKS["drill"]))
            check("收紧后：成员未认证仍读不到",
                  got_unauth == 0 and gate.gate(PKS["drill"]) == "auth-required:",
                  "got=%d reason=%s" % (got_unauth, gate.gate(PKS["drill"]) or "无"))

            gate.authenticate(PKS["drill"])
            gate.add_member(PKS["other"])
            gate.authenticate(PKS["other"])
            got = len(gate.read(PKS["drill"]))
            ok_w, reason = gate.write(PKS["drill"])
            check("收紧后：成员+认证可读可写", got >= 1 and ok_w,
                  "read=%d write=%s" % (got, ok_w))

            gate.remove_member(PKS["drill"])
            got = len(gate.read(PKS["drill"]))
            ok_w, reason = gate.write(PKS["drill"])
            check("吊销后：该成员立刻读不到", got == 0, "got=%d" % got)
            check("吊销后：该成员写不进（restricted:）",
                  (not ok_w) and reason == "restricted:", "reason=%s" % reason)
            check("吊销后：其他成员仍可读可写",
                  len(gate.read(PKS["other"])) >= 1 and gate.write(PKS["other"])[0],
                  "")

    # ---- 3) 回滚到 demo ---------------------------------------------------
    new_step("rollback", "回滚到 demo（cp .env.bak .env）")
    if not state["failed_step"]:
        if corrupt != "skip_rollback":
            # 模拟线上回滚动作：cp deploy/.env.bak-<ts> deploy/.env
            shutil.copyfile(backup, drill_env)
        rb_flags = read_four(drill_env)
        miss = diff_keys(rb_flags, DEMO)
        check("回滚后演练 .env 四键 == demo", not miss,
              ("不一致: " + ",".join(miss)) if miss else fmt(rb_flags))
        rc, fails = run_auth_check(root, drill_env)
        check("p4_auth_check.sh（回滚后 .env）rc=0", rc == 0,
              "rc=%d%s" % (rc, ("；" + " | ".join(fails)) if fails else ""))
        gate_flags = HARDENED if corrupt == "gate_not_restored" else rb_flags
        gate = RelayGate(gate_flags)
        got = len(gate.read(None))
        check("回滚后门禁：匿名读恢复（demo 预期行为）",
              got >= 1 and gate.gate(None) == "",
              "got=%d reason=%s" % (got, gate.gate(None) or "无"))

    ok = state["failed_step"] is None and all(s["ok"] for s in steps)
    return {
        "schema": SCHEMA,
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "root": str(root),
        "ok": ok,
        "failed_step": state["failed_step"],
        "steps": steps,
        "note": "本机模拟演练：不连线上、不改线上 .env/容器/真实密钥；线上切档与真实吊销仍由人执行（docs/m0-收紧档上线手册.md §3/§4）",
    }


def print_report(rep):
    tag = {"demo_baseline": "1/3 demo 基线",
           "cut_hardened": "2/3 切 hardened",
           "rollback": "3/3 回滚到 demo"}
    print("== 收紧档可回滚演练（本机模拟，不碰线上）==")
    print("   仓库根: %s" % rep["root"])
    for s in rep["steps"]:
        print("\n[%s] %s" % (tag.get(s["id"], s["id"]), s["title"]))
        for c in s["checks"]:
            print("  %s  %s%s" % ("PASS" if c["ok"] else "FAIL", c["name"],
                                   ("  " + c["detail"]) if c.get("detail") else ""))
    n_pass = sum(1 for s in rep["steps"] for c in s["checks"] if c["ok"])
    n_fail = sum(1 for s in rep["steps"] for c in s["checks"] if not c["ok"])
    print("\n== 汇总: PASS=%d FAIL=%d ==" % (n_pass, n_fail))
    if rep["ok"]:
        print("== 全部通过：切得过去、收得紧、退得回来（本机模拟）==")
        print("   线上切档 / 真实吊销仍由人执行：docs/m0-收紧档上线手册.md §3 / §4")
    else:
        print("== 有 FAIL：失败步骤 %s —— 先修再谈切线上 ==" % rep["failed_step"])


def _make_temp_root(root):
    """为自己造一份最小临时仓库副本（只含演练需要的只读输入）。"""
    tmp = Path(tempfile.mkdtemp(prefix="drill-selftest-root-"))
    shutil.copytree(Path(root) / "deploy", tmp / "deploy",
                    ignore=shutil.ignore_patterns(".env", ".env.bak-*"))
    (tmp / "docs").mkdir()
    shutil.copy2(Path(root) / "docs" / "p4-认证档位.md",
                 tmp / "docs" / "p4-认证档位.md")
    (tmp / "scripts").mkdir()
    shutil.copy2(Path(root) / "scripts" / "p4_auth_check.sh",
                 tmp / "scripts" / "p4_auth_check.sh")
    return tmp


def selftest(root):
    """反例自检：正例必须全绿；三种反例必须报红并指名失败步骤。"""
    cases = [
        ("正例：demo→hardened→回滚→demo", None, True, None),
        ("反例：半档模板（只换部分开关）", "half_profile", False, "cut_hardened"),
        ("反例：跳过回滚（.env 仍 hardened）", "skip_rollback", False, "rollback"),
        ("反例：回滚后门禁没恢复", "gate_not_restored", False, "rollback"),
    ]
    tmp_root = _make_temp_root(root)
    failed = 0
    try:
        for idx, (label, corrupt, want_ok, want_step) in enumerate(cases, 1):
            wd = Path(tempfile.mkdtemp(prefix="drill-selftest-work-"))
            try:
                rep = run_drill(tmp_root, wd, corrupt=corrupt)
            finally:
                shutil.rmtree(wd, ignore_errors=True)
            ok = (rep["ok"] == want_ok) and (rep["failed_step"] == want_step)
            if ok:
                print("  PASS  selftest %d/%d：%s（ok=%s failed_step=%s）"
                      % (idx, len(cases), label, rep["ok"], rep["failed_step"]))
            else:
                failed += 1
                print("  FAIL  selftest %d/%d：%s（期望 ok=%s step=%s，实际 ok=%s step=%s）"
                      % (idx, len(cases), label, want_ok, want_step,
                         rep["ok"], rep["failed_step"]), file=sys.stderr)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    if failed:
        print("[hardened_rollback_drill] selftest 失败：%d/%d" % (failed, len(cases)),
              file=sys.stderr)
        return 1
    print("[hardened_rollback_drill] selftest 全过：正例绿、反例红且指名失败步骤（%d 例）"
          % len(cases))
    return 0


def main(argv):
    if len(argv) < 2:
        print("用法: bash scripts/hardened_rollback_drill.sh [--json FILE] [--selftest]",
              file=sys.stderr)
        return 2
    root = Path(argv[1]).resolve()
    rest = argv[2:]
    json_out = ""
    selftest_mode = False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--selftest":
            selftest_mode = True
            i += 1
        elif arg == "--json":
            if i + 1 >= len(rest):
                print("用法错：--json 需要文件路径", file=sys.stderr)
                return 2
            json_out = rest[i + 1]
            i += 2
        elif arg in ("-h", "--help"):
            print("用法: bash scripts/hardened_rollback_drill.sh [--json FILE] [--selftest]")
            return 0
        else:
            print("用法错：不认识的参数 %s" % arg, file=sys.stderr)
            return 2

    if selftest_mode:
        return selftest(root)

    workdir = Path(tempfile.mkdtemp(prefix="hardened-drill-"))
    try:
        rep = run_drill(root, workdir)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    print_report(rep)
    if json_out:
        Path(json_out).write_text(
            json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("[hardened_rollback_drill] 报告：%s" % json_out)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
PY