# -*- coding: utf-8 -*-
"""分润角色绑定（governance.splits）：比例、四元组、版本化调权与最大余数法试算。

跑法：python -m pytest -q tests/test_splits.py
全部离线；不碰真实资金。
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from governance import splits as S

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_700_000_000

AGENT = {r: ("%064x" % (i + 1)) for i, r in enumerate(S.ROLES)}
OPC = {r: ("%064x" % (i + 11)) for i, r in enumerate(S.ROLES)}


def _bindings():
    return {r: {"agent_pubkey": AGENT[r], "opc_pubkey": OPC[r]} for r in S.ROLES}


def _plan(**kw):
    return S.new_plan("deal-001", _bindings(), created_at=T0, **kw)


def _adjust(plan, changes=None, **kw):
    args = dict(
        changes={"delivery": 6000, "review": 1000} if changes is None else changes,
        reason="交付质量高，按签名记录调权",
        evidence_refs=["commit:abc123", "event:" + "e" * 64],
        approver="a" * 64,
        adjusted_at=T0 + 100,
    )
    args.update(kw)
    return S.adjust_plan(plan, **args)


# -- 计划创建与校验 ----------------------------------------------------------

def test_default_template_sum_and_new_plan_valid():
    assert sum(S.DEFAULT_TEMPLATE_BP.values()) == 10000
    assert S.DEFAULT_TEMPLATE_BP == {"acquisition": 2000, "delivery": 5500,
                                     "review": 1500, "reserve": 1000}
    plan = _plan()
    assert plan["schema"] == S.SPLIT_SCHEMA
    assert plan["version"] == 1
    assert plan["history"] == []
    assert S.validate_plan(plan) == []
    assert [r["role"] for r in plan["roles"]] == list(S.ROLES)


def test_share_sum_not_10000_rejected():
    bad_shares = dict(S.DEFAULT_TEMPLATE_BP, delivery=5000)
    with pytest.raises(S.SplitError):
        _plan(shares=bad_shares)
    plan = _plan()
    plan["roles"][1]["share_bp"] = 5000
    problems = S.validate_plan(plan)
    assert any("总和" in p for p in problems)


def test_duplicate_or_missing_role_rejected():
    with pytest.raises(S.SplitError):
        S.new_plan("d", {}, created_at=T0)
    b = _bindings()
    del b["review"]
    with pytest.raises(S.SplitError):
        S.new_plan("d", b, created_at=T0)

    plan = _plan()
    plan["roles"][3]["role"] = "delivery"
    problems = S.validate_plan(plan)
    assert any("不重不漏" in p or "不重" in p for p in problems)


def test_same_agent_bound_to_two_roles_rejected():
    b = _bindings()
    b["delivery"]["agent_pubkey"] = b["acquisition"]["agent_pubkey"]
    with pytest.raises(S.SplitError):
        S.new_plan("d", b, created_at=T0)
    plan = _plan()
    plan["roles"][1]["agent_pubkey"] = plan["roles"][0]["agent_pubkey"]
    assert any("同一 agent_pubkey" in p for p in S.validate_plan(plan))


def test_same_opc_can_hold_multiple_roles():
    b = _bindings()
    b["delivery"]["opc_pubkey"] = b["acquisition"]["opc_pubkey"]  # 同一 OPC 可多角色
    plan = S.new_plan("d", b, created_at=T0)
    assert S.validate_plan(plan) == []


def test_invalid_pubkey_and_bad_share_types_rejected():
    b = _bindings()
    b["review"]["agent_pubkey"] = "NOTHEX"
    with pytest.raises(S.SplitError):
        S.new_plan("d", b, created_at=T0)
    b2 = _bindings()
    b2["review"]["opc_pubkey"] = "A" * 64  # 大写不接受
    with pytest.raises(S.SplitError):
        S.new_plan("d", b2, created_at=T0)

    for bad in (True, 5500.0, "5500", -1):
        shares = dict(S.DEFAULT_TEMPLATE_BP, delivery=bad)
        with pytest.raises(S.SplitError):
            _plan(shares=shares)

    plan = _plan()
    plan["roles"][1]["share_bp"] = True
    assert any("share_bp" in p for p in S.validate_plan(plan))
    plan2 = _plan()
    plan2["roles"][1]["share_bp"] = 5500.0
    assert any("share_bp" in p for p in S.validate_plan(plan2))


# -- 版本化调权 --------------------------------------------------------------

def test_adjust_plan_v2_old_unchanged_and_history():
    plan = _plan()
    before = copy.deepcopy(plan)
    v2 = _adjust(plan, changes={"delivery": 6000, "review": 1000})
    assert plan == before                       # 旧计划不被原地修改
    assert v2["version"] == 2
    assert plan["version"] == 1
    assert sum(r["share_bp"] for r in v2["roles"]) == 10000
    shares = {r["role"]: r["share_bp"] for r in v2["roles"]}
    assert shares["delivery"] == 6000 and shares["review"] == 1000
    assert shares["acquisition"] == 2000 and shares["reserve"] == 1000
    assert len(v2["history"]) == 1
    h = v2["history"][0]
    assert h["version"] == 2
    assert h["changes"] == {"delivery": 6000, "review": 1000}
    assert h["reason"] and h["evidence_refs"] == ["commit:abc123", "event:" + "e" * 64]
    assert h["approver"] == "a" * 64 and h["adjusted_at"] == T0 + 100
    assert S.validate_plan(v2) == []
    # 再调一次 -> v3，保留全部 history
    v3 = _adjust(v2, changes={"delivery": 5500, "review": 1500}, reason="恢复默认")
    assert v3["version"] == 3 and len(v3["history"]) == 2
    assert plan == before and v2["version"] == 2


def test_adjust_rejects_empty_evidence_and_bad_inputs():
    plan = _plan()
    with pytest.raises(S.SplitError):
        _adjust(plan, reason="")
    with pytest.raises(S.SplitError):
        _adjust(plan, reason="   ")
    with pytest.raises(S.SplitError):
        _adjust(plan, evidence_refs=[])
    with pytest.raises(S.SplitError):
        _adjust(plan, evidence_refs=[""])
    with pytest.raises(S.SplitError):
        _adjust(plan, approver="")
    with pytest.raises(S.SplitError):
        _adjust(plan, approver="zz" * 32)
    with pytest.raises(S.SplitError):
        _adjust(plan, changes={"unknown_role": 1000})
    with pytest.raises(S.SplitError):
        _adjust(plan, changes={"delivery": 6000.0, "review": 1000})
    with pytest.raises(S.SplitError):
        _adjust(plan, changes={"delivery": 7000})  # 总和 11000
    assert plan["version"] == 1 and plan["history"] == []


# -- 分配试算 ----------------------------------------------------------------

def test_allocation_default_100000():
    plan = _plan()
    out = S.compute_allocation(plan, 100000)
    assert out["deal_id"] == "deal-001" and out["version"] == 1
    assert out["base_amount_minor"] == 100000
    assert out["total_minor"] == 100000
    amounts = {x["role"]: x["amount_minor"] for x in out["lines"]}
    assert amounts == {"acquisition": 20000, "delivery": 55000,
                       "review": 15000, "reserve": 10000}
    assert sum(x["amount_minor"] for x in out["lines"]) == 100000
    assert [x["role"] for x in out["lines"]] == list(S.ROLES)


def test_allocation_uses_adjusted_shares():
    v2 = _adjust(_plan(), changes={"delivery": 6000, "review": 1000})
    out = S.compute_allocation(v2, 100000)
    assert out["version"] == 2
    amounts = {x["role"]: x["amount_minor"] for x in out["lines"]}
    assert amounts == {"acquisition": 20000, "delivery": 60000,
                       "review": 10000, "reserve": 10000}


def test_allocation_base_zero_and_invalid_base():
    plan = _plan()
    out = S.compute_allocation(plan, 0)
    assert out["total_minor"] == 0
    assert all(x["amount_minor"] == 0 for x in out["lines"])
    for bad in (-1, True, 1.5, "100", None):
        with pytest.raises(S.SplitError):
            S.compute_allocation(plan, bad)


def test_allocation_largest_remainder_and_sum_exact():
    plan = _plan()
    for base in (1, 2, 3, 7, 99, 101, 12345, 999999):
        out = S.compute_allocation(plan, base)
        assert out["total_minor"] == base
        assert sum(x["amount_minor"] for x in out["lines"]) == base
    # base=1：余数最大的是 delivery（5500）-> 1 分给 delivery
    out1 = S.compute_allocation(plan, 1)
    a1 = {x["role"]: x["amount_minor"] for x in out1["lines"]}
    assert a1 == {"acquisition": 0, "delivery": 1, "review": 0, "reserve": 0}
    # base=3：floor 得 delivery=1，剩 2 分给余数最大的 delivery(6500) 与 acquisition(6000)
    out3 = S.compute_allocation(plan, 3)
    a3 = {x["role"]: x["amount_minor"] for x in out3["lines"]}
    assert a3 == {"acquisition": 1, "delivery": 2, "review": 0, "reserve": 0}


def test_allocation_tie_broken_by_roles_order():
    equal = {r: 2500 for r in S.ROLES}
    plan = _plan(shares=equal)
    out1 = S.compute_allocation(plan, 1)
    assert {x["role"]: x["amount_minor"] for x in out1["lines"]} == {
        "acquisition": 1, "delivery": 0, "review": 0, "reserve": 0}
    out2 = S.compute_allocation(plan, 2)
    assert {x["role"]: x["amount_minor"] for x in out2["lines"]} == {
        "acquisition": 1, "delivery": 1, "review": 0, "reserve": 0}
    out3 = S.compute_allocation(plan, 3)
    assert {x["role"]: x["amount_minor"] for x in out3["lines"]} == {
        "acquisition": 1, "delivery": 1, "review": 1, "reserve": 0}


def test_json_roundtrip_still_valid():
    v2 = _adjust(_plan())
    raw = json.dumps(v2, ensure_ascii=False)
    assert S.validate_plan(json.loads(raw)) == []
    out = S.compute_allocation(json.loads(raw), 10000)
    assert out["total_minor"] == 10000


# -- CLI ---------------------------------------------------------------------

def _run_cli(args):
    env = dict(__import__("os").environ)
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run([sys.executable, "-m", "governance.splits"] + args,
                          cwd=str(ROOT), env=env, capture_output=True,
                          text=True, encoding="utf-8")


def test_cli_validate_and_calc(tmp_path):
    plan = _plan()
    good = tmp_path / "plan.json"
    good.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    r = _run_cli(["validate", "--file", str(good), "--json"])
    assert r.returncode == 0
    assert json.loads(r.stdout) == {"ok": True, "problems": []}

    bad_plan = copy.deepcopy(plan)
    bad_plan["roles"][0]["share_bp"] = 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(bad_plan), encoding="utf-8")
    r = _run_cli(["validate", "--file", str(bad)])
    assert r.returncode == 1
    assert "INVALID" in r.stdout

    r = _run_cli(["validate", "--file", str(tmp_path / "missing.json")])
    assert r.returncode == 2

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    r = _run_cli(["validate", "--file", str(broken)])
    assert r.returncode == 2

    r = _run_cli(["calc", "--file", str(good), "--base-minor", "100000", "--json"])
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert data["total_minor"] == 100000
    assert sum(x["amount_minor"] for x in data["lines"]) == 100000

    r = _run_cli(["calc", "--file", str(good), "--base-minor", "-5"])
    assert r.returncode == 1
    r = _run_cli(["calc", "--file", str(bad), "--base-minor", "100"])
    assert r.returncode == 1
    r = _run_cli(["calc", "--base-minor", "100"])  # 缺 --file
    assert r.returncode == 2


# -- 常量 / schema ------------------------------------------------------------

def test_constants_and_schema_file():
    assert S.SPLIT_SCHEMA == "hiveteam.split-plan/v1"
    assert S.ROLES == ("acquisition", "delivery", "review", "reserve")
    assert S.SETTLEMENT_OP == "split.trigger"
    schema = json.loads((ROOT / "contracts" / "split-plan.schema.json").read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"schema", "deal_id", "version", "created_at",
                                       "roles", "history"}
    assert schema["$defs"]["role_binding"]["additionalProperties"] is False
    assert schema["$defs"]["history_entry"]["additionalProperties"] is False
    assert set(schema["$defs"]["role_binding"]["required"]) == set(S.ROLE_FIELDS)
    assert set(schema["$defs"]["history_entry"]["required"]) == set(S.HISTORY_FIELDS)