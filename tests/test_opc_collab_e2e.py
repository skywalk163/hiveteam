# -*- coding: utf-8 -*-
"""OPC-Agent 协作四件套端到端回归（T-0915）。

跑法：
    python -m pytest -q tests/test_opc_collab_e2e.py \
        tests/test_permissions.py tests/test_collab_channel.py \
        tests/test_splits.py tests/test_readonly_onboarding.py

全部离线，只用 keys.generate_secret() 临时钥，不联网、不写业务文件。
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from comms import collab as C
from comms import envelope as E
from comms import keys
from comms import onboarding as O
from governance import permissions as P
from governance import splits as S

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "scripts" / "opc_collab_demo.py"
DIGEST1 = "1" * 64
DIGEST2 = "2" * 64

# 两个 OPC 人钥 + 四个角色 agent 钥（模块加载时一次性临时生成）
A_HUMAN_SK = keys.generate_secret()
B_HUMAN_SK = keys.generate_secret()
A_HUMAN_PK = keys.pubkey_from_secret(A_HUMAN_SK)
B_HUMAN_PK = keys.pubkey_from_secret(B_HUMAN_SK)

ACQ_SK = keys.generate_secret()
DEL_SK = keys.generate_secret()
REV_SK = keys.generate_secret()
RES_SK = keys.generate_secret()
ACQ_PK = keys.pubkey_from_secret(ACQ_SK)
DEL_PK = keys.pubkey_from_secret(DEL_SK)
REV_PK = keys.pubkey_from_secret(REV_SK)
RES_PK = keys.pubkey_from_secret(RES_SK)


def _agents_by_party():
    return {
        A_HUMAN_PK: [ACQ_PK, REV_PK],
        B_HUMAN_PK: [DEL_PK, RES_PK],
    }


def _chain():
    """A 派发 → B 交付（带 digest）→ A 请求变更 → B 确认变更。"""
    th = C.new_thread_id()
    e1 = C.build_event(ACQ_SK, type="dispatch", thread=th, seq=1,
                       from_party=A_HUMAN_PK, to_party=B_HUMAN_PK,
                       role="acquisition", task_ref="T-0915",
                       prev=C.GENESIS, note="派发联调任务")
    e2 = C.build_event(DEL_SK, type="delivery", thread=th, seq=2,
                       from_party=B_HUMAN_PK, to_party=A_HUMAN_PK,
                       role="delivery", task_ref="T-0915",
                       prev=e1["id"], artifact_digest=DIGEST1,
                       note="交付 v1")
    e3 = C.build_event(ACQ_SK, type="change_request", thread=th, seq=3,
                       from_party=A_HUMAN_PK, to_party=B_HUMAN_PK,
                       role="acquisition", task_ref="T-0915",
                       prev=e2["id"], note="补充验收项")
    e4 = C.build_event(DEL_SK, type="change_accept", thread=th, seq=4,
                       from_party=B_HUMAN_PK, to_party=A_HUMAN_PK,
                       role="delivery", task_ref="T-0915",
                       prev=e3["id"], note="确认变更")
    return th, [e1, e2, e3, e4]


def _config():
    return {
        "schema": P.CONFIG_SCHEMA,
        "human_pubkeys": [A_HUMAN_PK, B_HUMAN_PK],
        "operations": dict(P.DEFAULT_OPERATIONS),
        "approval_ttl": 3600,
    }


def _run_demo(*args):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(DEMO), *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180)


# -- 1. 完整链路：协作链 + 导出复验 ------------------------------------------

def test_full_chain_ledger_complete_and_audit_ok():
    th, evs = _chain()
    ledger = C.CollabLedger(agents_by_party=_agents_by_party())
    for ev in evs:
        ledger.append(ev)
    exported = ledger.export(th)
    assert exported["complete"] is True
    assert exported["thread"] == th
    assert [e["id"] for e in exported["events"]] == [e["id"] for e in evs]
    assert ledger.pending_change(th) is None

    audit = C.audit_events(exported["events"], agents_by_party=_agents_by_party())
    assert audit["ok"] is True
    assert audit["problems"] == []
    assert audit["threads"][th]["ok"] is True
    assert audit["threads"][th]["complete"] is True


def test_audit_rejects_delivery_without_dispatch():
    th = C.new_thread_id()
    orphan = C.build_event(DEL_SK, type="delivery", thread=th, seq=1,
                           from_party=B_HUMAN_PK, to_party=A_HUMAN_PK,
                           role="delivery", task_ref="T-0915",
                           prev=C.GENESIS, artifact_digest=DIGEST1)
    audit = C.audit_events([orphan], agents_by_party=_agents_by_party())
    assert audit["ok"] is False
    problems = audit["threads"][th]["problems"]
    assert any("missing_dispatch" in p for p in problems), problems


def test_change_accept_without_change_request_audit_not_ok():
    th = C.new_thread_id()
    e1 = C.build_event(ACQ_SK, type="dispatch", thread=th, seq=1,
                       from_party=A_HUMAN_PK, to_party=B_HUMAN_PK,
                       role="acquisition", task_ref="T-0915", prev=C.GENESIS)
    e2 = C.build_event(DEL_SK, type="delivery", thread=th, seq=2,
                       from_party=B_HUMAN_PK, to_party=A_HUMAN_PK,
                       role="delivery", task_ref="T-0915",
                       prev=e1["id"], artifact_digest=DIGEST1)
    e3 = C.build_event(DEL_SK, type="change_accept", thread=th, seq=3,
                       from_party=B_HUMAN_PK, to_party=A_HUMAN_PK,
                       role="delivery", task_ref="T-0915", prev=e2["id"])
    audit = C.audit_events([e1, e2, e3], agents_by_party=_agents_by_party())
    assert audit["ok"] is False
    joined = " ".join(audit["threads"][th]["problems"])
    assert "missing_change_request" in joined or "no_pending_change" in joined


def test_change_request_can_only_be_confirmed_by_counterparty():
    th, evs = _chain()
    ledger = C.CollabLedger(agents_by_party=_agents_by_party())
    for e in evs[:3]:
        ledger.append(e)
    assert ledger.pending_change(th) is not None
    assert ledger.is_complete(th) is False

    # 请求方（A）不能自己确认自己的变更请求
    self_accept = C.build_event(ACQ_SK, type="change_accept", thread=th, seq=4,
                                from_party=A_HUMAN_PK, to_party=B_HUMAN_PK,
                                role="acquisition", task_ref="T-0915",
                                prev=evs[2]["id"], note="我自己确认")
    with pytest.raises(C.CollabError) as ei:
        ledger.append(self_accept)
    assert "self_confirm_forbidden" in str(ei.value)

    ledger.append(evs[3])
    assert ledger.pending_change(th) is None
    assert ledger.is_complete(th) is True


# -- 2. 只读协作起步：人批前不能派、人批后只派一次 ---------------------------

def _gateway():
    return O.ReadOnlyGateway(allowed_peers=[ACQ_PK],
                             human_pubkeys=[B_HUMAN_PK], mode="read_only")


def _delegate():
    return E.build_envelope(
        secret=ACQ_SK, envelope_type="delegate", to=[DEL_PK],
        body={"text": "只读协作回归任务", "task": "T-0915"},
        subject="只读联调")


def test_readonly_unapproved_cannot_dispatch_human_approved_dispatches_once():
    gw = _gateway()
    ev = _delegate()
    rec = gw.submit_inbound(ev)
    assert rec["status"] == "pending_human"
    assert gw.dispatched == []

    with pytest.raises(O.OnboardingError) as ei:
        gw.dispatch_to_worker(rec["record_id"])
    assert ei.value.code == O.ERR_NOT_APPROVED
    assert gw.dispatched == []

    ap = gw.approve_intake(rec["record_id"], approver_secret=B_HUMAN_SK)
    assert ap["approver"] == B_HUMAN_PK
    out = gw.dispatch_to_worker(rec["record_id"])
    assert out["basis"] == "human_approval"
    assert len(gw.dispatched) == 1

    with pytest.raises(O.OnboardingError) as ei2:
        gw.dispatch_to_worker(rec["record_id"])
    assert ei2.value.code == O.ERR_ALREADY_DISPATCHED
    assert len(gw.dispatched) == 1


def test_readonly_agent_key_cannot_approve_and_output_is_one_way_result():
    gw = _gateway()
    rec = gw.submit_inbound(_delegate())
    with pytest.raises(O.OnboardingError) as ei:
        gw.approve_intake(rec["record_id"], approver_secret=DEL_SK)
    assert ei.value.code == O.ERR_APPROVER_NOT_HUMAN
    assert rec["approvals"] == []

    gw.approve_intake(rec["record_id"], approver_secret=B_HUMAN_SK)
    gw.dispatch_to_worker(rec["record_id"])
    evt = gw.export_output(secret=DEL_SK, to_peer=ACQ_PK,
                           thread=rec["thread"], reply_to=rec["event_id"],
                           body={"status": "ok", "text": "只读输出"})
    env = E.parse_envelope(evt)
    assert env.type == "result"
    assert env.sender == DEL_PK
    assert len(gw.outbound) == 1


# -- 3. 分润角色绑定：四元组 / 精确分配 / 证据调权 v2 不改 v1 ----------------

def _bindings():
    return {
        "acquisition": {"agent_pubkey": ACQ_PK, "opc_pubkey": A_HUMAN_PK},
        "delivery": {"agent_pubkey": DEL_PK, "opc_pubkey": B_HUMAN_PK},
        "review": {"agent_pubkey": REV_PK, "opc_pubkey": A_HUMAN_PK},
        "reserve": {"agent_pubkey": RES_PK, "opc_pubkey": B_HUMAN_PK},
    }


def test_split_plan_quadruple_allocation_exact_and_adjust_v2_keeps_v1():
    plan = S.new_plan("deal-e2e-001", _bindings(), created_at=1700000000)
    assert S.validate_plan(plan) == []
    shares = {r["role"]: r["share_bp"] for r in plan["roles"]}
    assert shares == {"acquisition": 2000, "delivery": 5500,
                      "review": 1500, "reserve": 1000}
    for row in plan["roles"]:
        assert set(row) == {"role", "agent_pubkey", "opc_pubkey", "share_bp"}

    for base in (100000, 100001, 7):
        alloc = S.compute_allocation(plan, base)
        assert alloc["total_minor"] == base
        assert sum(x["amount_minor"] for x in alloc["lines"]) == base
        assert all(x["amount_minor"] >= 0 for x in alloc["lines"])

    old_snapshot = copy.deepcopy(plan)
    evidence = ["collab-event:" + "e" * 64, "artifact:" + DIGEST1]
    v2 = S.adjust_plan(plan, {"delivery": 6000, "review": 1000},
                       reason="按交付记录调权",
                       evidence_refs=evidence,
                       approver=A_HUMAN_PK, adjusted_at=1700000100)
    assert plan == old_snapshot, "调权不能原地改旧版"
    assert v2["version"] == 2 and plan["version"] == 1
    assert len(v2["history"]) == 1
    assert v2["history"][0]["evidence_refs"] == evidence
    assert {r["role"]: r["share_bp"] for r in v2["roles"]} == {
        "acquisition": 2000, "delivery": 6000, "review": 1000, "reserve": 1000}
    assert S.validate_plan(v2) == []
    alloc2 = S.compute_allocation(v2, 100000)
    assert alloc2["version"] == 2
    assert alloc2["total_minor"] == 100000
    assert sum(x["amount_minor"] for x in alloc2["lines"]) == 100000


def test_split_trigger_gate_requires_two_distinct_human_approvals():
    cfg = _config()
    now = 1900000000
    digest = P.action_digest_of({"op": S.SETTLEMENT_OP, "deal_id": "deal-e2e-001",
                                 "version": 2, "base_amount_minor": 100000})
    ap_a = P.build_approval(op=S.SETTLEMENT_OP, action_digest=digest,
                            approver_secret=A_HUMAN_SK, issued_at=now, ttl=3600)
    ap_b = P.build_approval(op=S.SETTLEMENT_OP, action_digest=digest,
                            approver_secret=B_HUMAN_SK, issued_at=now, ttl=3600)
    ap_agent = P.build_approval(op=S.SETTLEMENT_OP, action_digest=digest,
                                approver_secret=ACQ_SK, issued_at=now, ttl=3600)

    d0 = P.decide(S.SETTLEMENT_OP, action_digest=digest, config=cfg, now=now + 10)
    d1 = P.decide(S.SETTLEMENT_OP, action_digest=digest, approvals=[ap_a],
                  config=cfg, now=now + 10)
    d_agent = P.decide(S.SETTLEMENT_OP, action_digest=digest,
                       approvals=[ap_a, ap_agent], config=cfg, now=now + 10)
    d_dup = P.decide(S.SETTLEMENT_OP, action_digest=digest,
                     approvals=[ap_a, ap_a], config=cfg, now=now + 10)
    assert d0.allowed is False and d1.allowed is False
    assert d_agent.allowed is False and d_dup.allowed is False

    d2 = P.decide(S.SETTLEMENT_OP, action_digest=digest,
                  approvals=[ap_a, ap_b], config=cfg, now=now + 10)
    assert d2.allowed is True
    assert d2.tier == P.TIER_DUAL and d2.required == 2
    assert set(d2.valid_approvers) == {A_HUMAN_PK, B_HUMAN_PK}


# -- 4. 演示脚本 CLI ---------------------------------------------------------

def test_demo_json_subprocess_exit_zero_and_stable_summary():
    proc = _run_demo("--json")
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert set(summary) == {"ok", "steps", "ledger", "split", "gates"}
    assert summary["ok"] is True
    assert summary["steps"], "steps 不能为空"
    assert all(s["ok"] is True for s in summary["steps"])
    assert [s["name"] for s in summary["steps"]] == [
        "permissions", "collab_ledger", "readonly_onboarding",
        "splits", "split_trigger_gate"]

    ledger = summary["ledger"]
    assert set(ledger) == {"thread", "complete", "event_ids"}
    assert ledger["complete"] is True and len(ledger["event_ids"]) == 4

    split = summary["split"]
    assert set(split) == {"base_amount_minor", "lines", "version"}
    assert split["base_amount_minor"] == 100000
    assert split["version"] == 2
    assert len(split["lines"]) == 4
    assert sum(x["amount_minor"] for x in split["lines"]) == 100000

    gates = summary["gates"]
    assert gates == {"l1": True, "l2": True, "l3_one": False, "l3_two": True}

    # 不输出私钥：不应出现 secret 字样；临时私钥也不在输出里
    assert "secret" not in proc.stdout.lower()
    text = proc.stdout + proc.stderr
    for _name, sk in (("a", A_HUMAN_SK), ("b", B_HUMAN_SK)):
        assert sk not in text


def test_demo_human_output_exit_zero():
    proc = _run_demo()
    assert proc.returncode == 0, proc.stderr
    assert "permissions" in proc.stdout
    assert "collab_ledger" in proc.stdout
    assert "PASS" in proc.stdout
    assert "secret" not in proc.stdout.lower()


def test_importing_four_modules_has_no_network_or_disk_side_effects(tmp_path):
    probe = (
        "import socket\n"
        "def _blocked(*a, **k):\n"
        "    raise AssertionError('network used during import')\n"
        "socket.socket.connect = _blocked\n"
        "socket.create_connection = _blocked\n"
        "socket.getaddrinfo = _blocked\n"
        "import governance.permissions\n"
        "import comms.collab\n"
        "import governance.splits\n"
        "import comms.onboarding\n"
        "print('ok')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run([sys.executable, "-c", probe], cwd=str(tmp_path),
                          env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"
    assert list(tmp_path.iterdir()) == [], "import 不应在 cwd 写文件"


def test_overview_doc_readme_changelog_are_indexed():
    overview = ROOT / "docs" / "OPC-Agent协作总览.md"
    assert overview.exists()
    text = overview.read_text(encoding="utf-8")
    for needle in (
        "docs/权限分层刹车.md",
        "docs/跨OPC签名协作.md",
        "docs/只读协作起步.md",
        "docs/分润角色绑定.md",
        "scripts/opc_collab_demo.py",
        "权限可以下放，责任不能下放",
        "不执行真实付款",
    ):
        assert needle in text, needle

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/OPC-Agent协作总览.md" in readme

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "T-0911" in changelog and "T-0915" in changelog
    assert "scripts/opc_collab_demo.py --json" in changelog