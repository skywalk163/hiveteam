# -*- coding: utf-8 -*-
"""只读协作起步（comms.onboarding）：外部派单先入人工队列，人批后才许派给 Worker。

跑法：python -m pytest -q tests/test_readonly_onboarding.py
全部离线，只用 keys.generate_secret() 临时钥。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from comms import envelope as E
from comms import events, keys
from comms import onboarding as O

ROOT = Path(__file__).resolve().parents[1]

PEER_SK = keys.generate_secret()
PEER_PK = keys.pubkey_from_secret(PEER_SK)
OTHER_SK = keys.generate_secret()
OTHER_PK = keys.pubkey_from_secret(OTHER_SK)
LOCAL_SK = keys.generate_secret()
LOCAL_PK = keys.pubkey_from_secret(LOCAL_SK)
HUMAN_SK = keys.generate_secret()
HUMAN_PK = keys.pubkey_from_secret(HUMAN_SK)
AGENT_SK = keys.generate_secret()
AGENT_PK = keys.pubkey_from_secret(AGENT_SK)


def _gw(**kw):
    args = dict(allowed_peers=[PEER_PK], human_pubkeys=[HUMAN_PK], mode="read_only")
    args.update(kw)
    return O.ReadOnlyGateway(**args)


def _delegate(secret=PEER_SK, to=LOCAL_PK, **kw):
    args = dict(secret=secret, envelope_type="delegate", to=[to],
                body={"text": "只读协作测试任务", "task": "T-0914"})
    args.update(kw)
    return E.build_envelope(**args)


def _expect_code(code, fn, *args, **kwargs):
    with pytest.raises(O.OnboardingError) as ei:
        fn(*args, **kwargs)
    assert ei.value.code == code
    assert code in str(ei.value)
    return ei.value


# -- 入站与暂存 --------------------------------------------------------------

def test_default_mode_read_only_and_inbound_pending_no_dispatch():
    gw = _gw()
    assert gw.mode == "read_only"
    ev = _delegate()
    rec = gw.submit_inbound(ev)
    assert rec["record_id"] == ev["id"] and rec["event_id"] == ev["id"]
    assert rec["status"] == "pending_human"
    assert rec["sender"] == PEER_PK and rec["type"] == "delegate"
    assert rec["approvals"] == []
    assert gw.inbox[rec["record_id"]]["status"] == "pending_human"
    assert gw.dispatched == []
    assert gw.snapshot()["inbox"][0]["status"] == "pending_human"


def test_duplicate_submit_is_idempotent():
    gw = _gw()
    ev = _delegate()
    r1 = gw.submit_inbound(ev)
    r2 = gw.submit_inbound(ev)
    assert r1["record_id"] == r2["record_id"]
    assert len(gw.inbox) == 1


def test_empty_allowed_peers_rejects_every_external_delegate():
    gw = _gw(allowed_peers=[])
    _expect_code(O.ERR_PEER_NOT_ALLOWED, gw.submit_inbound, _delegate())
    assert gw.inbox == {}


def test_disallowed_peer_rejected():
    gw = _gw()
    ev = _delegate(secret=OTHER_SK)
    _expect_code(O.ERR_PEER_NOT_ALLOWED, gw.submit_inbound, ev)
    assert gw.inbox == {}


def test_tampered_event_rejected():
    gw = _gw()
    ev = _delegate()
    tampered = dict(ev, content=ev["content"].replace("只读协作测试任务", "被篡改的任务"))
    _expect_code(O.ERR_TAMPERED_EVENT, gw.submit_inbound, tampered)
    _expect_code(O.ERR_TAMPERED_EVENT, gw.submit_inbound, {"not": "an event"})
    assert gw.inbox == {}


def test_observed_types_recorded_but_never_dispatched():
    gw = _gw()
    thread = E.new_thread_id()
    parent = _delegate(thread=thread)
    gw.submit_inbound(parent)
    reply = E.build_envelope(secret=PEER_SK, envelope_type="reply", to=[LOCAL_PK],
                             body={"text": "收到"}, thread=thread, reply_to=parent["id"])
    result = E.build_envelope(secret=PEER_SK, envelope_type="result", to=[LOCAL_PK],
                              body={"status": "ok"}, thread=thread, reply_to=parent["id"])
    progress = E.build_envelope(secret=PEER_SK, envelope_type="progress", to=[LOCAL_PK],
                                body={"text": "进行中", "pct": 50}, thread=thread,
                                reply_to=parent["id"])
    for ev in (reply, result, progress):
        rec = gw.submit_inbound(ev)
        assert rec["status"] == "observed"
        _expect_code(O.ERR_NOT_APPROVED, gw.dispatch_to_worker, rec["record_id"])
    assert gw.dispatched == []
    assert len(gw.inbox) == 4


# -- 审批与派单 --------------------------------------------------------------

def test_readonly_unapproved_dispatch_rejected_then_approved_dispatch_once():
    gw = _gw()
    rec = gw.submit_inbound(_delegate())
    rid = rec["record_id"]
    _expect_code(O.ERR_NOT_APPROVED, gw.dispatch_to_worker, rid)
    assert gw.inbox[rid]["status"] == "pending_human"
    assert gw.dispatched == []

    ap = gw.approve_intake(rid, approver_secret=HUMAN_SK)
    assert ap["schema"] == O.APPROVAL_SCHEMA
    assert ap["record_id"] == rid and ap["event_id"] == rec["event_id"]
    assert ap["approver"] == HUMAN_PK
    assert isinstance(ap["issued_at"], int) and len(ap["sig"]) == 128
    assert gw.inbox[rid]["status"] == "approved"
    assert gw.inbox[rid]["approvals"] == [ap]

    out = gw.dispatch_to_worker(rid)
    assert out["record_id"] == rid and out["event_id"] == rec["event_id"]
    assert out["sender"] == PEER_PK and out["type"] == "delegate"
    assert out["worker"] == "worker" and out["basis"] == "human_approval"
    assert isinstance(out["dispatched_at"], int)
    assert gw.inbox[rid]["status"] == "dispatched"
    assert len(gw.dispatched) == 1
    _expect_code(O.ERR_ALREADY_DISPATCHED, gw.dispatch_to_worker, rid)


def test_agent_key_cannot_approve_and_repeat_approval_is_idempotent():
    gw = _gw()
    rec = gw.submit_inbound(_delegate())
    rid = rec["record_id"]
    _expect_code(O.ERR_APPROVER_NOT_HUMAN, gw.approve_intake, rid,
                 approver_secret=AGENT_SK)
    _expect_code(O.ERR_APPROVER_NOT_HUMAN, gw.approve_intake, rid,
                 approver_secret=PEER_SK)  # 外部 peer 钥也不是人钥
    assert gw.inbox[rid]["status"] == "pending_human"
    assert gw.inbox[rid]["approvals"] == []

    a1 = gw.approve_intake(rid, approver_secret=HUMAN_SK)
    a2 = gw.approve_intake(rid, approver_secret=HUMAN_SK)
    assert a1 == a2
    assert len(gw.inbox[rid]["approvals"]) == 1


def test_record_not_found_errors():
    gw = _gw()
    _expect_code(O.ERR_RECORD_NOT_FOUND, gw.approve_intake, "f" * 64,
                 approver_secret=HUMAN_SK)
    _expect_code(O.ERR_RECORD_NOT_FOUND, gw.dispatch_to_worker, "f" * 64)


# -- 单向输出 ----------------------------------------------------------------

def test_export_output_allowed_in_read_only_and_signed():
    gw = _gw()
    parent = _delegate()
    rec = gw.submit_inbound(parent)
    evt = gw.export_output(secret=LOCAL_SK, to_peer=PEER_PK, thread=rec["thread"],
                           reply_to=parent["id"], body={"status": "ok", "text": "单向回传结果"})
    assert evt["kind"] == E.kind_of("result")
    assert events.verify_event(evt) is True
    env = E.parse_envelope(evt)
    assert env.type == "result" and env.sender == LOCAL_PK
    assert env.to == [PEER_PK] and env.reply_to == parent["id"]
    assert len(gw.outbound) == 1
    assert gw.outbound[0]["event_id"] == evt["id"]
    assert gw.outbound[0]["to_peer"] == PEER_PK


def test_export_output_to_disallowed_peer_rejected():
    gw = _gw()
    parent = _delegate()
    rec = gw.submit_inbound(parent)
    _expect_code(O.ERR_PEER_NOT_ALLOWED, gw.export_output, secret=LOCAL_SK,
                 to_peer=OTHER_PK, thread=rec["thread"], reply_to=parent["id"],
                 body={"status": "ok", "text": "x"})
    assert gw.outbound == []


# -- 模式切换 ----------------------------------------------------------------

def test_switch_mode_to_bidirectional_requires_human_approval():
    gw = _gw()
    _expect_code(O.ERR_APPROVAL_REQUIRED, gw.switch_mode, "bidirectional")
    _expect_code(O.ERR_APPROVER_NOT_HUMAN, gw.switch_mode, "bidirectional",
                 approver_secret=AGENT_SK)
    _expect_code(O.ERR_APPROVER_NOT_HUMAN, gw.switch_mode, "bidirectional",
                 approver_secret=PEER_SK)
    assert gw.mode == "read_only" and gw.mode_history == []

    entry = gw.switch_mode("bidirectional", approver_secret=HUMAN_SK)
    assert gw.mode == "bidirectional"
    assert len(gw.mode_history) == 1
    assert gw.mode_history[0]["from_mode"] == "read_only"
    assert gw.mode_history[0]["to_mode"] == "bidirectional"
    assert gw.mode_history[0]["approver"] == HUMAN_PK
    assert entry["changed"] is True

    # 收紧方向无需审批
    back = gw.switch_mode("read_only")
    assert gw.mode == "read_only" and back["changed"] is True
    assert len(gw.mode_history) == 2
    assert gw.mode_history[1]["from_mode"] == "bidirectional"
    assert gw.mode_history[1]["to_mode"] == "read_only"
    assert gw.mode_history[1]["approver"] == ""


def test_invalid_mode_rejected_at_init_and_switch():
    _expect_code(O.ERR_INVALID_MODE, O.ReadOnlyGateway, allowed_peers=[],
                 human_pubkeys=[], mode="god")
    gw = _gw()
    _expect_code(O.ERR_INVALID_MODE, gw.switch_mode, "superuser")
    assert gw.mode == "read_only"


def test_bidirectional_unapproved_dispatch_basis():
    gw = _gw(mode="bidirectional")
    rec = gw.submit_inbound(_delegate())
    rid = rec["record_id"]
    assert rec["status"] == "pending_human"
    out = gw.dispatch_to_worker(rid)
    assert out["basis"] == "bidirectional"
    assert out["worker"] == "worker"
    assert gw.inbox[rid]["status"] == "dispatched"
    _expect_code(O.ERR_ALREADY_DISPATCHED, gw.dispatch_to_worker, rid)


# -- 快照 / schema / CLI -----------------------------------------------------

def test_snapshot_json_serializable_and_no_secret_leak():
    gw = _gw()
    parent = _delegate()
    rec = gw.submit_inbound(parent)
    gw.approve_intake(rec["record_id"], approver_secret=HUMAN_SK)
    gw.dispatch_to_worker(rec["record_id"])
    gw.export_output(secret=LOCAL_SK, to_peer=PEER_PK, thread=rec["thread"],
                     reply_to=parent["id"], body={"status": "ok", "text": "结果"})
    gw.switch_mode("bidirectional", approver_secret=HUMAN_SK)
    snap = gw.snapshot()
    assert set(snap) == {"mode", "inbox", "outbound", "mode_history"}
    raw = json.dumps(snap, ensure_ascii=False)
    for secret in (PEER_SK, LOCAL_SK, HUMAN_SK, AGENT_SK):
        assert secret not in raw
    data = json.loads(raw)
    assert isinstance(data["inbox"], list) and data["inbox"][0]["status"] == "dispatched"
    assert data["mode"] == "bidirectional"
    assert len(data["mode_history"]) == 1 and len(data["outbound"]) == 1


def test_schema_file_has_three_closed_defs():
    schema = json.loads((ROOT / "contracts" / "onboarding.schema.json").read_text(encoding="utf-8"))
    defs = schema["$defs"]
    for name in ("inbox_record", "approval", "mode_history_entry"):
        assert defs[name]["additionalProperties"] is False
    assert set(defs["inbox_record"]["required"]) == set(O.INBOX_FIELDS)
    assert set(defs["approval"]["required"]) == set(O.APPROVAL_FIELDS)
    assert set(defs["mode_history_entry"]["required"]) == set(O.MODE_HISTORY_FIELDS)
    assert defs["approval"]["properties"]["schema"] == {"const": O.APPROVAL_SCHEMA}


def test_self_test_cli_exit_zero_and_prints_three_steps():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    r = subprocess.run([sys.executable, "-m", "comms.onboarding", "--self-test"],
                       cwd=str(ROOT), env=env, capture_output=True, text=True,
                       encoding="utf-8")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pending_human → approved → dispatched" in r.stdout
    for step in ("pending_human", "approved", "dispatched"):
        assert step in r.stdout