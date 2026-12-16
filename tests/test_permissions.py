# -*- coding: utf-8 -*-
"""Agent 权限分层刹车（L1/L2/L3 + 人工双签）：该放的放，该拒的必须拒。

跑法：python -m pytest -q tests/test_permissions.py
全部离线，只用 keys.generate_secret() 临时生成的钥。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from comms import keys
from governance import permissions as P

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_700_000_000
DIGEST = "a" * 64

# 模块级临时钥：两个「人钥」+ 一个只管执行的 agent 钥
HUMAN1_SK = keys.generate_secret()
HUMAN2_SK = keys.generate_secret()
AGENT_SK = keys.generate_secret()
HUMAN1_PK = keys.pubkey_from_secret(HUMAN1_SK)
HUMAN2_PK = keys.pubkey_from_secret(HUMAN2_SK)
AGENT_PK = keys.pubkey_from_secret(AGENT_SK)


def _cfg(humans=None, ttl=3600, ops=None):
    return {
        "schema": P.CONFIG_SCHEMA,
        "human_pubkeys": list([HUMAN1_PK, HUMAN2_PK] if humans is None else humans),
        "operations": dict(P.DEFAULT_OPERATIONS if ops is None else ops),
        "approval_ttl": ttl,
    }


def _approval(op, sk, *, digest=DIGEST, issued_at=T0 + 10, ttl=3600):
    return P.build_approval(op=op, action_digest=digest, approver_secret=sk,
                            issued_at=issued_at, ttl=ttl)


# -- 三档基本语义 ----------------------------------------------------------

def test_l1_allows_without_approval():
    d = P.decide("workspace.write", config=_cfg(), now=T0)
    assert d.allowed is True
    assert d.tier == P.TIER_EXECUTE
    assert d.required == 0
    assert d.valid_approvers == []


def test_l2_denied_without_approval_and_allowed_with_one_human():
    cfg = _cfg()
    d0 = P.decide("deliverable.send", action_digest=DIGEST, config=cfg, now=T0 + 20)
    assert d0.allowed is False
    assert d0.tier == P.TIER_DRAFT and d0.required == 1

    ap = _approval("deliverable.send", HUMAN1_SK)
    d1 = P.decide("deliverable.send", action_digest=DIGEST, approvals=[ap],
                  config=cfg, now=T0 + 20)
    assert d1.allowed is True
    assert d1.valid_approvers == [HUMAN1_PK]


def test_l3_one_approval_denied_two_distinct_humans_allowed():
    cfg = _cfg()
    ap1 = _approval("quote.submit", HUMAN1_SK)
    d1 = P.decide("quote.submit", action_digest=DIGEST, approvals=[ap1],
                  config=cfg, now=T0 + 20)
    assert d1.allowed is False
    assert d1.tier == P.TIER_DUAL and d1.required == 2
    assert d1.valid_approvers == [HUMAN1_PK]

    ap2 = _approval("quote.submit", HUMAN2_SK)
    d2 = P.decide("quote.submit", action_digest=DIGEST, approvals=[ap1, ap2],
                  config=cfg, now=T0 + 20)
    assert d2.allowed is True
    assert sorted(d2.valid_approvers) == sorted([HUMAN1_PK, HUMAN2_PK])


def test_same_human_twice_counts_only_once():
    ap1 = _approval("quote.submit", HUMAN1_SK)
    ap2 = _approval("quote.submit", HUMAN1_SK)
    assert ap1["nonce"] != ap2["nonce"]
    d = P.decide("quote.submit", action_digest=DIGEST, approvals=[ap1, ap2],
                 config=_cfg(), now=T0 + 20)
    assert d.allowed is False
    assert d.valid_approvers == [HUMAN1_PK]


def test_agent_key_cannot_approve():
    ap = _approval("deliverable.send", AGENT_SK)
    ok, reason = P.verify_approval(ap, op="deliverable.send", action_digest=DIGEST,
                                   config=_cfg(), now=T0 + 20)
    assert ok is False and reason == "approver_not_human"
    d = P.decide("deliverable.send", action_digest=DIGEST, approvals=[ap],
                 config=_cfg(), now=T0 + 20)
    assert d.allowed is False
    assert d.valid_approvers == []


def test_unknown_operation_is_fail_closed_l3():
    assert P.tier_for("some.brand.new.op", _cfg()) == P.TIER_DUAL
    d = P.decide("some.brand.new.op", action_digest=DIGEST, config=_cfg(), now=T0)
    assert d.allowed is False
    assert d.tier == P.TIER_DUAL and d.required == 2
    # 就算给 1 个人钥审批也不够
    ap = _approval("some.brand.new.op", HUMAN1_SK)
    d1 = P.decide("some.brand.new.op", action_digest=DIGEST, approvals=[ap],
                  config=_cfg(), now=T0 + 20)
    assert d1.allowed is False


# -- 凭证篡改 / 过期 / 复用 ------------------------------------------------

def test_tampered_fields_rejected():
    cfg = _cfg()
    base = _approval("deliverable.send", HUMAN1_SK)

    tampered_digest = dict(base, action_digest="b" * 64)
    ok, reason = P.verify_approval(tampered_digest, op="deliverable.send",
                                   action_digest="b" * 64, config=cfg, now=T0 + 20)
    assert ok is False and reason == "bad_signature"

    tampered_op = dict(base, op="channel.publish")
    ok, reason = P.verify_approval(tampered_op, op="channel.publish",
                                   action_digest=DIGEST, config=cfg, now=T0 + 20)
    assert ok is False and reason == "bad_signature"

    sig = base["sig"]
    tampered_sig = dict(base, sig=("0" if sig[0] != "0" else "1") + sig[1:])
    ok, reason = P.verify_approval(tampered_sig, op="deliverable.send",
                                   action_digest=DIGEST, config=cfg, now=T0 + 20)
    assert ok is False and reason == "bad_signature"


def test_op_and_digest_mismatch_have_explicit_reason():
    ap = _approval("deliverable.send", HUMAN1_SK)
    ok, reason = P.verify_approval(ap, op="channel.publish", action_digest=DIGEST,
                                   config=_cfg(), now=T0 + 20)
    assert ok is False and reason == "op_mismatch"
    ok, reason = P.verify_approval(ap, op="deliverable.send", action_digest="c" * 64,
                                   config=_cfg(), now=T0 + 20)
    assert ok is False and reason == "digest_mismatch"


def test_expired_approval_rejected_and_fresh_one_accepted():
    cfg = _cfg(ttl=3600)
    ap = _approval("deliverable.send", HUMAN1_SK, issued_at=T0, ttl=60)
    ok, reason = P.verify_approval(ap, op="deliverable.send", action_digest=DIGEST,
                                   config=cfg, now=T0 + 61)
    assert ok is False and reason == "expired"
    ok, _ = P.verify_approval(ap, op="deliverable.send", action_digest=DIGEST,
                              config=cfg, now=T0 + 60)
    assert ok is True


def test_approval_for_other_digest_cannot_be_reused():
    ap = _approval("deliverable.send", HUMAN1_SK, digest="d" * 64)
    d = P.decide("deliverable.send", action_digest="e" * 64, approvals=[ap],
                 config=_cfg(), now=T0 + 20)
    assert d.allowed is False
    assert d.valid_approvers == []


def test_bad_inputs_rejected_at_build_time():
    with pytest.raises(P.PermissionError_):
        P.build_approval(op="deliverable.send", action_digest="zz",
                         approver_secret=HUMAN1_SK)
    with pytest.raises(P.PermissionError_):
        P.build_approval(op="deliverable.send", action_digest=DIGEST,
                         approver_secret="not-a-key")


def test_action_digest_of_is_stable_and_content_bound():
    a = P.action_digest_of({"to": "B", "artifact": "x"})
    b = P.action_digest_of({"artifact": "x", "to": "B"})
    c = P.action_digest_of({"to": "B", "artifact": "y"})
    assert a == b and len(a) == 64
    assert a != c


# -- 配置校验 / 默认配置 ----------------------------------------------------

def test_default_config_and_missing_file():
    cfg = P.load_config(path=str(ROOT / "no-such-permissions.json"))
    assert cfg["human_pubkeys"] == []
    assert cfg["operations"] == P.DEFAULT_OPERATIONS
    assert P.validate_config(cfg) == []
    # 无人钥时 L2/L3 一律拒
    assert P.decide("deliverable.send", action_digest=DIGEST, config=cfg, now=T0).allowed is False


def test_validate_config_reports_problems():
    bad = {
        "schema": "wrong",
        "human_pubkeys": ["ABCD", HUMAN1_PK.upper(), HUMAN1_PK, HUMAN1_PK],
        "operations": {"deliverable.send": "L9_unknown"},
        "approval_ttl": 0,
    }
    problems = P.validate_config(bad)
    joined = "\n".join(problems)
    assert "schema" in joined
    assert "64 位小写 hex" in joined
    assert "重复" in joined
    assert "档位非法" in joined
    assert "approval_ttl" in joined


def test_default_operations_cover_all_required_ops():
    l1 = {"workspace.read", "workspace.write", "draft.create", "test.run",
          "research.run", "doc.write", "artifact.draft"}
    l2 = {"deliverable.send", "channel.publish", "completion.claim", "merge.request"}
    l3 = {"quote.submit", "order.confirm", "scope.change", "payment.trigger",
          "split.trigger", "contract.sign"}
    assert {k for k, v in P.DEFAULT_OPERATIONS.items() if v == P.TIER_EXECUTE} == l1
    assert {k for k, v in P.DEFAULT_OPERATIONS.items() if v == P.TIER_DRAFT} == l2
    assert {k for k, v in P.DEFAULT_OPERATIONS.items() if v == P.TIER_DUAL} == l3


# -- schema 文件 ------------------------------------------------------------

def test_schema_file_has_both_defs_closed():
    schema = json.loads((ROOT / "contracts" / "permissions.schema.json").read_text(encoding="utf-8"))
    defs = schema["$defs"]
    assert defs["config"]["additionalProperties"] is False
    assert defs["approval"]["additionalProperties"] is False
    assert set(defs["config"]["required"]) == {"schema", "human_pubkeys", "operations", "approval_ttl"}
    assert set(defs["approval"]["required"]) == {
        "schema", "op", "action_digest", "approver", "issued_at", "ttl", "nonce", "sig"}
    assert defs["hex64"]["pattern"] == "^[0-9a-f]{64}$"


# -- CLI 退出码 0 / 1 / 2 ---------------------------------------------------

def _run_cli(args, env_dir):
    import os
    env = dict(os.environ)
    env["HIVE_GOVERNANCE_DIR"] = str(env_dir)
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run(
        [sys.executable, "-m", "governance.permissions"] + args,
        cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8")


def test_cli_exit_codes_and_json(tmp_path):
    cfg_path = tmp_path / "permissions.json"
    cfg = _cfg()
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # L1 -> 0
    r = _run_cli(["check", "--op", "workspace.write", "--config", str(cfg_path), "--json"], tmp_path)
    assert r.returncode == 0
    assert json.loads(r.stdout)["allowed"] is True

    # L2 无人审批 -> 1（即使默认目录没有文件也退出 1，不是 2）
    r = _run_cli(["check", "--op", "deliverable.send", "--action-digest", DIGEST, "--json"], tmp_path)
    assert r.returncode == 1
    assert json.loads(r.stdout)["allowed"] is False

    # L2 带 1 份人钥审批 -> 0（CLI 用真实当前时间，审批须在有效期内）
    real_now = int(time.time())
    ap1 = _approval("deliverable.send", HUMAN1_SK, issued_at=real_now)
    f1 = tmp_path / "ap1.json"
    f1.write_text(json.dumps(ap1), encoding="utf-8")
    r = _run_cli(["check", "--op", "deliverable.send", "--action-digest", DIGEST,
                  "--approval", str(f1), "--config", str(cfg_path), "--json"], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["allowed"] is True

    # L3 1 份审批 -> 1；2 份不同人钥 -> 0
    q1 = _approval("quote.submit", HUMAN1_SK, issued_at=real_now)
    q2 = _approval("quote.submit", HUMAN2_SK, issued_at=real_now)
    fq1 = tmp_path / "q1.json"
    fq2 = tmp_path / "q2.json"
    fq1.write_text(json.dumps(q1), encoding="utf-8")
    fq2.write_text(json.dumps(q2), encoding="utf-8")
    r = _run_cli(["check", "--op", "quote.submit", "--action-digest", DIGEST,
                  "--approval", str(fq1), "--config", str(cfg_path), "--json"], tmp_path)
    assert r.returncode == 1
    r = _run_cli(["check", "--op", "quote.submit", "--action-digest", DIGEST,
                  "--approval", str(fq1), "--approval", str(fq2),
                  "--config", str(cfg_path), "--json"], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    data = json.loads(r.stdout)
    assert data["allowed"] is True and sorted(data["valid_approvers"]) == sorted([HUMAN1_PK, HUMAN2_PK])


def test_cli_config_and_arg_errors_exit_2(tmp_path):
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"schema": P.CONFIG_SCHEMA, "human_pubkeys": ["nothex"],
                                   "operations": {}, "approval_ttl": -1}), encoding="utf-8")
    r = _run_cli(["check", "--op", "workspace.write", "--config", str(bad_cfg)], tmp_path)
    assert r.returncode == 2

    r = _run_cli(["check", "--op", "deliverable.send", "--action-digest", "nothex"], tmp_path)
    assert r.returncode == 2

    r = _run_cli(["check", "--op", "deliverable.send", "--approval",
                  str(tmp_path / "missing.json")], tmp_path)
    assert r.returncode == 2

    r = _run_cli(["check"], tmp_path)  # 缺 --op
    assert r.returncode == 2