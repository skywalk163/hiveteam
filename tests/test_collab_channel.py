# -*- coding: utf-8 -*-
"""跨 OPC 签名协作频道（comms.collab）：不在签名频道里发生的不算数。

跑法：python -m pytest -q tests/test_collab_channel.py
全部离线，只用 keys.generate_secret() 临时钥。
"""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path

import pytest

from comms import collab as C
from comms import events, keys

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "a" * 64
DIGEST2 = "b" * 64

# 两个 OPC 人钥（party）+ 三个 agent 钥
A_SK = keys.generate_secret()
B_SK = keys.generate_secret()
A_PK = keys.pubkey_from_secret(A_SK)
B_PK = keys.pubkey_from_secret(B_SK)

A1_SK = keys.generate_secret()   # A 的获客 agent
B1_SK = keys.generate_secret()   # B 的交付 agent
R_SK = keys.generate_secret()    # review agent
A1_PK = keys.pubkey_from_secret(A1_SK)
B1_PK = keys.pubkey_from_secret(B1_SK)
R_PK = keys.pubkey_from_secret(R_SK)


def _content(ev):
    return json.loads(ev["content"])


def _resign(secret, ev, *, content=None, tags=None, created_at=None):
    raw = {
        "kind": ev["kind"],
        "created_at": ev["created_at"] if created_at is None else created_at,
        "tags": copy.deepcopy(ev["tags"] if tags is None else tags),
        "content": ev["content"] if content is None else json.dumps(
            content, ensure_ascii=False, separators=(",", ":")),
        "pubkey": "",
    }
    return events.sign_event(secret, raw)


def _dispatch(thread, **kw):
    args = dict(type="dispatch", thread=thread, seq=1, from_party=A_PK,
                to_party=B_PK, role="acquisition", task_ref="T-0912",
                prev=C.GENESIS)
    args.update(kw)
    return C.build_event(A1_SK, **args)


def _delivery(thread, seq, prev, **kw):
    args = dict(type="delivery", thread=thread, seq=seq, from_party=B_PK,
                to_party=A_PK, role="delivery", task_ref="T-0912", prev=prev,
                artifact_digest=DIGEST, note="交付 v1")
    args.update(kw)
    return C.build_event(B1_SK, **args)


def _chain():
    th = C.new_thread_id()
    e1 = _dispatch(th)
    e2 = _delivery(th, 2, e1["id"])
    e3 = C.build_event(A1_SK, type="change_request", thread=th, seq=3,
                       from_party=A_PK, to_party=B_PK, role="acquisition",
                       task_ref="T-0912", prev=e2["id"], note="调整交付范围")
    e4 = C.build_event(B1_SK, type="change_accept", thread=th, seq=4,
                       from_party=B_PK, to_party=A_PK, role="delivery",
                       task_ref="T-0912", prev=e3["id"], note="同意变更")
    return th, [e1, e2, e3, e4]


# -- 正向链路 ---------------------------------------------------------------

def test_valid_dispatch_delivery_chain_complete_and_timeline():
    th = C.new_thread_id()
    e1 = _dispatch(th)
    e2 = _delivery(th, 2, e1["id"])
    ledger = C.CollabLedger()
    ledger.append(e1)
    ledger.append(e2)
    assert ledger.is_complete(th) is True
    tl = ledger.timeline(th)
    assert [x["seq"] for x in tl] == [1, 2]
    assert [x["type"] for x in tl] == ["dispatch", "delivery"]
    assert tl[0]["event_id"] == e1["id"] and tl[1]["event_id"] == e2["id"]
    assert tl[1]["artifact_digest"] == DIGEST
    assert set(tl[0]) == {"event_id", "type", "seq", "from_party", "to_party",
                          "agent", "role", "artifact_digest", "note"}


def test_change_request_accept_flow_export_reaudit():
    th, evs = _chain()
    ledger = C.CollabLedger()
    for e in evs[:3]:
        ledger.append(e)
    assert ledger.pending_change(th) is not None
    assert ledger.is_complete(th) is False
    ledger.append(evs[3])
    assert ledger.pending_change(th) is None
    assert ledger.is_complete(th) is True
    pack = ledger.export(th)
    assert pack["thread"] == th and pack["complete"] is True
    assert pack["head"] == evs[3]["id"]
    audit = C.audit_events(pack["events"])
    assert audit["ok"] is True, audit
    assert audit["threads"][th]["complete"] is True


def test_change_reject_also_closes_pending():
    th, evs = _chain()
    e4 = C.build_event(B1_SK, type="change_reject", thread=th, seq=4,
                       from_party=B_PK, to_party=A_PK, role="delivery",
                       prev=evs[2]["id"], note="不同意")
    ledger = C.CollabLedger()
    for e in [evs[0], evs[1], evs[2], e4]:
        ledger.append(e)
    assert ledger.pending_change(th) is None


# -- 签名 / 身份 / 形状 ------------------------------------------------------

def test_tampered_content_note_digest_fail_verify():
    th, evs = _chain()
    e2 = evs[1]
    c = _content(e2)
    c["note"] = "被改过的说明"
    tampered_note = dict(e2, content=json.dumps(c, ensure_ascii=False, separators=(",", ":")))
    ok, probs = C.verify_event(tampered_note)
    assert ok is False and "bad_signature" in probs

    c2 = _content(e2)
    c2["artifact_digest"] = DIGEST2
    tampered_digest = dict(e2, content=json.dumps(c2, ensure_ascii=False, separators=(",", ":")))
    ok, probs = C.verify_event(tampered_digest)
    assert ok is False and "bad_signature" in probs


def test_signed_by_b_but_claims_a_agent_rejected():
    th = C.new_thread_id()
    ev = _dispatch(th)
    c = _content(ev)
    c["agent"] = B1_PK          # 声称是 B1 干的，但签名者是 A1
    forged = _resign(A1_SK, ev, content=c)
    ok, probs = C.verify_event(forged)
    assert ok is False and "agent_pubkey_mismatch" in probs


def test_same_party_unknown_type_role_rejected():
    th = C.new_thread_id()
    with pytest.raises(C.CollabError, match="same_party"):
        _dispatch(th, to_party=A_PK)
    with pytest.raises(C.CollabError, match="bad_type"):
        _dispatch(th, type="bogus")
    with pytest.raises(C.CollabError, match="bad_role"):
        _dispatch(th, role="boss")
    with pytest.raises(C.CollabError, match="bad_thread"):
        _dispatch("not-a-thread")


def test_unknown_type_and_role_in_verified_event_rejected():
    th = C.new_thread_id()
    ev = _dispatch(th)
    c = _content(ev)
    c["type"] = "bogus"
    bad_type = _resign(A1_SK, ev, content=c,
                       tags=[[t[0], t[1]] if t[0] != "t" else t for t in ev["tags"]])
    ok, probs = C.verify_event(bad_type)
    assert ok is False and "bad_type" in probs

    c2 = _content(ev)
    c2["role"] = "boss"
    bad_role = _resign(A1_SK, ev, content=c2)
    ok, probs = C.verify_event(bad_role)
    assert ok is False and "bad_role" in probs


def test_d_slot_unique_and_replaced_d_fails():
    th = C.new_thread_id()
    e1 = _dispatch(th)
    e2 = _delivery(th, 2, e1["id"])
    d1 = [t[1] for t in e1["tags"] if t[0] == "d"][0]
    d2 = [t[1] for t in e2["tags"] if t[0] == "d"][0]
    assert d1 == "collab-%s-1" % th
    assert d2 == "collab-%s-2" % th
    assert d1 != d2

    tags = copy.deepcopy(e1["tags"])
    for t in tags:
        if t[0] == "d":
            t[1] = "collab-00000000000000000000000000000000-1"
    replaced = _resign(A1_SK, e1, tags=tags)
    ok, probs = C.verify_event(replaced)
    assert ok is False and "bad_d_tag" in probs


def test_private_content_rejected():
    th = C.new_thread_id()
    with pytest.raises(C.CollabError, match="private_content"):
        _dispatch(th, note="详见 /home/alice/交付说明.txt")
    with pytest.raises(C.CollabError, match="private_content"):
        _dispatch(th, note="password=topsecret")


# -- 状态机拒绝路径 ----------------------------------------------------------

def test_delivery_before_dispatch_rejected_and_audit_missing_dispatch():
    th = C.new_thread_id()
    ev = _delivery(th, 1, C.GENESIS)
    ledger = C.CollabLedger()
    with pytest.raises(C.CollabError, match="first_event_must_be_dispatch"):
        ledger.append(ev)
    audit = C.audit_events([ev])
    assert audit["ok"] is False
    assert audit["threads"][th]["ok"] is False
    assert audit["threads"][th]["complete"] is False
    assert any("missing_dispatch" in p for p in audit["threads"][th]["problems"])
    assert audit["problems"]


def test_delivery_without_dispatch_even_at_seq2_is_missing_dispatch():
    th = C.new_thread_id()
    ev = _delivery(th, 2, C.GENESIS)
    audit = C.audit_events([ev])
    assert audit["ok"] is False
    assert any("missing_dispatch" in p for p in audit["threads"][th]["problems"])


def test_delivery_direction_reversed_rejected():
    th = C.new_thread_id()
    e1 = _dispatch(th)
    bad = C.build_event(A1_SK, type="delivery", thread=th, seq=2,
                        from_party=A_PK, to_party=B_PK, role="delivery",
                        prev=e1["id"], artifact_digest=DIGEST)
    ledger = C.CollabLedger()
    ledger.append(e1)
    with pytest.raises(C.CollabError, match="delivery_direction"):
        ledger.append(bad)


def test_duplicate_delivery_rejected():
    th = C.new_thread_id()
    e1 = _dispatch(th)
    e2 = _delivery(th, 2, e1["id"])
    e3 = _delivery(th, 3, e2["id"], artifact_digest=DIGEST2, note="第二次交付")
    ledger = C.CollabLedger()
    ledger.append(e1)
    ledger.append(e2)
    with pytest.raises(C.CollabError, match="duplicate_delivery"):
        ledger.append(e3)


def test_change_request_self_confirm_rejected():
    th, evs = _chain()
    self_accept = C.build_event(A1_SK, type="change_accept", thread=th, seq=4,
                                from_party=A_PK, to_party=B_PK,
                                role="acquisition", prev=evs[2]["id"],
                                note="我自己确认")
    ledger = C.CollabLedger()
    for e in evs[:3]:
        ledger.append(e)
    with pytest.raises(C.CollabError, match="self_confirm_forbidden"):
        ledger.append(self_accept)


def test_second_change_request_while_pending_rejected():
    th, evs = _chain()
    second = C.build_event(B1_SK, type="change_request", thread=th, seq=4,
                           from_party=B_PK, to_party=A_PK, role="delivery",
                           prev=evs[2]["id"], note="再加一条变更")
    ledger = C.CollabLedger()
    for e in evs[:3]:
        ledger.append(e)
    with pytest.raises(C.CollabError, match="pending_change_exists"):
        ledger.append(second)


def test_duplicate_seq_gap_prev_mismatch_and_fork_rejected():
    th, evs = _chain()
    e1, e2 = evs[0], evs[1]
    ledger = C.CollabLedger()
    ledger.append(e1)
    with pytest.raises(C.CollabError, match="duplicate_event"):
        ledger.append(e1)

    gap = _delivery(th, 3, e1["id"])
    with pytest.raises(C.CollabError, match="bad_seq"):
        ledger.append(gap)

    bad_prev = _delivery(th, 2, C.GENESIS)
    with pytest.raises(C.CollabError, match="bad_prev"):
        ledger.append(bad_prev)

    ledger.append(e2)
    fork = _delivery(th, 2, e1["id"], artifact_digest=DIGEST2,
                     created_at=int(time.time()) + 5)
    with pytest.raises(C.CollabError, match="bad_seq"):
        ledger.append(fork)


def test_agents_by_party_enforcement():
    th, evs = _chain()
    mapping = {A_PK: [A1_PK], B_PK: [B1_PK]}
    ok, probs = C.verify_event(evs[0], agents_by_party=mapping)
    assert ok is True and probs == []
    ok, probs = C.verify_event(evs[1], agents_by_party=mapping)
    assert ok is True

    outsider = None
    th2 = C.new_thread_id()
    forged = C.build_event(R_SK, type="dispatch", thread=th2, seq=1,
                           from_party=A_PK, to_party=B_PK, role="acquisition")
    ok, probs = C.verify_event(forged, agents_by_party=mapping)
    assert ok is False and "agent_not_in_party" in probs
    ledger = C.CollabLedger(agents_by_party=mapping)
    with pytest.raises(C.CollabError, match="agent_not_in_party"):
        ledger.append(forged)


# -- audit_events 审计 -------------------------------------------------------

def test_audit_rejects_change_accept_without_request():
    th = C.new_thread_id()
    e1 = _dispatch(th)
    e2 = _delivery(th, 2, e1["id"])
    orphan_accept = C.build_event(B1_SK, type="change_accept", thread=th, seq=3,
                                  from_party=B_PK, to_party=A_PK, role="delivery",
                                  prev=e2["id"], note="无请求的确认")
    audit = C.audit_events([e1, e2, orphan_accept])
    assert audit["ok"] is False
    probs = audit["threads"][th]["problems"]
    assert any("no_pending_change" in p for p in probs)
    assert any("missing_change_request" in p for p in probs)


def test_audit_rejects_forged_event_mixed_in():
    th, evs = _chain()
    forged = dict(evs[3])
    sig = forged["sig"]
    forged["sig"] = ("0" if sig[0] != "0" else "1") + sig[1:]
    audit = C.audit_events(evs[:3] + [forged])
    assert audit["ok"] is False
    assert audit["threads"][th]["ok"] is False
    assert any("bad_signature" in p for p in audit["problems"])


def test_audit_accepts_shuffled_input_and_reports_complete():
    th, evs = _chain()
    audit = C.audit_events(list(reversed(evs)))
    assert audit["ok"] is True, audit
    assert audit["threads"][th] == {"ok": True, "problems": [], "complete": True}


def test_audit_isolates_threads_and_global_ok_false_if_any_bad():
    th, evs = _chain()
    th2 = C.new_thread_id()
    orphan = _delivery(th2, 1, C.GENESIS)
    audit = C.audit_events(evs + [orphan])
    assert audit["ok"] is False
    assert audit["threads"][th]["ok"] is True
    assert audit["threads"][th]["complete"] is True
    assert audit["threads"][th2]["ok"] is False
    assert any("missing_dispatch" in p for p in audit["threads"][th2]["problems"])


def test_audit_empty_and_invalid_inputs():
    assert C.audit_events([]) == {"ok": True, "threads": {}, "problems": []}
    audit = C.audit_events(["not-an-event", {"kind": 30078}])
    assert audit["ok"] is False and audit["problems"]


# -- 常量 / 空账本 -----------------------------------------------------------

def test_constants_new_thread_id_and_empty_export():
    assert C.KIND_COLLAB == 30078
    assert C.COLLAB_TYPES == ("dispatch", "delivery", "change_request",
                              "change_accept", "change_reject")
    assert C.ROLES == ("acquisition", "delivery", "review", "reserve")
    assert C.GENESIS == "0" * 64
    tid = C.new_thread_id()
    assert len(tid) == 32 and all(ch in "0123456789abcdef" for ch in tid)
    ledger = C.CollabLedger()
    pack = ledger.export(tid)
    assert pack == {"thread": tid, "events": [], "head": C.GENESIS, "complete": False}
    assert ledger.timeline(tid) == [] and ledger.pending_change(tid) is None


def test_schema_file_is_closed_and_matches_contract():
    schema = json.loads((ROOT / "contracts" / "collab-event.schema.json").read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert schema["properties"]["kind"] == {"const": 30078}
    content = schema["$defs"]["content"]
    assert content["additionalProperties"] is False
    assert set(content["required"]) == set(C.CONTENT_FIELDS)