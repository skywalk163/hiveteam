# -*- coding: utf-8 -*-
"""T-1645 验收：GET /api/agent/status 与 admin status（配额/窗口/计数/隔离/审计）。"""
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


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("change.patch", b"diff --git a/a.py b/a.py\n")
    return buf.getvalue()


def _cards():
    return [
        {"id": "T-3001", "title": "任务1", "state": "ready", "series": "s",
         "business_outcome": "交付1", "paths": ["a.py"], "verify": [],
         "needs": [], "complexity": "low",
         "updated_at": "2026-12-30T10:00:00+08:00"},
        {"id": "T-3002", "title": "任务2", "state": "ready", "series": "s",
         "business_outcome": "交付2", "paths": ["b.py"], "verify": [],
         "needs": [], "complexity": "low",
         "updated_at": "2026-12-30T10:00:00+08:00"},
    ]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv(gw.RUNTIME_DIR_ENV, str(tmp_path / "runtime"))
    monkeypatch.delenv(gw.NOW_ENV, raising=False)
    yield
    gw.reset_rate_limits()


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    toks = {
        "a": "tok-t1645-agent-a-secret-0001",
        "b": "tok-t1645-agent-b-secret-0002",
        "tiny": "tok-t1645-tiny-secret-0003",
        "admin": "tok-t1645-admin-secret-0004",
    }
    p = tmp_path / "tokens.txt"
    p.write_text(
        f"agent-a:{_hash(toks['a'])}:agent:5\n"
        f"agent-b:{_hash(toks['b'])}:tasks:read:100\n"
        f"tiny-c:{_hash(toks['tiny'])}:agent:1\n"
        f"admin-1:{_hash(toks['admin'])}:admin:100\n",
        encoding="utf-8")
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    return toks


@pytest.fixture()
def server(tmp_path):
    dashboard = api.Dashboard(api.StaticStatus(_cards()), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS, first_wait=1.0)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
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


def _audit_entries(tmp_path):
    p = tmp_path / "audit.jsonl"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_agent_status_fields_isolation_and_no_token_hash(server, tokens):
    st, hdrs, raw = _req(server, "GET", "/api/agent/status", token=tokens["a"])
    assert st == 200, raw
    body = _json(raw)
    assert body["schema"] == "hiveteam.agent.status/v1"
    assert body["agent_id"] == "agent-a"
    assert set(body["scopes"]) == set(gw.AGENT_SCOPES)
    assert body["quota_per_min"] == 5
    win = body["window"]
    assert win["window_seconds"] == 60
    assert win["limit"] == 5
    # 本次 status 请求本身消耗 1 次额度
    assert win["used"] == 1 and win["remaining"] == 4
    assert win["rate_limited_count"] == 0
    assert body["rate_limited_count"] == 0
    assert body["submissions"]["total"] == 0
    assert body["reservations"]["active"] == 0
    assert isinstance(body["generated_at"], str) and body["generated_at"]
    # 不泄露 token 明文/哈希
    text = raw.decode("utf-8")
    assert tokens["a"] not in text
    assert _hash(tokens["a"]) not in text
    assert "digest" not in text

    # 隔离：agent-b 只看到自己的 scope/quota，看不到 agent-a
    st2, _, raw2 = _req(server, "GET", "/api/agent/status", token=tokens["b"])
    assert st2 == 200
    body2 = _json(raw2)
    assert body2["agent_id"] == "agent-b"
    assert body2["scopes"] == ["tasks:read"]
    assert body2["quota_per_min"] == 100
    assert "agent-a" not in raw2.decode("utf-8")


def test_agent_status_counts_own_submissions_and_reservations(server, tokens):
    cards = {c["id"]: c for c in _cards()}
    # agent-a：预约 T-3001 并提交一次
    gw.reserve_task("T-3001", "agent-a")
    data = _zip_bytes()
    meta, _ = gw.create_submission(cards, "T-3001", "agent-a", "main",
                                   hashlib.sha256(data).hexdigest(), "fix", data)
    assert meta["status"] == "pending_review"
    # agent-b：预约 T-3002 并提交一次
    gw.reserve_task("T-3002", "agent-b")
    data_b = _zip_bytes() + b" "  # 不同 sha 避免幂等
    meta_b, _ = gw.create_submission(cards, "T-3002", "agent-b", "main",
                                     hashlib.sha256(data_b).hexdigest(), "fix b", data_b)

    st, _, raw = _req(server, "GET", "/api/agent/status", token=tokens["a"])
    assert st == 200
    body = _json(raw)
    assert body["submissions"]["total"] == 1
    assert body["submissions"]["by_status"]["pending_review"] == 1
    assert body["reservations"]["active"] == 1
    assert body["reservations"]["total"] == 1

    st2, _, raw2 = _req(server, "GET", "/api/agent/status", token=tokens["b"])
    assert st2 == 200
    b = _json(raw2)
    assert b["submissions"]["total"] == 1
    assert b["reservations"]["active"] == 1
    # 隔离：各自只统计自己的提交，不出现对方 submission_id
    assert meta_b["submission_id"] not in raw.decode("utf-8")
    assert meta["submission_id"] not in raw2.decode("utf-8")


def test_admin_status_requires_admin_and_aggregates_usage(server, tokens, tmp_path):
    # 未带令牌 → 401；普通 agent → 403
    st0, _, raw0 = _req(server, "GET", "/api/agent/admin/status")
    assert st0 == 401
    b0 = _json(raw0)
    assert b0["schema"] == gw.ERROR_SCHEMA and b0["error"] == "missing_token"
    st1, _, raw1 = _req(server, "GET", "/api/agent/admin/status", token=tokens["a"])
    assert st1 == 403
    assert _json(raw1)["error"] == "insufficient_scope"
    assert _hash(tokens["a"]) not in raw1.decode("utf-8")

    # tiny-c 配额 1：第一次 status 成功，第二次触发 429 限流
    st_a, _, _ = _req(server, "GET", "/api/agent/status", token=tokens["tiny"])
    assert st_a == 200
    st_b, hdrs_b, raw_b = _req(server, "GET", "/api/agent/status", token=tokens["tiny"])
    assert st_b == 429
    assert _json(raw_b)["error"] == "rate_limited"
    assert int(hdrs_b.get("Retry-After", "0")) >= 1

    # 准备一些用量数据
    cards = {c["id"]: c for c in _cards()}
    gw.reserve_task("T-3001", "agent-a")
    data = _zip_bytes()
    gw.create_submission(cards, "T-3001", "agent-a", "main",
                         hashlib.sha256(data).hexdigest(), "fix", data)

    st2, _, raw2 = _req(server, "GET", "/api/agent/admin/status", token=tokens["admin"])
    assert st2 == 200, raw2
    body = _json(raw2)
    assert body["schema"] == "hiveteam.agent.admin.status/v1"
    assert body["count"] == 4 and len(body["agents"]) == 4
    by_id = {r["agent_id"]: r for r in body["agents"]}
    assert set(by_id) == {"agent-a", "agent-b", "tiny-c", "admin-1"}
    tiny = by_id["tiny-c"]
    assert tiny["quota_per_min"] == 1
    assert tiny["window"]["limit"] == 1 and tiny["window"]["used"] == 1
    assert tiny["window"]["remaining"] == 0
    assert tiny["rate_limited_count"] == 1
    assert tiny["submissions"]["total"] == 0
    a = by_id["agent-a"]
    assert a["submissions"]["total"] == 1
    assert a["reservations"]["active"] == 1
    assert body["totals"]["agents"] == 4
    assert body["totals"]["submissions"] >= 1
    assert body["totals"]["active_reservations"] >= 1
    assert body["totals"]["rate_limited"] >= 1
    for field in ("agent_id", "scopes", "quota_per_min", "expired", "window",
                  "rate_limited_count", "submissions", "reservations"):
        for row in body["agents"]:
            assert field in row
    # 不泄露 token 哈希/明文
    text = raw2.decode("utf-8")
    for tok in tokens.values():
        assert tok not in text
        assert _hash(tok) not in text
    assert "digest" not in text

    # 审计：成功/拒绝/限流/管理员查询均有记录，且不含 token 哈希
    entries = _audit_entries(tmp_path)
    events = [e.get("event") for e in entries]
    assert "agent.access.denied" in events
    assert "agent.rate_limited" in events
    assert "agent.status.get" in events
    assert "agent.admin.status" in events
    audit_text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    for tok in tokens.values():
        assert tok not in audit_text
        assert _hash(tok) not in audit_text


def test_status_window_resets_after_60s(server, tokens, monkeypatch):
    monkeypatch.setenv(gw.NOW_ENV, "1000000")
    st, _, raw = _req(server, "GET", "/api/agent/status", token=tokens["a"])
    assert st == 200
    body = _json(raw)
    assert body["window"]["used"] == 1 and body["window"]["remaining"] == 4
    # 同一窗口第二次：已用 2、剩余 3
    st2, _, raw2 = _req(server, "GET", "/api/agent/status", token=tokens["a"])
    assert st2 == 200
    assert _json(raw2)["window"]["used"] == 2
    # 窗口滑过 60 秒后重新计数
    monkeypatch.setenv(gw.NOW_ENV, "1000061")
    st3, _, raw3 = _req(server, "GET", "/api/agent/status", token=tokens["a"])
    assert st3 == 200
    body3 = _json(raw3)
    assert body3["window"]["used"] == 1 and body3["window"]["remaining"] == 4
