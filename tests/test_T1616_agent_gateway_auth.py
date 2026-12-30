# -*- coding: utf-8 -*-
"""T-1616 验收：外网 Agent 网关核心（令牌哈希鉴权 / 限流 / 审计 / 安全投影）。"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agent_gateway as gw  # noqa: E402
import business_view  # noqa: E402


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _write_tokens(tmp_path, lines):
    p = tmp_path / "tokens.txt"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def test_valid_token_and_agent_scope(tmp_path):
    token = "tok-valid-secret-0001"
    tf = _write_tokens(tmp_path, [f"agent-a:{_hash(token)}:agent:60"])
    res = gw.verify_token("Bearer " + token, ["tasks:read"], tokens_file=tf, now=1000)
    assert res["ok"] is True and res["status"] == 200
    assert res["agent_id"] == "agent-a"
    assert "tasks:read" in res["scopes"]
    assert res["quota_per_min"] == 60
    # 无 scope 要求也放行
    assert gw.verify_token("bearer " + token, None, tokens_file=tf, now=1000)["ok"]


def test_missing_and_invalid_token_are_401(tmp_path):
    token = "tok-valid-secret-0002"
    tf = _write_tokens(tmp_path, [
        "# comment",
        "",
        f"agent-a:sha256:{_hash(token)}:tasks:read:30",
        "bad line without enough parts",
        "bad-id-!!!:nothex:agent:5",
    ])
    for header in ("", None, "Basic abc", "Bearer ", "Bearer wrong-token"):
        res = gw.verify_token(header, ["tasks:read"], tokens_file=tf, now=1000)
        assert res["ok"] is False and res["status"] == 401
        assert res["error"] in ("missing_token", "invalid_token")
    # 缺省无 tokens 文件 → 全部拒绝
    res = gw.verify_token("Bearer " + token, ["tasks:read"],
                          tokens_file=tmp_path / "missing.txt", now=1000)
    assert res["ok"] is False and res["status"] == 401


def test_wrong_scope_403_and_admin_scope(tmp_path):
    token = "tok-scope-secret-0003"
    tf = _write_tokens(tmp_path, [f"agent-b:{_hash(token)}:tasks:read:60"])
    res = gw.verify_token("Bearer " + token, ["submissions:write"], tokens_file=tf, now=1000)
    assert res["ok"] is False and res["status"] == 403
    assert res["error"] == "insufficient_scope"
    # admin 令牌包含普通能力 + admin
    admin = "tok-admin-secret-0004"
    tf2 = tmp_path / "admin.txt"
    tf2.write_text(f"admin-1:{_hash(admin)}:admin:10\n", encoding="utf-8")
    ok = gw.verify_token("Bearer " + admin, ["admin", "tasks:read"], tokens_file=tf2, now=1000)
    assert ok["ok"] is True and ok["agent_id"] == "admin-1"


def test_expired_token_401(tmp_path):
    token = "tok-expired-secret-0005"
    tf = _write_tokens(tmp_path, [f"agent-c:{_hash(token)}:agent:60:900"])
    res = gw.verify_token("Bearer " + token, ["tasks:read"], tokens_file=tf, now=1000)
    assert res["ok"] is False and res["status"] == 401
    assert res["error"] == "token_expired"
    # 过期前可用
    res2 = gw.verify_token("Bearer " + token, ["tasks:read"], tokens_file=tf, now=899)
    assert res2["ok"] is True


def test_token_comparison_uses_constant_time(monkeypatch, tmp_path):
    token = "tok-ct-secret-0006"
    tf = _write_tokens(tmp_path, [f"agent-d:{_hash(token)}:agent:60"])
    calls = {"n": 0}
    real = gw.hmac.compare_digest

    def wrapped(a, b):
        calls["n"] += 1
        return real(a, b)

    monkeypatch.setattr(gw.hmac, "compare_digest", wrapped)
    assert gw.verify_token("Bearer " + token, ["tasks:read"], tokens_file=tf, now=1000)["ok"]
    assert calls["n"] >= 1


def test_rate_limit_quota_and_retry_after(tmp_path):
    token = "tok-rate-secret-0007"
    tf = _write_tokens(tmp_path, [f"agent-e:{_hash(token)}:agent:2"])
    gw.reset_rate_limits("agent-e")
    now = 10_000.0
    r1 = gw.rate_limit("agent-e", now, tokens_file=tf)
    r2 = gw.rate_limit("agent-e", now + 1, tokens_file=tf)
    r3 = gw.rate_limit("agent-e", now + 2, tokens_file=tf)
    assert r1["allowed"] and r1["remaining"] == 1
    assert r2["allowed"] and r2["remaining"] == 0
    assert r3["allowed"] is False and r3["limit"] == 2
    assert r3["retry_after"] >= 1
    # 滑窗过期后恢复
    r4 = gw.rate_limit("agent-e", now + 62, tokens_file=tf)
    assert r4["allowed"] is True
    # quota 0 = 不限流
    tiny = tmp_path / "unlim.txt"
    tiny.write_text(f"agent-u:{_hash('x')}:agent:0\n", encoding="utf-8")
    for _ in range(5):
        assert gw.rate_limit("agent-u", now, tokens_file=tiny)["allowed"] is True
    gw.reset_rate_limits("agent-e")


def test_audit_jsonl_has_chain_and_no_plaintext(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv(gw.AUDIT_ENV, str(audit))
    secret = "tok-plaintext-should-never-appear-0008"
    hdr = "Bearer " + secret
    rec1 = gw.audit_event("agent.tasks.list", agent_id="agent-a", ok=True,
                          method="GET", path="/api/agent/tasks",
                          headers={"Authorization": hdr}, reason=f"token={secret}")
    rec2 = gw.audit_event("agent.access.denied", agent_id="agent-x", ok=False,
                          reason="invalid_token", note=hdr)
    text = audit.read_text(encoding="utf-8")
    assert secret not in text
    assert "Bearer ***" in text or "***" in text
    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert len(lines) == 2
    assert lines[0]["entry_hash"] and lines[0]["prev_hash"] == ""
    assert lines[1]["prev_hash"] == lines[0]["entry_hash"]
    assert rec1["event"] == "agent.tasks.list" and rec2["ok"] is False
    # 既有 business audit 哈希链校验可接受这些条目
    chain = business_view.verify_audit_chain(audit_path=audit)
    assert chain["ok"] is True and chain["checked"] == 2


def _sample_cards():
    return [
        {"id": "T-0001", "title": "可领任务", "state": "ready", "series": "s1",
         "owner": "alice", "agent": "alice", "lease": {"lease_id": "x"},
         "internal_path": "/home/secret/repo", "business_outcome": "交付 A",
         "paths": ["scripts/a.py"], "verify": ["pytest -q tests/test_a.py"],
         "needs": ["python"], "complexity": "medium"},
        {"id": "T-0002", "title": "已完成任务", "state": "done", "series": "s1",
         "owner": "bob", "paths": ["scripts/b.py"], "verify": []},
        {"id": "T-0003", "title": "运行中任务", "state": "running", "series": "s2",
         "owner": "carol", "paths": [], "verify": []},
    ]


def test_list_tasks_projects_only_safe_fields():
    out = gw.list_tasks(_sample_cards(), state="ready", limit=10, offset=0)
    assert out["schema"] == gw.TASKS_SCHEMA
    assert out["total"] == 1 and out["count"] == 1
    task = out["tasks"][0]
    assert task["id"] == "T-0001" and task["allowed_to_submit"] is True
    assert task["state_label"] == "ready"
    assert set(task) == {
        "id", "title", "series", "business_outcome", "paths", "verify",
        "needs", "complexity", "state_label", "allowed_to_submit",
    }
    for forbidden in ("owner", "agent", "lease", "internal_path"):
        assert forbidden not in task
    # state=all 返回全部但仍是安全投影；series 过滤
    all_out = gw.list_tasks(_sample_cards(), state="all", limit=10)
    assert all_out["total"] == 3
    assert all("owner" not in t for t in all_out["tasks"])
    done = [t for t in all_out["tasks"] if t["id"] == "T-0002"][0]
    assert done["allowed_to_submit"] is False and done["state_label"] == "done"
    s2 = gw.list_tasks(_sample_cards(), state="all", series="s2")
    assert [t["id"] for t in s2["tasks"]] == ["T-0003"]
    # 分页
    page = gw.list_tasks(_sample_cards(), state="all", limit=1, offset=1)
    assert page["total"] == 3 and page["count"] == 1 and page["tasks"][0]["id"] == "T-0002"


def test_list_tasks_rejects_bad_filters_and_get_task_404():
    with pytest.raises(gw.GatewayError) as e1:
        gw.list_tasks(_sample_cards(), state="done")
    assert e1.value.status == 400 and e1.value.error == "bad_state"
    with pytest.raises(gw.GatewayError) as e2:
        gw.list_tasks(_sample_cards(), limit=0)
    assert e2.value.status == 400
    with pytest.raises(gw.GatewayError) as e3:
        gw.list_tasks(_sample_cards(), offset=-1)
    assert e3.value.status == 400

    ok = gw.get_task(_sample_cards(), "T-0001")
    assert ok["task"]["id"] == "T-0001"
    with pytest.raises(gw.GatewayError) as e4:
        gw.get_task(_sample_cards(), "T-0002")  # 非 ready 不对外
    assert e4.value.status == 404
    with pytest.raises(gw.GatewayError) as e5:
        gw.get_task(_sample_cards(), "T-9999")
    assert e5.value.status == 404
