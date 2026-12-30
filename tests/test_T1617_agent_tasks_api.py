# -*- coding: utf-8 -*-
"""T-1617 验收：外网任务发现 GET /api/agent/tasks 与 /api/agent/tasks/<id>。"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agent_gateway as gw  # noqa: E402
import dashboard_api as api  # noqa: E402


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    yield
    gw.reset_rate_limits()


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    token = "tok-t1617-agent-0001"
    adminish = "tok-t1617-limited-0002"
    p = tmp_path / "tokens.txt"
    p.write_text(
        f"agent-a:{_hash(token)}:agent:100\n"
        f"limited-b:{_hash(adminish)}:submissions:read:100\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    return {"agent": token, "limited": adminish}


def _cards():
    return [
        {
            "id": "T-1001", "title": "外网可领任务", "state": "ready",
            "series": "fde-v07", "business_outcome": "交付外网网关",
            "paths": ["scripts/a.py"], "verify": ["pytest -q tests/test_a.py"],
            "needs": ["python"], "complexity": "medium",
            "owner": "secret-owner", "agent": "secret-agent",
            "lease": {"lease_id": "lease-secret", "lease_until": "2099-01-01"},
            "internal_path": "/Users/skywalk/private/repo",
            "updated_at": "2026-12-30T10:00:00+08:00",
        },
        {
            "id": "T-1002", "title": "已完成任务", "state": "done",
            "series": "fde-v07", "business_outcome": "历史交付",
            "paths": ["scripts/b.py"], "verify": [], "needs": [],
            "complexity": "low", "owner": "secret-owner2",
            "updated_at": "2026-12-30T09:00:00+08:00",
            "finished_at": "2026-12-30T09:30:00+08:00",
        },
        {
            "id": "T-1003", "title": "另一组任务", "state": "ready",
            "series": "other-group", "business_outcome": "其他交付",
            "paths": ["scripts/c.py"], "verify": [], "needs": ["docs"],
            "complexity": "small", "owner": "secret-owner3",
            "updated_at": "2026-12-30T08:00:00+08:00",
        },
    ]


@pytest.fixture()
def server(tmp_path):
    cards = _cards()
    dashboard = api.Dashboard(
        api.StaticStatus(cards), ttl=60.0, cache_file=None, source_label="test",
    )
    dashboard.refresh(force=True)
    srv = api.make_server(
        dashboard, host="127.0.0.1", port=0,
        allowed_origins=api.DEFAULT_ORIGINS, stream_interval=0.1, first_wait=1.0,
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _req(srv, method, path, token=None, body=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


def _json(raw):
    return json.loads(raw.decode("utf-8"))


def test_tasks_requires_token_and_scope(server, tokens):
    st, hdr, raw = _req(server, "GET", "/api/agent/tasks")
    assert st == 401
    body = _json(raw)
    assert body["error"] == "missing_token" and body["code"] == 401
    assert body.get("schema") == gw.ERROR_SCHEMA
    st, _, raw = _req(server, "GET", "/api/agent/tasks", token="wrong-token")
    assert st == 401 and _json(raw)["error"] in ("invalid_token", "missing_token")
    st, _, raw = _req(server, "GET", "/api/agent/tasks", token=tokens["limited"])
    assert st == 403 and _json(raw)["error"] == "insufficient_scope"
    st, _, raw = _req(server, "GET", "/api/agent/tasks/T-1001")
    assert st == 401


def test_tasks_list_only_external_safe_fields(server, tokens):
    st, _, raw = _req(server, "GET", "/api/agent/tasks", token=tokens["agent"])
    assert st == 200
    body = _json(raw)
    assert body["schema"] == gw.TASKS_SCHEMA
    assert body["state"] == "ready" and body["total"] == 2
    assert [t["id"] for t in body["tasks"]] == ["T-1001", "T-1003"]
    for task in body["tasks"]:
        assert set(task) == {
            "id", "title", "series", "business_outcome", "paths", "verify",
            "needs", "complexity", "state_label", "allowed_to_submit",
        }
        for forbidden in ("owner", "agent", "lease", "internal_path", "repo"):
            assert forbidden not in task
    text = raw.decode("utf-8")
    for secret in ("secret-owner", "secret-agent", "lease-secret", "/Users/skywalk/private"):
        assert secret not in text
    first = body["tasks"][0]
    assert first["allowed_to_submit"] is True and first["state_label"] == "ready"
    assert first["verify"] == ["pytest -q tests/test_a.py"]


def test_tasks_filters_pagination_and_bad_params(server, tokens):
    st, _, raw = _req(server, "GET", "/api/agent/tasks?state=all&limit=10&offset=0",
                      token=tokens["agent"])
    assert st == 200 and _json(raw)["total"] == 3
    assert all("owner" not in t for t in _json(raw)["tasks"])
    st, _, raw = _req(server, "GET", "/api/agent/tasks?series=other-group",
                      token=tokens["agent"])
    assert st == 200 and [t["id"] for t in _json(raw)["tasks"]] == ["T-1003"]
    st, _, raw = _req(server, "GET", "/api/agent/tasks?limit=1&offset=1",
                      token=tokens["agent"])
    assert st == 200 and _json(raw)["count"] == 1 and _json(raw)["total"] == 2
    for q in ("state=done", "limit=0", "limit=abc", "offset=-1", "limit=1000"):
        st, _, raw = _req(server, "GET", "/api/agent/tasks?" + q, token=tokens["agent"])
        assert st == 400, q
        assert _json(raw)["error"] in ("bad_state", "bad_pagination")


def test_task_detail_ready_only_and_safe(server, tokens):
    st, _, raw = _req(server, "GET", "/api/agent/tasks/T-1001", token=tokens["agent"])
    assert st == 200
    body = _json(raw)
    assert body["schema"] == gw.TASK_SCHEMA
    assert body["task"]["id"] == "T-1001"
    assert "owner" not in body["task"] and "lease" not in body["task"]
    # 已完成卡不对外暴露
    st, _, raw = _req(server, "GET", "/api/agent/tasks/T-1002", token=tokens["agent"])
    assert st == 404 and _json(raw)["error"] == "not_found"
    st, _, raw = _req(server, "GET", "/api/agent/tasks/T-9999", token=tokens["agent"])
    assert st == 404


def test_tasks_rate_limit_429_retry_after(tokens):
    # 把 agent-a 配额降为 1，验证 429 + Retry-After
    tokens_file = Path(os.environ[gw.TOKENS_FILE_ENV])
    tokens_file.write_text(
        f"agent-a:{_hash(tokens['agent'])}:agent:1\n", encoding="utf-8")
    cards = _cards()
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS, first_wait=1.0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        gw.reset_rate_limits("agent-a")
        st1, _, _ = _req(srv, "GET", "/api/agent/tasks", token=tokens["agent"])
        st2, hdr2, raw2 = _req(srv, "GET", "/api/agent/tasks", token=tokens["agent"])
        assert st1 == 200
        assert st2 == 429
        assert int(hdr2.get("Retry-After") or 0) >= 1
        assert _json(raw2)["error"] == "rate_limited"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_tasks_audit_written_without_token(server, tokens, tmp_path):
    _req(server, "GET", "/api/agent/tasks", token=tokens["agent"])
    _req(server, "GET", "/api/agent/tasks/T-1001", token=tokens["agent"])
    audit = Path(os.environ[gw.AUDIT_ENV])
    text = audit.read_text(encoding="utf-8")
    assert tokens["agent"] not in text
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    events = [r["event"] for r in rows]
    assert "agent.tasks.list" in events and "agent.tasks.get" in events
    assert rows[-1]["agent_id"] == "agent-a"
