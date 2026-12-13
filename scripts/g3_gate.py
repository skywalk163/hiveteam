#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G3 组门禁：五段一条线跑完，SKIP 不计 PASS。

    python3 scripts/g3_gate.py                     # 五段全跑
    python3 scripts/g3_gate.py --only 1,3          # 只跑指定段（调试用）
    python3 scripts/g3_gate.py --selftest          # 三处故意破坏，必须各自变红并指名段落
    python3 scripts/g3_gate.py --json              # 机器可读结果

退出码：0 全 PASS / 1 有 FAIL / 2 有 SKIP（或 selftest 里破坏没被抓到）。
判据只在本文件里；`scripts/g3_gate.sh` 只找解释器再 exec，不分叉。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY_SK = "0" * 63 + "5"
KEY_SK_B = "0" * 63 + "9"

SEGMENTS = [
    ("1", "外部 MCP 建→领→交→读全链，签名与审计可还原"),
    ("2", "同一 CLI 通路被两种客户端形态复用（generic 进程壳 + 替身），三类失败路径可复现"),
    ("3", "token 三类反例：越权 / 吊销 / 配额"),
    ("4", "conformance 核心用例全绿，报告可当发布证据"),
    ("5", "文档可照做：干净目录照抄快速开始"),
]


# ---------------------------------------------------------------- 基础设施
def sh(cmd, cwd=None, env=None, timeout=600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, text=True,
                          capture_output=True, timeout=timeout,
                          env=dict(os.environ, **(env or {})))


def hive_dir(root: Path) -> Path:
    sys.path.insert(0, str(root / "mcp"))
    import room_core  # noqa: F401
    kernel, _ = room_core.load_kernel()
    if kernel is None:
        raise RuntimeError("hive_store 不可用：G3 门禁要在仓库根或有 HIVE_DIR 的地方跑")
    return Path(kernel.__file__).parent


def last_json(text: str) -> dict:
    depth = 0
    start = -1
    for i, ch in enumerate(text or ""):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                blob = text[start:i + 1]
                try:
                    return json.loads(blob)
                except ValueError:
                    start = -1
    return {}


class Ctx:
    """一次门禁运行的全部临时物（不落仓、不碰生产）。"""

    def __init__(self, root: Path, tmp: Path):
        self.root = Path(root)
        self.tmp = Path(tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.rooms = self.tmp / "rooms"
        self.repo = self.tmp / "workrepo"
        self.art = self.tmp / "artifacts"
        self.wt = self.tmp / "wt"
        self.key_a = self.tmp / "a.hex"
        self.key_b = self.tmp / "b.hex"
        self.key_a.write_text(KEY_SK, encoding="utf-8")
        self.key_b.write_text(KEY_SK_B, encoding="utf-8")
        self.hive = hive_dir(self.root)
        sys.path.insert(0, str(self.root / "examples" / "mcp"))
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("# g3 gate demo repo\n", encoding="utf-8")
        self._git("-c", "user.name=g3", "-c", "user.email=g@g", "add", "-A")
        self._git("-c", "user.name=g3", "-c", "user.email=g@g", "commit", "-q", "-m", "init")

    def _git(self, *args):
        return sh(["git", *args], cwd=self.repo)

    @property
    def jr(self):
        import jsonrpc_min
        sys.path.insert(0, str(self.root / "examples" / "mcp"))
        import importlib
        return importlib.reload(jsonrpc_min)

    def server_cmd(self, agent="g3-client", key=None):
        return [sys.executable, str(self.root / "mcp" / "room_server.py"),
                "--agent", agent, "--key-file", str(key or self.key_a),
                "--rooms", "hiveteam", "--rooms-dir", str(self.rooms),
                "--hive-dir", str(self.hive)]

    def client(self, agent="g3-client", key=None):
        return self.jr.StdioClient(self.server_cmd(agent, key), cwd=str(self.root),
                                   env={"HIVE_DIR": str(self.hive)})

    def join_cmd(self, *extra, adapter="fake", agent="g3-worker"):
        return [sys.executable, str(self.root / "cli" / "join.py"),
                "--adapter", adapter, "--agent", agent, "--key-file", str(self.key_a),
                "--rooms", "hiveteam", "--rooms-dir", str(self.rooms),
                "--repo", str(self.repo), "--worktree-dir", str(self.wt),
                "--artifacts-dir", str(self.art), "--hive-dir", str(self.hive), *extra]

    def run_join(self, *extra, adapter="fake", agent="g3-worker", env_extra=None, timeout=240):
        return sh(self.join_cmd(*extra, adapter=adapter, agent=agent),
                  cwd=self.root, env=env_extra or {}, timeout=timeout)

    def audit_rows(self, room="hiveteam"):
        path = self.rooms / "rooms" / room / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def events(self, room="hiveteam"):
        path = self.rooms / "rooms" / room / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def create_card(self, c, title, body=""):
        return c.call("card_create", {"room": "hiveteam", "title": title, "body": body})["tid"]

    def card(self, c, tid):
        return c.call("room_get", {"room": "hiveteam", "tid": tid})["card"]


def seg_result(seg, ok, detail, extra=None, skip=False):
    """一段的结论。skip=True 表示「这一段没验成」，**不是绿**：
    既不算 PASS，也不当 FAIL——照 G1/G2 口径单独计数（退出码 2）。"""
    state = "SKIP" if skip else ("PASS" if ok else "FAIL")
    return {"seg": seg, "ok": bool(ok) and not skip, "state": state,
            "detail": detail, "extra": extra or {}}


# ---------------------------------------------------------------- ① MCP 全链
def seg1(ctx: Ctx):
    lines = []
    with ctx.client() as c:
        c.initialize()
        tools = [t["name"] for t in c.tools()]
        who = c.call("hiveteam_whoami", {})
        tid = ctx.create_card(c, "G3 门禁：外部客户端全链", "由 g3_gate 段① 建的真实卡")
        claim = c.call("card_claim", {"room": "hiveteam", "tid": tid})
        lease = claim.get("lease_id")
        sub = c.call("card_submit", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                     "summary": "段① 交活"})
        card = ctx.card(c, tid)
        audit = c.call("audit_tail", {"room": "hiveteam", "limit": 20})
        # 反例：没领卡就拿一个假租约交活，必须被拒（红线）
        tid2 = ctx.create_card(c, "G3 门禁：假租约必须被拒")
        denied = "未跑"
        try:
            c.call("card_submit", {"room": "hiveteam", "tid": tid2, "lease_id": "fake-lease"})
            denied = "假租约居然被接受"
        except Exception as exc:  # McpError
            denied = str(exc) or "被拒"
    lines.append("tools=%d（agent 视角不含 card_approve=%s）" %
                 (len(tools), "card_approve" not in tools))
    lines.append("建卡=%s 领卡=%s 交活=%s 卡状态=%s" %
                 (tid, lease, sub.get("idempotent", False), card.get("status")))
    rows = [r for r in ctx.audit_rows() if r.get("tool")]
    seen = {r["tool"] for r in rows}
    want = {"card_create", "card_claim", "card_submit", "room_get", "audit_tail"}
    missing = sorted(want - seen)
    hashed = all(len(str(r.get("params_sha256") or "")) == 64 and
                 len(str(r.get("result_sha256") or "")) == 64 for r in rows if r.get("tool"))
    tools_without_field = [r for r in rows if "tool" not in r]
    submit_row = next((r for r in rows if r.get("tool") == "card_submit"), {})
    restore_ok = bool(submit_row.get("actor")) and bool(submit_row.get("event_id"))
    sig = [e for e in ctx.events() if e.get("kind") == 45001]
    ev_tools = set()
    for e in sig:
        for tag in e.get("tags") or []:
            if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "tool":
                ev_tools.add(tag[1])
    lines.append("审计行=%d 覆盖工具=%s 参数/结果哈希齐全=%s 缺=%s" %
                 (len(rows), sorted(seen), hashed, missing or "无"))
    lines.append("签名事件(kind 45001)=%d 覆盖工具=%s" %
                 (len(sig), sorted(ev_tools)))
    lines.append("审计可还原：actor=%s tool=%s event_id=%s params=%s" %
                 (submit_row.get("actor"), submit_row.get("tool"),
                  str(submit_row.get("event_id"))[:12], json.dumps(submit_row.get("params"), ensure_ascii=False)[:80]))
    lines.append("假租约反例：%s" % denied)
    ok = (card.get("status") == "submitted" and not missing and hashed
          and not tools_without_field and restore_ok
          and {"card_create", "card_claim", "card_submit"} <= ev_tools
          and "card_approve" not in tools
          and "E_NO_LEASE" in denied)
    if not ok:
        return seg_result("1", False, "断言：建/领/交/读四件都要有签名事件与可还原审计行，假租约必须 E_NO_LEASE",
                          {"lines": lines})
    return seg_result("1", True, "四动作全链通，审计/tags 可还原，假租约被 E_NO_LEASE 拒", {"lines": lines})


# ---------------------------------------------------------------- ② Agent CLI
def seg2(ctx: Ctx):
    lines = []
    results = {}

    def new_card(title, body=""):
        with ctx.client(agent="g3-cardmaker") as c:
            c.initialize()
            return ctx.create_card(c, title, body)

    # 真跑 1：fake 适配器
    t1 = new_card("G3 门禁：fake 适配器干一张")
    r1 = ctx.run_join("--tid", t1, agent="g3-fake")
    with ctx.client(agent="g3-cardmaker") as c:
        c.initialize()
        st1 = ctx.card(c, t1)["status"]
    results["fake"] = (r1.returncode, st1)
    lines.append("fake 适配器：rc=%s 卡状态=%s" % (r1.returncode, st1))

    # 真跑 2：generic 适配器（bash -lc cat，真起进程、真交活；不是 --dry-run）
    t2 = new_card("G3 门禁：generic 适配器干一张")
    r2 = ctx.run_join("--tid", t2, adapter="generic", agent="g3-generic")
    with ctx.client(agent="g3-cardmaker") as c:
        c.initialize()
        st2 = ctx.card(c, t2)["status"]
    results["generic"] = (r2.returncode, st2)
    lines.append("generic 适配器：rc=%s 卡状态=%s" % (r2.returncode, st2))

    # 失败路径 1：超时（适配器睡 3s，超时 1s）
    t3 = new_card("G3 门禁：超时必须 block")
    r3 = ctx.run_join("--tid", t3, "--timeout", "1", agent="g3-timeout",
                      env_extra={"FAKE_AGENT_SLEEP": "3"}, timeout=120)
    lines.append("超时路径：rc=%s（期望 4）" % r3.returncode)

    # 失败路径 2：verify 红
    t4 = new_card("G3 门禁：verify 红不许交活", "```verify\nfalse\n```\n")
    r4 = ctx.run_join("--tid", t4, agent="g3-verify")
    lines.append("verify 红：rc=%s（期望 3）" % r4.returncode)

    # 失败路径 3：认证失败
    t5 = new_card("G3 门禁：认证失败")
    r5 = ctx.run_join("--tid", t5, agent="g3-auth", env_extra={"FAKE_AGENT_FAIL": "1"})
    lines.append("认证失败：rc=%s（期望 5）" % r5.returncode)

    ok = (results["fake"] == (0, "submitted") and results["generic"][0] == 0
          and results["generic"][1] in ("submitted", "done")
          and r3.returncode == 4 and r4.returncode == 3 and r5.returncode == 5)
    if not ok:
        return seg_result("2", False,
                          "断言：两个适配器真跑都要 0 且交活；超时 4 / verify 红 3 / 认证失败 5",
                          {"lines": lines, "rc": [r1.returncode, r2.returncode, r3.returncode,
                                                  r4.returncode, r5.returncode]})

    # 判据是「同一套 CLI 通路能被两种客户端形态复用」，不是「接了几家厂商 CLI」：
    # hiveteam 自己不提供模型，接哪家 agent 由使用方决定，把厂商 CLI 写进门禁会让门禁
    # 长期挂在别人的登录态上（gemini 未登录会挂起、trae 无无头模式）。
    # generic（进程壳，任何命令行工具都能接）与 fake（测试替身，专职验通路）已经覆盖
    # 建卡→领卡→跑→交活这条路，厂商 CLI 只作兼容性样例，不进组门禁。
    lines.append("客户端形态：generic（进程壳）+ fake（测试替身）复用同一通路；"
                 "厂商 CLI 不作判据（hiveteam 不提供模型，接谁由使用方决定）")
    return seg_result("2", True,
                      "两种客户端形态跑通同一 CLI 通路，三类失败各回各的退出码",
                      {"lines": lines})


# ---------------------------------------------------------------- ③ token 反例
def seg3(ctx: Ctx):
    dev = [sys.executable, str(ctx.root / "scripts" / "devtoken.py"), "--dir", str(ctx.tmp / "tokens")]
    lines = []
    err = ""
    pk_a = "a" * 64
    pk_b = "b" * 64
    token_file = ctx.tmp / "tok.txt"
    iss = sh(dev + ["issue", "--host", "g3-host", "--agents", "g3-agent",
                    "--rooms", "hiveteam", "--scopes", "room:read", "card:create",
                    "--token-out", str(token_file)])
    if iss.returncode != 0:
        return seg_result("3", False, "断言：能签发一把带房间白名单的 dev token", {"lines": [iss.stderr[-200:]]})
    token = token_file.read_text(encoding="utf-8").strip()

    cross = sh(dev + ["verify", "--token", token, "--agent", "g3-agent",
                      "--pubkey", pk_a, "--room", "other-room"])
    c1 = last_json(cross.stdout)
    lines.append("跨房间：http=%s reason=%s（期望 403 room_denied）" %
                 (c1.get("code"), c1.get("reason")))

    scope = sh(dev + ["verify", "--token", token, "--agent", "g3-agent",
                      "--pubkey", pk_a, "--scope", "card:approve"])
    c2 = last_json(scope.stdout)
    lines.append("越权 scope：http=%s reason=%s（期望 403 scope_denied）" %
                 (c2.get("code"), c2.get("reason")))

    rev = sh(dev + ["revoke", "--token-id", last_json(iss.stdout).get("token_id") or ""])
    after = sh(dev + ["verify", "--token", token, "--agent", "g3-agent", "--pubkey", pk_a,
                      "--no-touch"])
    c3 = last_json(after.stdout)
    lines.append("吊销后：http=%s reason=%s（期望 401 revoked；revoke rc=%s）" %
                 (c3.get("code"), c3.get("reason"), rev.returncode))

    # 配额：同一 pubkey 第 4 张被拒；另一个 pubkey 不受影响；被拒不落账
    lease_rc = []
    for i in range(1, 4):
        lease_rc.append(sh(dev + ["quota", "lease", "--pubkey", pk_a, "--room", "hiveteam",
                                  "--lease-id", "L%d" % i]))
    over = sh(dev + ["quota", "lease", "--pubkey", pk_a, "--room", "hiveteam",
                     "--lease-id", "L4", "--max-leases", "3"])
    c4 = last_json(over.stdout)
    other = sh(dev + ["quota", "lease", "--pubkey", pk_b, "--room", "hiveteam",
                      "--lease-id", "B1", "--max-leases", "3"])
    c5 = last_json(other.stdout)
    ledger = ctx.tmp / "tokens" / "quota_leases.jsonl"
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()] \
        if ledger.exists() else []
    lines.append("配额超限：ok=%s code=%s limit=%s used=%s（期望 False/E_QUOTA_EXCEEDED/max_leases/3）" %
                 (c4.get("ok"), c4.get("code"), c4.get("limit"), c4.get("used")))
    lines.append("按 pubkey 隔离：另一个 pubkey 领卡 ok=%s active=%s（期望 True/1）" %
                 (c5.get("ok"), c5.get("active")))
    lines.append("被拒不落账：台账行数=%d（期望 4 = 3+1，超限那次不写行）" % len(rows))
    denied = [r for r in ctx.audit_rows() if False]  # 占位：dev token 审计在 tokens/audit.jsonl
    taudit = ctx.tmp / "tokens" / "audit.jsonl"
    deny_rows = []
    if taudit.exists():
        deny_rows = [json.loads(x) for x in taudit.read_text(encoding="utf-8").splitlines()
                     if x.strip() and "denied" in x]
    lines.append("拒绝留痕：审计 denied 行=%d（清零造假不算，至少 1）" % len(deny_rows))

    ok = (c1.get("reason") == "room_denied" and c2.get("reason") == "scope_denied"
          and c3.get("reason") == "revoked" and c4.get("code") == "E_QUOTA_EXCEEDED"
          and c4.get("limit") == "max_leases" and c4.get("used") == 3
          and c5.get("ok") is True and c5.get("active") == 1
          and len(rows) == 4 and len(deny_rows) >= 1)
    if not ok:
        return seg_result("3", False,
                          "断言：越权/吊销/配额三类都要明确拒绝码，且被拒不落账、按 pubkey 隔离",
                          {"lines": lines})
    return seg_result("3", True, "三类反例分别 403 room_denied / 403 scope_denied / 401 revoked / 429 E_QUOTA_EXCEEDED",
                      {"lines": lines})


# ---------------------------------------------------------------- ④ conformance
def seg4(ctx: Ctx):
    rep_all = ctx.tmp / "conf-all.json"
    rep_a1 = ctx.tmp / "conf-mcp1.json"
    rep_a2 = ctx.tmp / "conf-mcp2.json"
    conf = [sys.executable, str(ctx.root / "scripts" / "conformance.py")]
    r_all = sh(conf + ["--target", "all", "--report", str(rep_all)], cwd=ctx.root, timeout=900,
               env={"HIVE_DIR": str(ctx.hive)})
    lines = ["全两目标：rc=%s" % r_all.returncode]
    report = {}
    if rep_all.exists():
        report = json.loads(rep_all.read_text(encoding="utf-8"))
    all_cases = list(report.get("cases") or [])
    for sub in report.get("reports") or []:
        all_cases.extend(sub.get("cases") or [])
    summary = report.get("summary") or {}
    lines.append("报告 schema=%s 合计=%s/%s 失败=%s" %
                 (report.get("schema"), summary.get("passed"), summary.get("total"),
                  summary.get("failed")))
    fields_ok = all(all(k in c for k in ("case", "expected", "actual", "evidence", "hint", "ok"))
                    for c in all_cases) and bool(all_cases)
    r1 = sh(conf + ["--target", "mcp", "--report", str(rep_a1)], cwd=ctx.root, timeout=600,
            env={"HIVE_DIR": str(ctx.hive)})
    r2 = sh(conf + ["--target", "mcp", "--report", str(rep_a2)], cwd=ctx.root, timeout=600,
            env={"HIVE_DIR": str(ctx.hive)})

    def shape(path):
        data = json.loads(path.read_text(encoding="utf-8"))
        return ([sorted(c.keys()) for c in data.get("cases") or []],
                [c.get("case") for c in data.get("cases") or []],
                sorted(data.keys()))

    same = rep_a1.exists() and rep_a2.exists() and shape(rep_a1) == shape(rep_a2)
    lines.append("两次 mcp 报告结构一致=%s（rc=%s/%s）" % (same, r1.returncode, r2.returncode))
    selftest = sh([sys.executable, str(ctx.root / "scripts" / "conformance.py"), "--selftest"],
                  cwd=ctx.root, timeout=300, env={"HIVE_DIR": str(ctx.hive)})
    lines.append("套件自检（含反例）=rc=%s" % selftest.returncode)
    ok = (r_all.returncode == 0 and summary.get("ok") is True and fields_ok
          and same and selftest.returncode == 0)
    if not ok:
        return seg_result("4", False,
                          "断言：conformance 两目标全绿、报告字段齐全且两次结构一致、反例自检绿",
                          {"lines": lines})
    return seg_result("4", True, "conformance all 全绿，报告字段齐全、两次结构一致、反例被判失败",
                      {"lines": lines})


# ---------------------------------------------------------------- ⑤ 文档可照做
def seg5(ctx: Ctx):
    lines = []
    check = sh([sys.executable, str(ctx.root / "scripts" / "g3_docs_check.py")], cwd=ctx.root)
    lines.append("文档判据：rc=%s" % check.returncode)
    if check.returncode != 0:
        lines.append((check.stdout or check.stderr)[-300:])

    clean = ctx.tmp / "clean"
    clean.mkdir()
    tar = ctx.tmp / "clean.tar"
    arch = sh(["git", "archive", "--format=tar", "-o", str(tar), "HEAD"], cwd=ctx.root)
    if arch.returncode != 0:
        return seg_result("5", False, "断言：能把当前 HEAD 导成干净目录",
                          {"lines": lines + ["git archive 失败：" + arch.stderr[-160:]]})
    untar = sh(["tar", "-xf", str(tar), "-C", str(clean)], cwd=ctx.root)
    lines.append("干净目录：解包 rc=%s 文件数=%d" %
                 (untar.returncode, len(list(clean.rglob("*")))))
    demo = sh([sys.executable, str(clean / "scripts" / "mcp_demo.py"), "--selftest"],
              cwd=clean, timeout=600, env={"HIVE_DIR": str(ctx.hive)})
    lines.append("干净目录照抄 §9.1 自证：rc=%s" % demo.returncode)
    if demo.returncode != 0:
        lines.append((demo.stdout or demo.stderr)[-300:])
    # 与 g3_docs_check.py 同范围：G3 自己产的文档 + examples/mcp。
    # 历史卡证据文档不改（卡面「不删改别人卡的历史证据」），它们的旧路径/bech32 前缀不算新泄漏。
    leaks = []
    scan = [p for p in (clean / "docs").glob("*.md")
            if "G3" in p.name or p.name in ("MCP接入.md", "AgentCLI接入.md", "安全模型.md")]
    scan += [p for p in (clean / "examples" / "mcp").rglob("*") if p.is_file()]
    for p in scan:
        if p.suffix not in (".md", ".json", ".py", ".sh"):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        for bad in ("/Users/", "nsec1", "token=hvt."):
            if bad in text:
                leaks.append("%s:%s" % (p.relative_to(clean), bad))
    lines.append("本机绝对路径/明文密钥泄漏（docs+examples）=%s" % (leaks[:5] or "无"))
    ok = check.returncode == 0 and demo.returncode == 0 and not leaks
    if not ok:
        return seg_result("5", False, "断言：文档判据绿 + 干净目录能照抄跑通 + 无绝对路径/明文密钥",
                          {"lines": lines})
    return seg_result("5", True, "文档判据绿，干净目录照 §9.1 照抄跑通，无绝对路径与明文密钥",
                      {"lines": lines})


RUNNERS = {"1": seg1, "2": seg2, "3": seg3, "4": seg4, "5": seg5}


# ---------------------------------------------------------------- 三处故意破坏
BREAKS = {
    "lease": ("①", "1",
              ("        claim = st.claim_info(tid)\n",
               "        claim = st.claim_info(tid)\n        return claim or {}\n"),
              "mcp/room_core.py"),
    "audit": ("①", "1", ('"tool": tool, "card": card,', '"card": card,'), "mcp/room_core.py"),
    "quota": ("③", "3",
              ("        active = [r for r in rows if r.get(\"pubkey\") == pubkey and not r.get(\"released_at\")]",
               "        active = [r for r in rows if not r.get(\"released_at\")]"),
              "scripts/devtoken.py"),
}


def apply_break(work: Path, name: str) -> None:
    seg, _sid, (old, new), rel = BREAKS[name]
    path = work / rel
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise RuntimeError("破坏点没找到（%s）：%s" % (name, rel))
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def selftest() -> int:
    # 破坏场景跑在临时 archive 目录（没有 .git，靠 git 反推内核会失败）：
    # 先把真实内核位置钉进 HIVE_DIR，子进程与 Ctx 都认它。
    os.environ.setdefault("HIVE_DIR", str(hive_dir(ROOT)))
    results = []
    for name in ("lease", "audit", "quota"):
        seg_no, sid, _repl, _rel = BREAKS[name]
        tmp = Path(tempfile.mkdtemp(prefix="g3gate-break-%s-" % name))
        try:
            work = tmp / "repo"
            work.mkdir()
            tar = tmp / "repo.tar"
            r = sh(["git", "archive", "--format=tar", "-o", str(tar), "HEAD"], cwd=ROOT)
            if r.returncode != 0:
                raise RuntimeError("git archive 失败：" + r.stderr[-120:])
            sh(["tar", "-xf", str(tar), "-C", str(work)])
            apply_break(work, name)
            ctx = Ctx(work, tmp / "run")
            try:
                res = RUNNERS[sid](ctx)
            except Exception as exc:  # 破坏让段内崩了，也是「红」——按 FAIL 记，不吞
                res = seg_result(sid, False, "断言：破坏后段内异常 %s: %s"
                                 % (type(exc).__name__, str(exc)[:120]))
            caught = (res["state"] == "FAIL") and ("断言" in res["detail"])
            results.append((name, seg_no, caught, res["detail"][:60]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    for name, seg_no, caught, detail in results:
        print("[selftest] 破坏 %-5s → 期望 %s 变红：%s（%s）" %
              (name, seg_no, "抓到" if caught else "没抓到", detail))
    if not all(caught for _n, _s, caught, _d in results):
        print("== selftest 失败：有破坏没被门禁抓到")
        return 2
    print("== selftest 全绿：三处破坏各自让门禁变红并指名段落")
    return 0


# ---------------------------------------------------------------- 主流程
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="G3 组门禁（五段）")
    parser.add_argument("--only", default="", help="只跑指定段，如 1,3")
    parser.add_argument("--selftest", action="store_true", help="三处故意破坏必须各自变红")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    parser.add_argument("--keep", action="store_true", help="保留临时目录")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    tmp = Path(tempfile.mkdtemp(prefix="g3gate-"))
    ctx = Ctx(ROOT, tmp)
    picked = [s.strip() for s in args.only.split(",") if s.strip()] or [s[0] for s in SEGMENTS]
    out = []
    t0 = time.time()
    try:
        for sid in picked:
            title = dict(SEGMENTS)[sid]
            try:
                res = RUNNERS[sid](ctx)
            except Exception as exc:  # 门禁自己崩了也算 FAIL，不吞
                res = seg_result(sid, False, "断言：段内异常 %s: %s" % (type(exc).__name__, exc))
            out.append(res)
            print("\n== 段 %s %s：%s" % (sid, title, res["state"]))
            for line in (res.get("extra") or {}).get("lines") or []:
                print("   " + line)
            if res["state"] == "FAIL":
                print("   断言：" + res["detail"])
                print("   复现：python3 scripts/g3_gate.py --only %s" % sid)
                print("   复位：rm -rf %s 后重跑（或 --keep 保留现场）" % tmp)
            elif res["state"] == "SKIP":
                print("   原因：" + res["detail"] + "（不计入 PASS）")
                print("   复现：python3 scripts/g3_gate.py --only %s" % sid)
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print("现场保留：%s" % tmp)

    passed = sum(1 for r in out if r["state"] == "PASS")
    failed = sum(1 for r in out if r["state"] == "FAIL")
    skipped = sum(1 for r in out if r["state"] == "SKIP")
    print("\n== G3 组门禁：%d/%d PASS · FAIL %d · SKIP %d，用时 %.1fs"
          % (passed, len(out), failed, skipped, time.time() - t0))
    if failed:
        code = 1
    elif skipped:
        code = 2        # 有段没验成：INCOMPLETE，不是绿
    else:
        code = 0 if passed == len(out) else 1
    if args.json:
        print(json.dumps({"segments": out, "passed": passed, "failed": failed,
                          "skipped": skipped, "total": len(out), "exit": code},
                         ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
