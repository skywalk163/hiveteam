#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G2 门禁：六段串测（T-0823）。

口径与 G1 一致，不另发明：

* 只有这一段真的绿了才记 **PASS**；缺文件、缺真实实录、缺环境一律记 **SKIP**，SKIP 不计入 PASS；
* 任一段 **FAIL** 立刻非零退出，打印「第几段 / 哪条断言 / 怎么复现/ 怎么复位」；
* 退出码 0 = 六段全 PASS；1 = 有 FAIL；2 = 有 SKIP 但无 FAIL（INCOMPLETE，不是绿）；
* 组状态只允许两种写法：`pass`（含真人样本）或 `machine-pass / human-pending`（写明谁在等）。
  **本门禁不接受 `human-waived`** —— 计划 §6.9 要求在 G2 门禁前补真人样本。

双入口：本文件是唯一权威；`scripts/g2_gate.sh` 只是找到 python3 后 exec 本文件，
不改判据、不吞退出码（Windows 上没有 bash 时用 python 入口，两边同一套判据）。

用法：
    python3 scripts/g2_gate.py                      # 跑六段
    python3 scripts/g2_gate.py --only 1,4            # 只跑指定段
    python3 scripts/g2_gate.py --json out.json       # 落机器可读报告
    python3 scripts/g2_gate.py --list                # 列段落定义
    python3 scripts/g2_gate.py --selftest            # 自检（含三处故意破坏，不碰浏览器/生产）
    python3 scripts/g2_gate.py --mutate loose_kind   # 在临时根上复现"放宽 kind 校验"→ 必须红

环境变量：PYTHON（默认 python3，需带 pytest）、G2_GATE_ROOT（覆盖仓根，自检/变异用）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SELF_DIR = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("G2_GATE_ROOT") or SELF_DIR.parent).resolve()
# 默认用「跑门禁的这个解释器」：它既然能跑门禁，pytest 就在同一个环境里，
# 不会出现「门禁跑起来了、段内却找不到 pytest」这种假红。
PYTHON = os.environ.get("PYTHON") or sys.executable or "python3"

SEGMENTS = [
    # id, 名称, 依赖文件（缺 = SKIP）, 复现命令
    (1, "协议冻结（T-0815：schema 版本 ↔ 辩论机制.md ↔ validate_contract）",
     ["contracts/debate.schema.json", "docs/辩论机制.md", "scripts/validate_contract.py"],
     "python3 scripts/validate_contract.py"),
    (2, "五轮 + 裁决归人（T-0817/T-0818：调度与投影全链）",
     ["tests/test_debate_runtime.py", "bridge/debate_runtime.py"],
     "python3 -m pytest -q tests/test_debate_runtime.py"),
    (3, "真实卡辩论实录可回放（T-0818：签名/幂等/异议不清空）",
     ["bridge/debate_runtime.py"],
     "python3 scripts/g2_gate.py --only 3"),
    (4, "技能链：注册 → 匹配 → 执行 → 证据复核（T-0820/T-0821/T-0822）",
     ["scripts/validate_skills.py", "runtime/skill_runner.py",
      "runtime/quality_metrics.py", "skills/contract-event-check/skill.json"],
     "python3 scripts/g2_gate.py --only 4"),
    (5, "辩论页回归（T-0819：视觉/键盘/XSS 反例）",
     ["tests/test_debate_view.py", "web/dashboard.html"],
     "python3 -m pytest -q tests/test_debate_view.py tests/test_dashboard_html.py"),
    (6, "新事件审计：签名/幂等/失败路径/未签名不入房",
     ["tests/test_audit_diff.py", "tests/test_relay_guard.py"],
     "python3 -m pytest -q tests/test_audit_diff.py tests/test_relay_guard.py"),
]

MUTATIONS = ("loose_kind", "sig_false", "no_whitelist")


class Fail(Exception):
    def __init__(self, assert_: str, repro: str, fix: str):
        self.assert_, self.repro, self.fix = assert_, repro, fix
        super().__init__(assert_)


def run(cmd, *, timeout=900, cwd=None):
    started = time.time()
    proc = subprocess.run(cmd, shell=isinstance(cmd, str), cwd=str(cwd or ROOT),
                          capture_output=True, text=True, timeout=timeout)
    return {"cmd": cmd, "code": proc.returncode,
            "out": (proc.stdout or "") + (proc.stderr or ""),
            "secs": round(time.time() - started, 1)}


_PYTEST_OK = None


def have_pytest() -> bool:
    """段内要用 pytest；本机没装就是「环境缺失」，照 G1 口径记 SKIP，不当 FAIL。"""
    global _PYTEST_OK
    if _PYTEST_OK is None:
        try:
            r = subprocess.run([PYTHON, "-m", "pytest", "--version"],
                               capture_output=True, text=True, timeout=60)
            _PYTEST_OK = r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            _PYTEST_OK = False
    return _PYTEST_OK


NO_PYTEST = ("本机 %s 没装 pytest（pip install pytest，或设 PYTHON=/path/to/python3）" % PYTHON)


def tail(text: str, n: int = 12) -> list:
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    return lines[-n:]


# ---------------- 第 1 段：协议冻结 ----------------

def seg1():
    schema = json.loads((ROOT / "contracts/debate.schema.json").read_text(encoding="utf-8"))
    title = str(schema.get("title", ""))
    doc = (ROOT / "docs/辩论机制.md").read_text(encoding="utf-8")
    m = re.search(r"debate\s+v(\d+)", title, re.I)
    if not m:
        raise Fail("schema title 里读不到 debate v<版本号>", "cat contracts/debate.schema.json",
                   "在 title 写清 `debate v0`")
    ver = "v" + m.group(1)
    if ver not in doc:
        raise Fail(f"schema 版本 {ver} 在 docs/辩论机制.md 里找不到（文档与契约脱钩）",
                   "grep -n 'v0' docs/辩论机制.md", "同步文档版本号，别只改一边")
    # 唯一权威表要点必须还在文档里：kind 恒为 45003，不新增 kind
    if "45003" not in doc:
        raise Fail("辩论机制.md 里没有 45003（kind 口径丢了）",
                   "grep -n 45003 docs/辩论机制.md", "补回 kind 恒为 45003 的说明")
    r = run([PYTHON, "scripts/validate_contract.py"])
    if r["code"] != 0:
        raise Fail("validate_contract.py 未通过", "python3 scripts/validate_contract.py",
                   "按输出逐条修契约/fixture，不要放宽校验器")
    if "contract v0 OK" not in r["out"]:
        raise Fail("校验器没有出 `contract v0 OK` 结论行", "python3 scripts/validate_contract.py",
                   "确认校验器把 debate v0 六事件也验了")
    return {"schema_version": ver, "out": tail(r["out"], 4)}


# ---------------- 第 2 段：五轮 + 裁决归人 ----------------

def seg2():
    if not have_pytest():
        return None, NO_PYTEST
    r = run([PYTHON, "-m", "pytest", "-q", "tests/test_debate_runtime.py"])
    if r["code"] != 0:
        raise Fail("辩论运行时用例未过（五轮/裁决归人/版本门之一红了）",
                   "python3 -m pytest -q tests/test_debate_runtime.py",
                   "按失败用例修 bridge/debate_runtime.py，别跳用例")
    if "passed" not in r["out"]:
        raise Fail("pytest 没有 passed 汇总行（可能被 -p no:cacheprovider 之类参数吞了）",
                   "python3 -m pytest -q tests/test_debate_runtime.py", "看完整输出")
    return {"out": tail(r["out"], 3)}


# ---------------- 第 3 段：真实卡实录 ----------------

def transcripts(results_root: Path) -> list:
    return sorted(p for p in results_root.glob("*/debate.jsonl") if p.is_file())


def check_transcript(path: Path) -> dict:
    rows = []
    for i, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rows.append(json.loads(raw))
        except ValueError as exc:
            raise Fail(f"{path}: 第 {i} 行不是合法 JSON（{exc}）",
                       f"python3 -c \"import json;[json.loads(l) for l in open('{path}')\"",
                       "实录只追加不改写；坏了从事件重放，不要手改")
    if not rows:
        raise Fail(f"{path}: 实录存在但一行都没有", "wc -l " + str(path), "补跑或删掉空文件")
    for row in rows:
        if row.get("sig_ok") is False:
            raise Fail(f"{path}: 有 sig_ok=false 的行进了实录（未签名内容不许入房）",
                       "grep -n '\"sig_ok\": false' " + str(path),
                       "把该行从实录剔除；投影器只该在拒绝路径上写它，不该落盘")
        if not str(row.get("idem") or "").strip():
            raise Fail(f"{path}: 有行缺 idem（无法去重）", "grep -c idem " + str(path),
                       "投影器每条都写 idem")
        if row.get("role") == "judge" and not str(row.get("pubkey") or "").strip():
            raise Fail(f"{path}: judge 行没有签名者公钥（裁决归人无法核对）",
                       "grep -n judge " + str(path), "裁决事件必须带 actor 公钥")
    keys = [(r.get("round"), r.get("role"), r.get("idem")) for r in rows]
    if len(set(keys)) != len(keys):
        raise Fail(f"{path}: (round, role, idem) 有重复行（去重失效）",
                   "python3 -c \"import collections,json;print(...)\"", "投影器按 idem 去重")
    kept = [r for r in rows if r.get("claim_ids") or r.get("refs")]
    if not kept:
        raise Fail(f"{path}: 所有行都没有 claim/refs（异议与引用被清空，回放不出上下文）",
                   "grep -c claim_ids " + str(path), "保留 claim_ids/refs 原样落盘")
    h = hashlib.sha256()
    for raw in path.read_text(encoding="utf-8").splitlines():
        h.update(raw.strip().encode())
    return {"file": str(path.relative_to(results_root.parent)), "rows": len(rows),
            "replay_sha256": h.hexdigest()[:16]}


def seg3():
    found = transcripts(ROOT / "results")
    if not found:
        return None, "尚无真实卡 debate.jsonl（需一张真卡以辩论模式走完 T-0818 链路）"
    info = [check_transcript(p) for p in found]
    return {"transcripts": info}, ""


# ---------------- 第 4 段：技能链 ----------------

def _neg_probe_no_whitelist(tmp: Path) -> None:
    """反例：manifest 声明 curl 时，运行时必须拒。白名单被关掉，这里就会绿 → 本段红。"""
    d = tmp / "probe"
    d.mkdir(parents=True)
    (d / "skill.json").write_text(json.dumps({
        "id": "probe", "version": "1.0.0", "capabilities": ["probe"],
        "inputs": {"type": "object", "properties": {}},
        "outputs": {"type": "object", "properties": {}, "required": []},
        "required_tools": ["python3", "curl"],
        "safety": {"network": False, "mutates": False, "executes": True, "human_review": True},
        "owner": "gate", "files_sha256": {},
        "evidence": {"docs": [], "verify": ['python3 -c "print(1)"', "curl http://example.com"]},
    }), encoding="utf-8")
    r = run([PYTHON, "runtime/skill_runner.py", "--skill", str(d)],
            cwd=ROOT)
    if r["code"] == 0:
        raise Fail("白名单反例没被拒：含 curl 的 manifest 竟然跑通了（白名单形同虚设）",
                   f"python3 runtime/skill_runner.py --skill {d}",
                   "恢复 runtime/skill_runner.py 的 TOOL_WHITELIST/NETWORK_TOOLS 判定")
    if "tool_denied" not in r["out"]:
        raise Fail("白名单反例被拒了，但失败分类不是 tool_denied（归因错）",
                   f"python3 runtime/skill_runner.py --skill {d}", "失败分类要对得上")


def seg4():
    r = run([PYTHON, "scripts/validate_skills.py"])
    if r["code"] != 0:
        raise Fail("技能注册表校验未过", "python3 scripts/validate_skills.py",
                   "按校验器输出修 skill.json，别改哈希白名单")
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for name in ("contract-event-check", "dashboard-release-check"):
            s = run([PYTHON, "runtime/skill_runner.py", "--skill", f"skills/{name}", "--selftest"])
            if s["code"] != 0:
                raise Fail(f"{name} 运行时自检未过（manifest/命令/白名单）",
                           f"python3 runtime/skill_runner.py --skill skills/{name} --selftest",
                           "修 manifest 或命令，别放宽白名单")
        out = tmp / "evidence"
        e = run([PYTHON, "runtime/skill_runner.py", "--skill", "skills/contract-event-check",
                 "--inputs", '{"task_id": "T-0823"}', "--out", str(out)])
        if e["code"] != 0:
            raise Fail("技能执行未跑通（证据包没落盘）",
                       "python3 runtime/skill_runner.py --skill skills/contract-event-check --out ...",
                       "按证据里的 stderr 摘要修技能")
        pack = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
        for k in ("skill", "idem", "sig", "steps", "output"):
            if not pack.get(k):
                raise Fail(f"证据包缺 {k}（不可复核）", "cat evidence.json", "补字段")
        _neg_probe_no_whitelist(tmp)
        m = run([PYTHON, "runtime/quality_metrics.py", str(out / "evidence.json")])
        if m["code"] != 0:
            raise Fail("质量指标算不出来", "python3 runtime/quality_metrics.py <evidence>",
                       "修 runtime/quality_metrics.py")
        first = [ln for ln in m["out"].splitlines() if "skill_success_rate" in ln]
        if first and "unknown" in first[0]:
            raise Fail("有证据却把 skill_success_rate 报成 unknown（数据没被读进去）",
                       "python3 runtime/quality_metrics.py <evidence>", "检查 load_records")
    return {"evidence_sha": hashlib.sha256(
        (out / "evidence.json").read_bytes()).hexdigest()[:16] if out.exists() else "",
        "metrics": tail(m["out"], 3)}


# ---------------- 第 5/6 段：pytest 段 ----------------

def _pytest_seg(files, what):
    if not have_pytest():
        return None, NO_PYTEST
    r = run([PYTHON, "-m", "pytest", "-q"] + list(files))
    if r["code"] != 0:
        raise Fail(f"{what} 用例未过", "python3 -m pytest -q " + " ".join(files),
                   "按失败用例修，别 skip")
    return {"out": tail(r["out"], 3)}


def seg5():
    return _pytest_seg(["tests/test_debate_view.py", "tests/test_dashboard_html.py"],
                       "辩论页回归")


def seg6():
    return _pytest_seg(["tests/test_audit_diff.py", "tests/test_relay_guard.py"],
                       "新事件审计")


RUNNERS = {1: seg1, 2: seg2, 3: seg3, 4: seg4, 5: seg5, 6: seg6}


# ---------------- 汇总 ----------------

def summarize(states):
    """states: [(id, 'PASS'|'FAIL'|'SKIP', ...)] → (code, text)。空 → 2（什么都没验不算绿）。"""
    n = len(states)
    p = sum(1 for s in states if s[1] == "PASS")
    f = sum(1 for s in states if s[1] == "FAIL")
    k = sum(1 for s in states if s[1] == "SKIP")
    code = 1 if f else (0 if n and k == 0 else 2)
    verb = ("FAIL（有 %d 段红，SKIP 也不能抵）" % f if f else
            ("INCOMPLETE（%d 段 SKIP，不计入 PASS；未绿就是未绿）" % k if k else
             ("PASS（六段全绿）" if n == 6 else "PARTIAL（只跑了 %d 段，本次不当全绿）" % n)))
    text = "统计：%d 段参与 · PASS %d · FAIL %d · SKIP %d\n结论：%s" % (n, p, f, k, verb)
    if n and n != 6 and not f and not k and code == 0:
        code = 2  # 只跑了部分段，不给"全绿"
    return code, text


def gate(only=None):
    results, states = [], []
    for sid, name, need, repro in SEGMENTS:
        if only and sid not in only:
            continue
        missing = [f for f in need if not (ROOT / f).exists()]
        if missing:
            states.append((sid, "SKIP", f"{missing[0]} 不在本树（对应卡未合入）"))
            results.append({"id": sid, "name": name, "state": "SKIP",
                            "reason": f"{missing[0]} 不在本树", "repro": repro})
            continue
        started = time.time()
        try:
            detail = RUNNERS[sid]()
            if isinstance(detail, tuple) and detail[0] is None:
                states.append((sid, "SKIP", detail[1]))
                results.append({"id": sid, "name": name, "state": "SKIP",
                                "reason": detail[1], "repro": repro})
                continue
            states.append((sid, "PASS", ""))
            results.append({"id": sid, "name": name, "state": "PASS",
                            "detail": detail, "secs": round(time.time() - started, 1),
                            "repro": repro})
        except Fail as exc:
            states.append((sid, "FAIL", exc.assert_))
            results.append({"id": sid, "name": name, "state": "FAIL",
                            "assert": exc.assert_, "fix": exc.fix,
                            "secs": round(time.time() - started, 1), "repro": exc.repro})
        except Exception as exc:  # noqa: BLE001 - 门禁自身异常也是红，不能吞
            states.append((sid, "FAIL", f"门禁自身异常：{type(exc).__name__}: {exc}"))
            results.append({"id": sid, "name": name, "state": "FAIL",
                            "assert": f"门禁自身异常：{type(exc).__name__}: {exc}",
                            "fix": "修门禁脚本本身；异常不等于环境缺失",
                            "secs": round(time.time() - started, 1), "repro": repro})
    code, text = summarize(states)
    return code, text, results


def render(results, text):
    out = []
    for r in results:
        line = f"{r['state']} [{r['id']}] {r['name']}"
        out.append(line)
        if r["state"] == "FAIL":
            out.append(f"     断言：{r['assert']}")
            out.append(f"     复现：{r['repro']}")
            out.append(f"     复位：{r.get('fix', '')}")
        elif r["state"] == "SKIP":
            out.append(f"     原因：{r['reason']}（不计入 PASS）")
            out.append(f"     复现：{r['repro']}")
    out.append("")
    out.append(text)
    out.append("组状态写法：`pass`（含真人样本）或 `machine-pass / human-pending`（写明谁在等）；"
               "不接受 `human-waived`。")
    return "\n".join(out)


# ---------------- 自检 + 变异 ----------------

def _symlink_rest(src: Path, dst: Path, skip):
    for entry in src.iterdir():
        if entry.name in skip or entry.name in {".git", "__pycache__"}:
            continue
        try:
            (dst / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        except OSError:
            pass


def mutated_root(kind: str) -> Path:
    """搭一个临时根：除了被破坏的那几处，其余全软链到真仓。"""
    tmp = Path(tempfile.mkdtemp(prefix=f"g2gate-{kind}-"))
    if kind == "loose_kind":
        # 破坏 1：放宽 schema 的 kind 校验 —— 塞进一个 45005 分型
        _symlink_rest(ROOT, tmp, skip={"contracts"})
        shutil.copytree(ROOT / "contracts", tmp / "contracts")
        sp = tmp / "contracts/debate.schema.json"
        # 真破坏有两个动作：schema 里不再钉死 45003（放宽），fixture 里塞一个 45005 事件
        data = json.loads(sp.read_text(encoding="utf-8"))
        text = json.dumps(data, ensure_ascii=False)
        text = text.replace('"const": 45003', '"enum": [45003, 45005]')
        sp.write_text(text, encoding="utf-8")
        fixtures = sorted((tmp / "contracts" / "fixtures" / "debate").glob("*.json"))
        hit = None
        for fp in fixtures:
            body = fp.read_text(encoding="utf-8")
            if '"kind": 45003' in body:
                fp.write_text(body.replace('"kind": 45003', '"kind": 45005'), encoding="utf-8")
                hit = fp
                break
        if hit is None:
            raise SystemExit("loose_kind 变异：没有 kind=45003 的 debate fixture，构造不出反例")
        if "45003" not in sp.read_text(encoding="utf-8"):
            raise SystemExit("loose_kind 变异：schema 里的 45003 已被替换掉，变异过头")
    elif kind == "sig_false":
        # 破坏 2：把 sig_ok=false 的行放进实录
        _symlink_rest(ROOT, tmp, skip={"results"})
        d = tmp / "results" / "T-9999"
        d.mkdir(parents=True)
        (d / "debate.jsonl").write_text(json.dumps({
            "round": 3, "role": "challenger", "pubkey": "deadbeef",
            "claim_ids": [], "refs": [], "idem": "debate:T-9999:3:challenger:1",
            "ts": 0, "sig_ok": False}, ensure_ascii=False) + "\n", encoding="utf-8")
    elif kind == "no_whitelist":
        # 破坏 3：关掉技能白名单
        _symlink_rest(ROOT, tmp, skip={"runtime"})
        (tmp / "runtime").mkdir()
        for p in (ROOT / "runtime").iterdir():
            if p.name == "skill_runner.py":
                src = p.read_text(encoding="utf-8")
                src = src.replace('TOOL_WHITELIST = {"python3", "pytest", "node", "bash", "git"}',
                                  "TOOL_WHITELIST = {'python3', 'pytest', 'node', 'bash', "
                                  "'git', 'curl', 'wget'}")
                before = src
                src = src.replace("NETWORK_TOOLS = {\"curl\", \"wget\", \"ssh\", \"scp\", "
                                  "\"nc\", \"ftp\"}", "NETWORK_TOOLS = set()")
                if src == before:
                    raise SystemExit("no_whitelist 变异：没替换到 NETWORK_TOOLS，变异无效")
                (tmp / "runtime" / "skill_runner.py").write_text(src, encoding="utf-8")
            else:
                (tmp / "runtime" / p.name).symlink_to(p)
    else:
        raise SystemExit(f"未知变异：{kind}（可选 {', '.join(MUTATIONS)}）")
    return tmp


def run_mutation(kind: str) -> int:
    tmp = mutated_root(kind)
    env = dict(os.environ, G2_GATE_ROOT=str(tmp), PYTHON=PYTHON)
    seg = {"loose_kind": "1", "sig_false": "3", "no_whitelist": "4"}[kind]
    r = subprocess.run([PYTHON, str(SELF_DIR / "g2_gate.py"), "--only", seg],
                       cwd=str(tmp), env=env, capture_output=True, text=True)
    ok = r.returncode == 1 and "FAIL [" + seg + "]" in r.stdout
    print(f"变异 {kind} → 第 {seg} 段{'红（符合预期）' if ok else '没红（门禁有洞）'}")
    print(tail(r.stdout, 6) and "\n".join(tail(r.stdout, 6)))
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if ok else 1


def selftest() -> int:
    ok = bad = 0

    def good(msg):
        nonlocal ok
        ok += 1
        print(f"ok   {msg}")

    def no(msg):
        nonlocal bad
        bad += 1
        print(f"NO   {msg}")

    # 1. 段落定义齐全、复现命令都在
    if len(SEGMENTS) == 6 and [s[0] for s in SEGMENTS] == [1, 2, 3, 4, 5, 6]:
        good("六段齐全（编号 1..6）")
    else:
        no("段落定义不齐")
    if all(s[3].strip() for s in SEGMENTS):
        good("每段都有复现命令")
    else:
        no("有段落缺复现命令")

    # 2. 汇总口径
    if summarize([(1, "PASS")])[0] == 2:
        good("只跑部分段 → 2（不当全绿）")
    else:
        no("只跑部分段却给了 0")
    if summarize([(i, "PASS") for i in range(1, 7)])[0] == 0:
        good("六段全 PASS → 0")
    else:
        no("六段全 PASS 却不是 0")
    if summarize([(1, "PASS"), (2, "SKIP"), (3, "PASS")])[0] == 2:
        good("有 SKIP → 2（INCOMPLETE）")
    else:
        no("SKIP 被当绿")
    if summarize([(1, "SKIP"), (2, "FAIL")])[0] == 1:
        good("SKIP + FAIL → 仍 FAIL")
    else:
        no("SKIP 盖住了 FAIL")
    if summarize([])[0] == 2:
        good("空结果 → 2")
    else:
        no("空结果给了 0")

    # 3. 失败必须带断言/复现/复位
    code, text, results = gate(only=set())
    if code in (0, 1, 2) and len(results) == 6:
        good(f"六段真跑一遍：退出码 {code}，逐段有结论")
    else:
        no("六段没跑齐")
    fails = [r for r in results if r["state"] == "FAIL"]
    if all(r.get("assert") and r.get("repro") and r.get("fix") for r in fails):
        good("FAIL 段落都带断言/复现/复位")
    else:
        no("有 FAIL 段缺归因")

    # 4. 三处故意破坏必须红，且指名段落
    for kind in MUTATIONS:
        if run_mutation(kind) == 0:
            good(f"故意破坏 {kind} → 门禁红并指名段落")
        else:
            no(f"故意破坏 {kind} 没被抓住")

    # 5. 口径不许出现 human-waived
    if "human-waived" not in render(results, text).replace("不接受 `human-waived`", ""):
        good("组状态口径不写 human-waived")
    else:
        no("输出里出现了 human-waived 状态")

    print(f"\n自检：{ok} 项通过，{bad} 项失败")
    return 0 if bad == 0 else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G2 门禁：六段串测（SKIP 不计入 PASS）")
    ap.add_argument("--only", default="", help="只跑指定段，如 1,4")
    ap.add_argument("--json", default="", help="机器可读报告输出路径")
    ap.add_argument("--list", action="store_true", help="只列段落定义")
    ap.add_argument("--selftest", action="store_true", help="自检（含三处故意破坏）")
    ap.add_argument("--mutate", default="", choices=["", *MUTATIONS],
                    help="在临时根上复现一处破坏，验证门禁会红")
    args = ap.parse_args(argv)

    if args.list:
        for sid, name, need, repro in SEGMENTS:
            print(f"{sid}|{name}|{','.join(need)}|{repro}")
        return 0
    if args.selftest:
        return selftest()
    if args.mutate:
        return run_mutation(args.mutate)

    only = {int(x) for x in re.findall(r"\d+", args.only)} if args.only else None
    code, text, results = gate(only=only)
    print(render(results, text))
    if args.json:
        Path(args.json).write_text(json.dumps(
            {"root": str(ROOT), "exit": code, "segments": results,
             "rule": "SKIP 不计入 PASS；组状态不接受 human-waived"},
            ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n报告：{args.json}")
    return code


if __name__ == "__main__":
    sys.exit(main())
