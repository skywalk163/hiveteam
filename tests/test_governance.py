# -*- coding: utf-8 -*-
"""治理门禁测试（T-0771/T-0777）：策略、凭证、门禁、冻结、链完整性。

全部离线：只用临时钥与 tmp 目录，不连 relay、不读真实密钥。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from comms import keys                                    # noqa: E402
from governance import gate as gate_mod                   # noqa: E402
from governance import policy as policy_mod               # noqa: E402
from governance import receipt as receipt_mod             # noqa: E402


@pytest.fixture()
def gov(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_GOVERNANCE_DIR", str(tmp_path / "governance"))
    g = gate_mod.open_gate()
    g.dir.mkdir(parents=True, exist_ok=True)
    return g


def _seats(n=3):
    secrets = [keys.generate_secret() for _ in range(n)]
    return secrets, [keys.pubkey_from_secret(s) for s in secrets]


def _write_policy(g, pks, *, t=2, ops=None, epoch=1):
    data = {"schema": policy_mod.POLICY_SCHEMA, "epoch": epoch, "threshold": t,
            "seats": [{"id": "seat-%d" % (i + 1), "label": "", "pubkey": pk, "commit": ""}
                      for i, pk in enumerate(pks)],
            "ops": ops if ops is not None else json.loads(json.dumps(policy_mod.DEFAULT_OPS)),
            "freeze_ttl": 86400, "missing_ttl": 14 * 86400}
    policy_mod.save_policy(policy_mod.Policy(data), g.policy_path)
    return policy_mod.Policy(data)


def _signed_receipt(g, policy, secrets, op="member.add", params=None, signers=(0, 1)):
    _p, head = g.head()
    rec = receipt_mod.build_receipt(op=op, params=params or {"channel": "c1", "pubkey": "a" * 64},
                                    prev=head, epoch=policy.epoch, seq=g.next_seq())
    for i in signers:
        rec = receipt_mod.add_approval(rec, seat="seat-%d" % (i + 1), secret=secrets[i])
    return rec


# --------------------------------------------------------------------------- #
# 策略
# --------------------------------------------------------------------------- #
def test_default_policy_is_two_of_three():
    data = json.loads(json.dumps(policy_mod.DEFAULT_POLICY))
    p = policy_mod.Policy(data)
    assert p.n == 3 and p.t == 2
    assert p.threshold_for("member.add") == 2
    assert p.threshold_for("relay.config") == 3
    assert p.configured_seats() == []


def test_validate_rejects_duplicate_seat_and_bad_pubkey():
    secrets, pks = _seats(2)
    bad = {"schema": policy_mod.POLICY_SCHEMA, "epoch": 1, "threshold": 2,
           "seats": [{"id": "seat-1", "pubkey": pks[0]}, {"id": "seat-1", "pubkey": pks[1]}],
           "ops": json.loads(json.dumps(policy_mod.DEFAULT_OPS)), "freeze_ttl": 1, "missing_ttl": 1}
    problems = policy_mod.validate(policy_mod.Policy(bad))
    assert any("席位 id" in p for p in problems)

    bad["seats"][1] = {"id": "seat-2", "pubkey": "zz"}
    problems = policy_mod.validate(policy_mod.Policy(bad))
    assert any("64 位 hex" in p for p in problems)


def test_threshold_never_exceeds_configured_seats(gov):
    secrets, pks = _seats(3)
    _write_policy(gov, pks[:1], t=3)
    assert gov.policy().threshold_for("member.add") == 1


# --------------------------------------------------------------------------- #
# 凭证
# --------------------------------------------------------------------------- #
def test_receipt_id_covers_op_and_params(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)
    rec = _signed_receipt(gov, policy, secrets)
    ok, problems = receipt_mod.verify_receipt(rec, policy, prev_expected=gate_mod.GENESIS)
    assert ok, problems

    tampered = json.loads(json.dumps(rec))
    tampered["params"]["channel"] = "c2"
    ok, problems = receipt_mod.verify_receipt(tampered, policy, prev_expected=gate_mod.GENESIS)
    assert not ok
    assert any("params_hash" in p or "id 不符" in p for p in problems)


def test_receipt_rejects_duplicate_seat_approvals(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)
    rec = _signed_receipt(gov, policy, secrets, signers=(0,))
    again = receipt_mod.add_approval(rec, seat="seat-1", secret=secrets[0])
    assert len(again["approvals"]) == 1


# --------------------------------------------------------------------------- #
# 门禁
# --------------------------------------------------------------------------- #
def test_gate_requires_threshold(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)

    one = _signed_receipt(gov, policy, secrets, signers=(0,))
    report = gov.check("member.add", one)
    assert not report["ok"] and "少于门槛" in " ".join(report["problems"])

    two = _signed_receipt(gov, policy, secrets, signers=(0, 1))
    report = gov.check("member.add", two)
    assert report["ok"], report["problems"]
    assert report["signed"] == ["seat-1", "seat-2"]

    # 高门槛操作：2 签不够
    report = gov.check("relay.config", two)
    assert not report["ok"]


def test_gate_blocks_missing_receipt_when_configured(gov):
    secrets, pks = _seats(3)
    _write_policy(gov, pks)
    report = gov.check("member.add", None)
    assert not report["ok"]
    assert any("没有凭证" in p for p in report["problems"])


def test_gate_blocks_replay_after_commit(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)
    rec = _signed_receipt(gov, policy, secrets)
    assert gov.check("member.add", rec)["ok"]
    gov.append(rec)
    report = gov.check("member.add", rec)
    assert not report["ok"]
    assert any("prev" in p for p in report["problems"])


def test_gate_blocks_wrong_op_reuse(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)
    rec = _signed_receipt(gov, policy, secrets, op="member.add")
    report = gov.check("member.remove", rec)
    assert not report["ok"]


def test_freeze_blocks_then_expires(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)
    rec = _signed_receipt(gov, policy, secrets)
    gov.arm_freeze(by_pubkey=pks[0], scope=["member.add"], ttl=3600, reason="演练")
    report = gov.check("member.add", rec)
    assert not report["ok"] and any("冻结" in p for p in report["problems"])

    # 到期后自动失效（读时按 at+ttl 判，不靠后台任务）
    gov.arm_freeze(by_pubkey=pks[0], scope=["member.add"], ttl=-1, reason="已过期")
    assert gov.check("member.add", rec)["ok"]
    assert gov.lift_freeze() is True


def test_self_check_detects_broken_chain(gov):
    secrets, pks = _seats(3)
    policy = _write_policy(gov, pks)
    rec = _signed_receipt(gov, policy, secrets)
    path = gov.append(rec)

    good = gov.self_check()
    assert good["ok"], good

    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["prev"] = "1" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")
    bad = gov.self_check()
    assert not bad["ok"] and bad["chain_problems"]


def test_attendance_records_each_decision(gov):
    secrets, pks = _seats(3)
    _write_policy(gov, pks)
    gov.check("member.add", None)
    rows = [json.loads(line) for line in gov.attendance_path.read_text(encoding="utf-8").splitlines()]
    assert rows and rows[0]["op"] == "member.add" and rows[0]["ok"] is False
