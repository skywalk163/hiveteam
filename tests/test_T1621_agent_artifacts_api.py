# -*- coding: utf-8 -*-
"""T-1621 验收：外网制品元数据登记/查询 API（只收元数据、白名单与脱敏校验）。"""
from __future__ import annotations

import hashlib
import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agent_gateway as gw  # noqa: E402
import dashboard_api as api  # noqa: E402

SHA = "a" * 64


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv(gw.RUNTIME_DIR_ENV, str(tmp_path / "runtime"))
    yield
    gw.reset_rate_limits()


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    toks = {"a": "tok-t1621-agent-a-0001", "b": "tok-t1621-agent-b-0002",
            "limited": "tok-t1621-limited-0003"}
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
        {"id": "T-5001", "title": "任务1", "state": "ready", "series": "s",
         "business_outcome": "交付1", "paths": ["a.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T10:00:00+08:00"},
        {"id": "T-5002", "title": "已完成任务", "state": "done", "series": "s",
         "business_outcome": "交付2", "paths": ["b.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T09:00:00+08:00",
         "finished_at": "2026-12-30T09:10:00+08:00"},
    ]


@pytest.fixture()
def server():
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


def _req(srv, method, path, token=None, body=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    payload = None
    if body is not None:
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


def _payload(**over):
    base = {
        "card_id": "T-5001", "kind": "dataset", "backend": "openi",
        "name": "ds-v1", "remote_ref": "openi://datasets/team/ds-v1",
        "sha256": SHA, "size": 2048, "note": "first cut",
    }
    base.update(over)
    return base


def test_create_artifact_metadata_and_ledger(server, tokens, tmp_path):
    st, _, raw = _req(server, "POST", "/api/agent/artifacts", token=tokens["a"],
                      body=_payload())
    assert st == 201, raw
    body = _json(raw)
    assert body["ok"] is True and body["schema"] == gw.ARTIFACT_SCHEMA
    rec = body["artifact"]
    assert rec["artifact_id"].startswith("art_")
    assert rec["card_id"] == "T-5001" and rec["agent_id"] == "agent-a"
    assert rec["kind"] == "dataset" and rec["backend"] == "openi"
    assert rec["sha256"] == SHA and rec["size"] == 2048
    # 非 ready 卡也可登记制品（卡存在即可）
    st, _, raw = _req(server, "POST", "/api/agent/artifacts", token=tokens["a"],
                      body=_payload(card_id="T-5002", kind="model", name="m-v1",
                                    remote_ref="https://openi.example/models/m-v1"))
    assert st == 201
    # 账本文件 schema
    ledger = tmp_path / "runtime" / "external_agent" / "artifacts.json"
    assert ledger.is_file()
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert data["schema"] == gw.ARTIFACTS_SCHEMA and len(data["artifacts"]) == 2
    # 列表只返回本 agent，支持 card 过滤
    st, _, raw = _req(server, "GET", "/api/agent/artifacts", token=tokens["a"])
    assert st == 200
    body = _json(raw)
    assert body["schema"] == gw.ARTIFACTS_SCHEMA and body["count"] == 2
    st, _, raw = _req(server, "GET", "/api/agent/artifacts?card=T-5002",
                      token=tokens["a"])
    assert st == 200 and [r["name"] for r in _json(raw)["artifacts"]] == ["m-v1"]
    st, _, raw = _req(server, "GET", "/api/agent/artifacts", token=tokens["b"])
    assert st == 200 and _json(raw)["count"] == 0


def test_artifact_validation_rejects_bad_metadata(server, tokens):
    cases = [
        ({"kind": "weights"}, "bad_kind"),
        ({"backend": "github"}, "bad_backend"),
        ({"sha256": "xyz"}, "bad_sha256"),
        ({"size": 0}, "bad_size"),
        ({"size": -5}, "bad_size"),
        ({"size": 50 * 1024 ** 3 + 1}, "size_too_large"),
        ({"remote_ref": "/Users/skywalk/secret/model.bin"}, "bad_remote_ref"),
        ({"remote_ref": "../outside/x"}, "bad_remote_ref"),
        ({"remote_ref": "file:///etc/passwd"}, "bad_remote_ref"),
        ({"note": "token=abcd1234"}, "sensitive_content"),
        ({"token": "secret"}, "forbidden_field"),
        ({"content_base64": "QUJD"}, "binary_not_allowed"),
        ({"data": "QUJD"}, "binary_not_allowed"),
        ({"unknown_field": "x"}, "unknown_field"),
        ({"card_id": "T-9999"}, "not_found"),
    ]
    for over, expected in cases:
        st, _, raw = _req(server, "POST", "/api/agent/artifacts", token=tokens["a"],
                          body=_payload(**over))
        err = _json(raw).get("error")
        if expected == "forbidden_field" and over == {"token": "secret"}:
            assert st == 400 and err in ("forbidden_field", "unknown_field")
        else:
            assert st == (404 if expected == "not_found" else 400), (over, raw)
            assert err == expected, (over, raw)


def test_artifact_auth_scope_and_audit(server, tokens, tmp_path):
    st, _, _ = _req(server, "POST", "/api/agent/artifacts", body=_payload())
    assert st == 401
    st, _, _ = _req(server, "GET", "/api/agent/artifacts")
    assert st == 401
    st, _, raw = _req(server, "POST", "/api/agent/artifacts", token=tokens["limited"],
                      body=_payload())
    assert st == 403 and _json(raw)["error"] == "insufficient_scope"
    st, _, raw = _req(server, "GET", "/api/agent/artifacts", token=tokens["limited"])
    assert st == 403
    st, _, raw = _req(server, "POST", "/api/agent/artifacts", token=tokens["a"],
                      body=_payload())
    assert st == 201
    st, _, _ = _req(server, "POST", "/api/agent/artifacts", token=tokens["a"],
                    body=_payload(kind="bad"))
    assert st == 400
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert tokens["a"] not in text
    events = [json.loads(l)["event"] for l in text.splitlines() if l.strip()]
    assert "agent.artifact.create" in events
    assert "agent.artifact.create.denied" in events
