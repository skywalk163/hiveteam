# -*- coding: utf-8 -*-
"""T-1620 验收：外网提交查询/详情/取消（本 agent 隔离 + 状态机 + 审计）。"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import sys
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agent_gateway as gw  # noqa: E402
import dashboard_api as api  # noqa: E402


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _zip_bytes(content: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("change.patch", content)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv(gw.RUNTIME_DIR_ENV, str(tmp_path / "runtime"))
    yield
    gw.reset_rate_limits()


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    toks = {"a": "tok-t1620-agent-a-0001", "b": "tok-t1620-agent-b-0002",
            "limited": "tok-t1620-limited-0003"}
    p = tmp_path / "tokens.txt"
    p.write_text(
        f"agent-a:{_hash(toks['a'])}:agent:500\n"
        f"agent-b:{_hash(toks['b'])}:agent:500\n"
        f"limited-c:{_hash(toks['limited'])}:tasks:read:500\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    return toks


def _cards():
    return [
        {"id": f"T-400{i}", "title": f"任务{i}", "state": "ready", "series": "s",
         "business_outcome": f"交付{i}", "paths": [f"{i}.py"], "verify": [],
         "needs": [], "complexity": "low",
         "updated_at": "2026-12-30T10:00:00+08:00"}
        for i in (1, 2, 3)
    ]


@pytest.fixture()
def server(tmp_path):
    dashboard = api.Dashboard(api.StaticStatus(_cards()), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS, first_wait=1.0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _req(srv, method, path, token=None, body=None, headers=None):
    hdrs = dict(headers or {})
    if token is not None:
        hdrs["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


def _json(raw):
    return json.loads(raw.decode("utf-8"))


def _reserve(srv, token, card):
    st, _, raw = _req(srv, "POST", f"/api/agent/tasks/{card}/reserve", token=token,
                      body=b'{"ttl_seconds":300}',
                      headers={"Content-Type": "application/json"})
    assert st == 201, raw


def _submit(srv, token, agent, card, message="m", payload=b"diff --git a/x b/x\n"):
    _reserve(srv, token, card)
    data = _zip_bytes(payload + message.encode())
    hdrs = {
        "Content-Type": "application/zip",
        "X-Hive-Card": card, "X-Hive-Agent": agent, "X-Hive-Base": "main",
        "X-Hive-Sha256": hashlib.sha256(data).hexdigest(),
        "X-Hive-Message": message,
    }
    st, _, raw = _req(srv, "POST", "/api/agent/submissions", token=token,
                      body=data, headers=hdrs)
    assert st == 201, raw
    return _json(raw)["submission_id"]


def test_list_isolation_filters_and_schema(server, tokens):
    s1 = _submit(server, tokens["a"], "agent-a", "T-4001", "m1")
    s2 = _submit(server, tokens["a"], "agent-a", "T-4002", "m2")
    _submit(server, tokens["b"], "agent-b", "T-4003", "m3")
    st, _, raw = _req(server, "GET", "/api/agent/submissions", token=tokens["a"])
    assert st == 200
    body = _json(raw)
    assert body["schema"] == gw.SUBMISSIONS_SCHEMA and body["count"] == 2
    ids = {x["submission_id"] for x in body["submissions"]}
    assert ids == {s1, s2}
    row = body["submissions"][0]
    assert set(row) == {
        "submission_id", "card_id", "status", "created_at", "sha256", "size",
        "message", "review_note", "base", "bundle_type",
    }
    # card/status/limit 过滤
    st, _, raw = _req(server, "GET", "/api/agent/submissions?card=T-4001",
                      token=tokens["a"])
    assert st == 200 and [r["submission_id"] for r in _json(raw)["submissions"]] == [s1]
    st, _, raw = _req(server, "GET", "/api/agent/submissions?status=pending_review",
                      token=tokens["a"])
    assert st == 200 and _json(raw)["count"] == 2
    st, _, raw = _req(server, "GET", "/api/agent/submissions?status=accepted",
                      token=tokens["a"])
    assert st == 200 and _json(raw)["count"] == 0
    st, _, raw = _req(server, "GET", "/api/agent/submissions?limit=1", token=tokens["a"])
    assert st == 200 and _json(raw)["count"] == 1
    for q in ("limit=0", "limit=201", "limit=abc", "status=bogus"):
        st, _, raw = _req(server, "GET", "/api/agent/submissions?" + q,
                          token=tokens["a"])
        assert st == 400, q
    # 鉴权
    st, _, _ = _req(server, "GET", "/api/agent/submissions")
    assert st == 401
    st, _, raw = _req(server, "GET", "/api/agent/submissions", token=tokens["limited"])
    assert st == 403


def test_single_get_and_cross_agent_404(server, tokens):
    sid = _submit(server, tokens["a"], "agent-a", "T-4001", "mine")
    st, _, raw = _req(server, "GET", f"/api/agent/submissions/{sid}", token=tokens["a"])
    assert st == 200
    sub = _json(raw)["submission"]
    assert sub["submission_id"] == sid and sub["status"] == "pending_review"
    # 跨 agent 统一 404，不泄漏存在性
    st, _, raw = _req(server, "GET", f"/api/agent/submissions/{sid}", token=tokens["b"])
    assert st == 404 and _json(raw)["error"] == "not_found"
    st, _, raw = _req(server, "GET", "/api/agent/submissions/sub_doesnotexist0000",
                      token=tokens["a"])
    assert st == 404
    st, _, raw = _req(server, "GET", "/api/agent/submissions/not-a-valid-id",
                      token=tokens["a"])
    assert st == 404


def test_cancel_lifecycle_and_terminal_states(server, tokens, tmp_path):
    s1 = _submit(server, tokens["a"], "agent-a", "T-4001", "cancel me")
    s2 = _submit(server, tokens["a"], "agent-a", "T-4002", "accepted one")
    # 跨 agent 取消 → 404
    st, _, raw = _req(server, "POST", f"/api/agent/submissions/{s1}/cancel",
                      token=tokens["b"])
    assert st == 404
    # 本人取消 pending_review
    st, _, raw = _req(server, "POST", f"/api/agent/submissions/{s1}/cancel",
                      token=tokens["a"])
    assert st == 200
    sub = _json(raw)["submission"]
    assert sub["status"] == "cancelled" and _json(raw)["ok"] is True
    meta = json.loads((tmp_path / "runtime" / "external_inbox" / (s1 + ".json"))
                      .read_text(encoding="utf-8"))
    assert meta["status"] == "cancelled" and meta.get("cancelled_at")
    # 重复取消 → 409
    st, _, raw = _req(server, "POST", f"/api/agent/submissions/{s1}/cancel",
                      token=tokens["a"])
    assert st == 409 and _json(raw)["error"] == "not_cancellable"
    # 列表 status 过滤可见 cancelled
    st, _, raw = _req(server, "GET", "/api/agent/submissions?status=cancelled",
                      token=tokens["a"])
    assert [r["submission_id"] for r in _json(raw)["submissions"]] == [s1]
    # 终态 accepted 不可取消
    mp = tmp_path / "runtime" / "external_inbox" / (s2 + ".json")
    m2 = json.loads(mp.read_text(encoding="utf-8"))
    m2["status"] = "accepted"
    mp.write_text(json.dumps(m2), encoding="utf-8")
    st, _, raw = _req(server, "POST", f"/api/agent/submissions/{s2}/cancel",
                      token=tokens["a"])
    assert st == 409 and _json(raw)["error"] == "not_cancellable"
    # 鉴权与审计
    st, _, _ = _req(server, "POST", f"/api/agent/submissions/{s2}/cancel")
    assert st == 401
    st, _, _ = _req(server, "POST", f"/api/agent/submissions/{s2}/cancel",
                    token=tokens["limited"])
    assert st == 403
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert tokens["a"] not in audit
    events = [json.loads(l)["event"] for l in audit.splitlines() if l.strip()]
    assert "agent.submission.cancel" in events
    assert "agent.submission.cancel.denied" in events
