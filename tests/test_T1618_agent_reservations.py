# -*- coding: utf-8 -*-
"""T-1618 验收：外网任务预留 API（TTL 预约账本 / 冲突 / 过期 / 越权 / 取消 / 审计）。"""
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
def _env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv(gw.RUNTIME_DIR_ENV, str(tmp_path / "runtime"))
    yield
    gw.reset_rate_limits()


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    toks = {
        "a": "tok-t1618-agent-a-0001",
        "b": "tok-t1618-agent-b-0002",
        "limited": "tok-t1618-limited-0003",
    }
    p = tmp_path / "tokens.txt"
    p.write_text(
        f"agent-a:{_hash(toks['a'])}:agent:100\n"
        f"agent-b:{_hash(toks['b'])}:agent:100\n"
        f"limited-c:{_hash(toks['limited'])}:tasks:read:100\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    return toks


def _cards():
    return [
        {"id": "T-2001", "title": "可领任务1", "state": "ready", "series": "s1",
         "business_outcome": "交付1", "paths": ["a.py"], "verify": [], "needs": [],
         "complexity": "low", "owner": "secret", "updated_at": "2026-12-30T10:00:00+08:00"},
        {"id": "T-2002", "title": "已完成任务", "state": "done", "series": "s1",
         "business_outcome": "交付2", "paths": ["b.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T09:00:00+08:00",
         "finished_at": "2026-12-30T09:10:00+08:00"},
        {"id": "T-2003", "title": "可领任务3", "state": "ready", "series": "s2",
         "business_outcome": "交付3", "paths": ["c.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T08:00:00+08:00"},
    ]


@pytest.fixture()
def server(tmp_path):
    dashboard = api.Dashboard(api.StaticStatus(_cards()), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(
        dashboard, host="127.0.0.1", port=0,
        allowed_origins=api.DEFAULT_ORIGINS, first_wait=1.0,
        hive_dir=str(tmp_path / "fake_hive_should_not_be_written"),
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


def _req(srv, method, path, token=None, body=None, raw_body=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    payload = None
    if raw_body is not None:
        payload = raw_body
        headers["Content-Type"] = "application/json"
    elif body is not None:
        payload = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


def _json(raw):
    return json.loads(raw.decode("utf-8"))


def test_reserve_auth_and_card_checks(server, tokens):
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve", body={})
    assert st == 401 and _json(raw)["code"] == 401
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["limited"], body={})
    assert st == 403 and _json(raw)["error"] == "insufficient_scope"
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-9999/reserve",
                      token=tokens["a"], body={})
    assert st == 404 and _json(raw)["error"] == "not_found"
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2002/reserve",
                      token=tokens["a"], body={})
    assert st == 409 and _json(raw)["error"] == "card_not_available"


def test_reserve_conflict_list_isolation_and_no_hive_write(server, tokens, tmp_path):
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["a"], body={})
    assert st == 201
    body = _json(raw)
    assert body["ok"] is True and body["schema"] == gw.RESERVATION_SCHEMA
    rec = body["reservation"]
    for key in ("reservation_id", "card_id", "agent_id", "created_at", "expires_at"):
        assert rec.get(key)
    assert rec["schema"] == gw.RESERVATION_SCHEMA
    assert rec["card_id"] == "T-2001" and rec["agent_id"] == "agent-a"
    # 落盘位置与 schema
    ledger = tmp_path / "runtime" / "external_agent" / "reservations.json"
    assert ledger.is_file()
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert data["schema"] == gw.RESERVATIONS_SCHEMA and len(data["reservations"]) == 1
    # 同一卡冲突（别的 agent 也 409）
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["b"], body={"ttl_seconds": 60})
    assert st == 409 and _json(raw)["error"] == "already_reserved"
    # 另一个 agent 可预约别的卡；列表只看到自己的
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2003/reserve",
                      token=tokens["b"], body={"ttl_seconds": 60})
    assert st == 201
    st, _, raw = _req(server, "GET", "/api/agent/reservations", token=tokens["a"])
    assert st == 200
    rows_a = _json(raw)["reservations"]
    assert [r["card_id"] for r in rows_a] == ["T-2001"]
    st, _, raw = _req(server, "GET", "/api/agent/reservations", token=tokens["b"])
    assert [r["card_id"] for r in _json(raw)["reservations"]] == ["T-2003"]
    st, _, raw = _req(server, "GET", "/api/agent/reservations")
    assert st == 401
    # 不写 hive 目录
    assert not (tmp_path / "fake_hive_should_not_be_written").exists()


def test_reservation_expires_automatically(server, tokens, tmp_path):
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["a"], body={"ttl_seconds": 0})
    assert st == 201
    # 列表不展示已过期记录
    st, _, raw = _req(server, "GET", "/api/agent/reservations", token=tokens["a"])
    assert st == 200 and _json(raw)["count"] == 0
    # 过期后其他 agent 可重新预约
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["b"], body={"ttl_seconds": 60})
    assert st == 201
    data = json.loads((tmp_path / "runtime" / "external_agent" / "reservations.json")
                      .read_text(encoding="utf-8"))
    statuses = {r["reservation_id"]: r["status"] for r in data["reservations"]}
    assert sorted(statuses.values()) == ["active", "expired"]


def test_cancel_owner_only_and_state(server, tokens):
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2003/reserve",
                      token=tokens["a"], body={"ttl_seconds": 300})
    assert st == 201
    rid = _json(raw)["reservation"]["reservation_id"]
    # 跨 agent 取消 403
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2003/reserve/cancel",
                      token=tokens["b"], body={})
    assert st == 403 and _json(raw)["error"] == "forbidden"
    # 本人取消成功
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2003/reserve/cancel",
                      token=tokens["a"], body={"reservation_id": rid})
    assert st == 200
    rec = _json(raw)["reservation"]
    assert rec["status"] == "cancelled" and rec.get("cancelled_at")
    # 取消后列表为空，重复取消 404
    st, _, raw = _req(server, "GET", "/api/agent/reservations", token=tokens["a"])
    assert _json(raw)["count"] == 0
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2003/reserve/cancel",
                      token=tokens["a"], body={})
    assert st == 404


def test_bad_ttl_and_bad_json_400(server, tokens):
    for body in ({"ttl_seconds": -1}, {"ttl_seconds": 9999999}, {"ttl_seconds": "abc"}):
        st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                          token=tokens["a"], body=body)
        assert st == 400 and _json(raw)["error"] == "bad_ttl"
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["a"], raw_body=b"{not-json")
    assert st == 400 and _json(raw)["error"] == "bad_json"


def test_reservation_actions_audited(server, tokens, tmp_path):
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-2001/reserve",
                      token=tokens["a"], body={"ttl_seconds": 60})
    assert st == 201
    _req(server, "POST", "/api/agent/tasks/T-2001/reserve/cancel",
         token=tokens["a"], body={})
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert tokens["a"] not in text
    events = [json.loads(line)["event"] for line in text.splitlines() if line.strip()]
    assert "agent.reserve" in events and "agent.reserve.cancel" in events
