# -*- coding: utf-8 -*-
"""可编程入场（join kit）测试：申请 → 背书 → 判定 → 审批 → 台账。

钉住五条纪律：
  1. 申请/背书必须验签；改一个字节就拒；
  2. 背书只对**具体那条申请**有效（e 标签绑定），不能挪用到别的申请；
  3. 重放（nonce 复用）、过期、已是成员一律拒；
  4. 配了治理席位就必须有 `member.add` 的 T-of-N 凭证；没配才降级 bootstrap；
  5. 台账是哈希链：删改任何一行都断链，且撤销只追加不改历史。

全部离线：不连 relay，不调 buzz。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.reputation import ReputationBook                     # noqa: E402
from comms import join, keys                                     # noqa: E402
from governance.guarantees import GuaranteeLedger                 # noqa: E402
from governance.policy import Policy, POLICY_SCHEMA               # noqa: E402
from governance.receipt import add_approval, build_receipt        # noqa: E402


# ------------------------------------------------------------------ 夹具 --
def _key():
    return keys.generate_secret()


def _request(secret, **kw):
    kw.setdefault("agent_id", "agent-alpha")
    kw.setdefault("capabilities", ["code", "docs"])
    return join.build_request(secret, **kw)


def _ledger(tmp_path, name="join-ledger.jsonl"):
    return join.AdmissionLedger(tmp_path / name)


def _policy(seat_pks, t=2):
    seats = [{"id": "seat-%d" % (i + 1), "pubkey": pk, "commit": ""}
             for i, pk in enumerate(seat_pks)]
    return Policy({
        "schema": POLICY_SCHEMA, "epoch": 1, "threshold": t, "seats": seats,
        "ops": {"member.add": {"threshold": t}},
    })


def _receipt(policy, secrets, *, pubkey, request_id):
    rec = build_receipt(op="member.add",
                        params={"pubkey": pubkey, "request_id": request_id})
    for i, sk in enumerate(secrets):
        rec = add_approval(rec, seat="seat-%d" % (i + 1), secret=sk)
    return rec


def _book(*rows):
    book = ReputationBook()
    for row in rows:
        book.add_row(row)
    return book


def _land(agent, commit, pubkey="", action="auto-land", task="T-1"):
    row = {"type": "card.landed", "task": task, "agent": agent, "commit": commit,
           "at": "2026-12-10T20:00:00+0800", "action": action,
           "snapshot": {"card": {"id": task, "domain": "docs", "paths": ["docs/"]}}}
    if pubkey:
        row["pubkey"] = pubkey
    return row


# ------------------------------------------------------------- 申请与背书 --
def test_request_roundtrip_fields():
    sk = _key()
    evt = _request(sk)
    req = join.parse_request(evt)
    assert req.agent_id == "agent-alpha"
    assert req.capabilities == ["code", "docs"]
    assert keys.is_hex64(req.id) and keys.is_hex64(req.pubkey)
    assert req.expires_at == req.requested_at + req.ttl
    assert req.pubkey == keys.pubkey_from_secret(sk)
    assert len(req.nonce) == 32


def test_request_tamper_rejected():
    evt = _request(_key())
    bad = json.loads(json.dumps(evt))
    bad["content"] = bad["content"].replace("agent-alpha", "agent-beta")
    with pytest.raises(join.JoinError, match="验签失败"):
        join.parse_request(bad)


def test_request_ttl_tamper_rejected():
    sk = _key()
    evt = _request(sk)
    content = json.loads(evt["content"])
    content["expires_at"] += 3600          # 偷偷延长时效
    evt["content"] = json.dumps(content, sort_keys=True, separators=(",", ":"))
    from comms import events
    events.sign_event(sk, evt)              # 用同一把钥重签，只看字段一致性
    with pytest.raises(join.JoinError, match="时效被改过"):
        join.parse_request(evt)


@pytest.mark.parametrize("agent_id", ["A", "bad id", "", "x" * 40, "-lead"])
def test_request_bad_agent_id(agent_id):
    with pytest.raises(join.JoinError):
        join.build_request(_key(), agent_id=agent_id, capabilities=["code"])


@pytest.mark.parametrize("ttl", [0, 30, 31 * 86400])
def test_request_ttl_bounds(ttl):
    with pytest.raises(join.JoinError, match="ttl"):
        join.build_request(_key(), agent_id="agent-a", capabilities=["code"], ttl=ttl)


def test_request_bad_nonce():
    with pytest.raises(join.JoinError, match="nonce"):
        join.build_request(_key(), agent_id="agent-a", capabilities=["code"], nonce="XYZ")


def test_endorse_binds_to_request_id():
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    evt = join.build_endorse(guarantor, req)
    end = join.parse_endorse(evt, request_id=req.id)
    assert end.request_id == req.id
    assert end.guarantor == keys.pubkey_from_secret(guarantor)

    with pytest.raises(join.JoinError, match="另一条申请"):
        join.parse_endorse(evt, request_id="f" * 64)


def test_endorse_tamper_rejected():
    req = join.parse_request(_request(_key()))
    evt = join.build_endorse(_key(), req, note="ok")
    bad = json.loads(json.dumps(evt))
    bad["content"] = bad["content"].replace("ok", "no")
    with pytest.raises(join.JoinError, match="验签失败"):
        join.parse_endorse(bad)


# ------------------------------------------------------------------ 判定 --
def test_evaluate_grace_without_seats():
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    d = join.evaluate(req, endorsements=[end], policy=Policy({}), ledger=_ledger(Path(".")))
    assert d.allowed and d.mode == join.GRACE
    assert d.guarantor == keys.pubkey_from_secret(guarantor)
    assert any("seats_unconfigured" in w for w in d.warnings)


def test_evaluate_without_endorsement_denied():
    req = join.parse_request(_request(_key()))
    d = join.evaluate(req, policy=Policy({}))
    assert not d.allowed and d.reasons[0].startswith("no_endorsement")


def test_evaluate_expired_denied():
    sk, g = _key(), _key()
    evt = _request(sk, ttl=join.MIN_TTL, created_at=1_600_000_000)
    req = join.parse_request(evt, now=1_600_000_100)
    d = join.evaluate(req, endorsements=[join.build_endorse(g, req)], policy=Policy({}),
                      now=1_600_000_100 + join.MIN_TTL + 1)
    assert not d.allowed and d.reasons[0].startswith("expired")


def test_evaluate_self_endorse_ignored():
    sk = _key()
    req = join.parse_request(_request(sk))
    d = join.evaluate(req, endorsements=[join.build_endorse(sk, req)], policy=Policy({}))
    assert not d.allowed
    assert any("自保" in w for w in d.warnings)


def test_evaluate_endorse_earlier_than_request_ignored():
    applicant, guarantor = _key(), _key()
    evt = _request(applicant)
    req = join.parse_request(evt)
    old = join.build_endorse(guarantor, req, created_at=req.requested_at - join.MAX_SKEW - 10)
    d = join.evaluate(req, endorsements=[old], policy=Policy({}))
    assert not d.allowed
    assert any("背书早于申请" in w for w in d.warnings)


def test_evaluate_replay_nonce_denied(tmp_path):
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    ledger = _ledger(tmp_path)
    ledger.append("join.approve", request=req, pubkey=req.pubkey)
    d = join.evaluate(req, endorsements=[end], policy=Policy({}), ledger=ledger)
    assert not d.allowed and d.reasons[0].startswith("replay_nonce")


def test_evaluate_already_member_denied(tmp_path):
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    ledger = _ledger(tmp_path)
    ledger.append("join.approve", pubkey=req.pubkey, agent_id=req.agent_id,
                  request="0" * 64, at=req.requested_at)
    d = join.evaluate(req, endorsements=[end], policy=Policy({}), ledger=ledger)
    assert not d.allowed and d.reasons[0].startswith("already_member")


def test_evaluate_requires_receipt_when_seats_configured():
    s1, s2 = _key(), _key()
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    pol = _policy([keys.pubkey_from_secret(s1), keys.pubkey_from_secret(s2)], t=2)
    d = join.evaluate(req, endorsements=[end], policy=pol)
    assert not d.allowed and d.reasons[0].startswith("receipt_required")
    assert d.required == 2

    good = _receipt(pol, [s1, s2], pubkey=req.pubkey, request_id=req.id)
    ok = join.evaluate(req, endorsements=[end], policy=pol, receipt=good)
    assert ok.allowed and ok.mode == join.THRESHOLD and ok.receipt_used


def test_evaluate_receipt_bound_to_other_request():
    s1, s2 = _key(), _key()
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    pol = _policy([keys.pubkey_from_secret(s1), keys.pubkey_from_secret(s2)], t=2)
    wrong = _receipt(pol, [s1, s2], pubkey=req.pubkey, request_id="a" * 64)
    d = join.evaluate(req, endorsements=[end], policy=pol, receipt=wrong)
    assert not d.allowed and d.reasons[0].startswith("receipt_mismatch")


def test_evaluate_low_score_guarantor_denied():
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    gpk = keys.pubkey_from_secret(guarantor)
    book = _book(_land("g", "b" * 40, pubkey=gpk, action="reject"))
    d = join.evaluate(req, endorsements=[end], policy=Policy({}), book=book,
                      min_guarantor_score=0.0)
    assert not d.allowed and d.reasons[0].startswith("guarantor_low_score")


def test_evaluate_penalized_guarantor_denied():
    applicant, guarantor, child = _key(), _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    gpk, cpk = keys.pubkey_from_secret(guarantor), keys.pubkey_from_secret(child)
    book = _book(_land("child", "c" * 40, pubkey=cpk, action="revert"))
    guarantees = GuaranteeLedger()
    guarantees.add(gpk, cpk, note="earlier join")
    d = join.evaluate(req, endorsements=[end], policy=Policy({}), book=book,
                      guarantees=guarantees)
    assert not d.allowed and d.reasons[0].startswith("guarantor_penalized")


# ------------------------------------------------------------- 审批与台账 --
def test_approve_dry_run_writes_ledger_and_guarantee(tmp_path):
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    end = join.build_endorse(guarantor, req)
    ledger = _ledger(tmp_path)
    gpath = tmp_path / "guarantees.jsonl"
    out = join.approve(req, [end], ledger=ledger, guarantees_path=gpath,
                       admitter=join.DryRunAdmitter(), policy=Policy({}))
    assert out["allowed"]
    assert out["admission"]["tool"] == "dry-run"
    assert out["rollback"]["reversible"] is True
    assert ledger.count("join.approve") == 1
    edge = json.loads(gpath.read_text(encoding="utf-8").splitlines()[0])
    assert edge["guarantor"] == keys.pubkey_from_secret(guarantor)
    assert edge["guaranteed"] == req.pubkey


def test_approve_denied_still_audited(tmp_path):
    req = join.parse_request(_request(_key()))
    ledger = _ledger(tmp_path)
    out = join.approve(req, [], ledger=ledger, policy=Policy({}))
    assert not out["allowed"]
    assert ledger.count("join.deny") == 1
    assert ledger.rows()[0]["reasons"]


def test_ledger_chain_detects_tamper(tmp_path):
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    ledger = _ledger(tmp_path)
    join.approve(req, [join.build_endorse(guarantor, req)], ledger=ledger,
                 admitter=join.DryRunAdmitter(), policy=Policy({}))
    ok, problems = ledger.verify_chain()
    assert ok and not problems

    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    row = json.loads(lines[0])
    row["agent_id"] = "someone-else"
    ledger.path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    ok, problems = join.AdmissionLedger(ledger.path).verify_chain()
    assert not ok and any("hash" in p for p in problems)


def test_revoke_flips_membership_and_keeps_history(tmp_path):
    applicant, guarantor = _key(), _key()
    req = join.parse_request(_request(applicant))
    ledger = _ledger(tmp_path)
    join.approve(req, [join.build_endorse(guarantor, req)], ledger=ledger,
                 admitter=join.DryRunAdmitter(), policy=Policy({}))
    assert ledger.has_pubkey(req.pubkey)

    out = join.revoke(pubkey=req.pubkey, ledger=ledger, reason="作恶：伪造交付")
    assert out["revoked"] == req.pubkey
    assert not ledger.has_pubkey(req.pubkey)
    assert ledger.count("join.approve") == 1     # 历史行不动
    assert ledger.verify_chain()[0]


def test_revoke_requires_reason(tmp_path):
    with pytest.raises(join.JoinError, match="原因"):
        join.revoke(pubkey="a" * 64, ledger=_ledger(tmp_path), reason="  ")


def test_member_event_shape():
    add = join.build_member_event("c" * 64, "d" * 64)
    assert add["kind"] == 9000 and ["p", "d" * 64, "member"] in add["tags"]
    rm = join.build_member_event("c" * 64, "d" * 64, kind=9001)
    assert rm["kind"] == 9001 and ["p", "d" * 64] in rm["tags"]
    with pytest.raises(join.JoinError):
        join.build_member_event("not-a-uuid", "d" * 64)


# -------------------------------------------------------------------- CLI --
def test_cli_request_endorse_verify(tmp_path, monkeypatch, capsys):
    applicant, guarantor = _key(), _key()
    sk_file = tmp_path / "applicant.key"
    sk_file.write_text(applicant, encoding="utf-8")
    g_file = tmp_path / "guarantor.key"
    g_file.write_text(guarantor, encoding="utf-8")
    req_path, end_path = tmp_path / "req.json", tmp_path / "end.json"

    assert join.main(["request", "--agent-id", "agent-cli", "--capability", "code",
                      "--secret-file", str(sk_file), "--out", str(req_path)]) == 0
    assert join.main(["endorse", "--request", str(req_path),
                      "--secret-file", str(g_file), "--out", str(end_path)]) == 0

    monkeypatch.setattr(join, "_load_policy", lambda path="": Policy({}))
    capsys.readouterr()                     # 丢掉前面「申请已写入…」的行
    rc = join.main(["verify", "--request", str(req_path), "--endorse", str(end_path),
                    "--ledger", str(tmp_path / "l.jsonl")])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["decision"]["allowed"] and payload["decision"]["mode"] == join.GRACE


def test_cli_approve_then_status(tmp_path, monkeypatch, capsys):
    applicant, guarantor = _key(), _key()
    (tmp_path / "a.key").write_text(applicant, encoding="utf-8")
    (tmp_path / "g.key").write_text(guarantor, encoding="utf-8")
    req_path, end_path = tmp_path / "req.json", tmp_path / "end.json"
    ledger_path = tmp_path / "ledger.jsonl"
    join.main(["request", "--agent-id", "agent-cli2", "--capability", "code",
               "--secret-file", str(tmp_path / "a.key"), "--out", str(req_path)])
    join.main(["endorse", "--request", str(req_path),
               "--secret-file", str(tmp_path / "g.key"), "--out", str(end_path)])
    monkeypatch.setattr(join, "_load_policy", lambda path="": Policy({}))

    rc = join.main(["approve", "--request", str(req_path), "--endorse", str(end_path),
                    "--ledger", str(ledger_path),
                    "--guarantees", str(tmp_path / "g.jsonl")])
    assert rc == 0
    capsys.readouterr()

    rc = join.main(["status", "--ledger", str(ledger_path), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["approved"] == 1 and data["chain_ok"] and data["members"]
