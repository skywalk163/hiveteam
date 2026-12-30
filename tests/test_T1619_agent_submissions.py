# -*- coding: utf-8 -*-
"""T-1619 验收：外网提交包上传 POST /api/agent/submissions。"""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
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


def _zip_bytes(name="change.patch", content=b"diff --git a/a.py b/a.py\n") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, content)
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
    toks = {"a": "tok-t1619-agent-a-0001", "b": "tok-t1619-agent-b-0002",
            "limited": "tok-t1619-limited-0003"}
    p = tmp_path / "tokens.txt"
    p.write_text(
        f"agent-a:{_hash(toks['a'])}:agent:200\n"
        f"agent-b:{_hash(toks['b'])}:agent:200\n"
        f"limited-c:{_hash(toks['limited'])}:tasks:read:200\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    return toks


def _cards():
    return [
        {"id": "T-3001", "title": "任务1", "state": "ready", "series": "s",
         "business_outcome": "交付1", "paths": ["a.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T10:00:00+08:00"},
        {"id": "T-3002", "title": "任务2", "state": "ready", "series": "s",
         "business_outcome": "交付2", "paths": ["b.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T10:00:00+08:00"},
        {"id": "T-3003", "title": "任务3", "state": "ready", "series": "s",
         "business_outcome": "交付3", "paths": ["c.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T10:00:00+08:00"},
        {"id": "T-3004", "title": "已完成任务", "state": "done", "series": "s",
         "business_outcome": "交付4", "paths": ["d.py"], "verify": [], "needs": [],
         "complexity": "low", "updated_at": "2026-12-30T09:00:00+08:00",
         "finished_at": "2026-12-30T09:10:00+08:00"},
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


def _reserve(srv, token, card, ttl=120):
    st, _, raw = _req(srv, "POST", f"/api/agent/tasks/{card}/reserve", token=token,
                      body=json.dumps({"ttl_seconds": ttl}).encode("utf-8"),
                      headers={"Content-Type": "application/json"})
    assert st == 201, raw


def _submit_headers(card, agent, base="main", message="fix it", sha=None, data=b""):
    return {
        "Content-Type": "application/zip",
        "X-Hive-Card": card,
        "X-Hive-Agent": agent,
        "X-Hive-Base": base,
        "X-Hive-Sha256": sha if sha is not None else hashlib.sha256(data).hexdigest(),
        "X-Hive-Message": message,
    }


def test_submit_normal_raw_zip_and_store(server, tokens, tmp_path):
    _reserve(server, tokens["a"], "T-3001")
    data = _zip_bytes()
    hdrs = _submit_headers("T-3001", "agent-a", data=data)
    st, resp_hdrs, raw = _req(server, "POST", "/api/agent/submissions",
                              token=tokens["a"], body=data, headers=hdrs)
    assert st == 201, raw
    body = _json(raw)
    assert body["schema"] == gw.SUBMISSION_SCHEMA
    assert body["status"] == "pending_review"
    sid = body["submission_id"]
    assert sid.startswith("sub_")
    assert body["url"] == "/api/agent/submissions/" + sid
    assert resp_hdrs.get("Location") == body["url"]
    inbox = tmp_path / "runtime" / "external_inbox"
    assert (inbox / (sid + ".zip")).read_bytes() == data
    meta = json.loads((inbox / (sid + ".json")).read_text(encoding="utf-8"))
    assert meta["schema"] == gw.SUBMISSION_SCHEMA
    assert meta["card_id"] == "T-3001" and meta["agent_id"] == "agent-a"
    assert meta["base"] == "main" and meta["message"] == "fix it"
    assert meta["sha256"] == hashlib.sha256(data).hexdigest()
    assert meta["size"] == len(data) and meta["status"] == "pending_review"
    assert meta["bundle_type"] == "patch"
    assert meta["review_note"] == ""


def test_submit_base64_json_accepted(server, tokens, tmp_path):
    _reserve(server, tokens["a"], "T-3002")
    data = _zip_bytes("submission.bundle", b"# v2 git bundle\n")
    payload = json.dumps({"content_base64": base64.b64encode(data).decode("ascii")}).encode()
    hdrs = _submit_headers("T-3002", "agent-a", message="bundle submit", data=data)
    hdrs["Content-Type"] = "application/json"
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=payload, headers=hdrs)
    assert st == 201, raw
    sid = _json(raw)["submission_id"]
    meta = json.loads((tmp_path / "runtime" / "external_inbox" / (sid + ".json"))
                      .read_text(encoding="utf-8"))
    assert meta["bundle_type"] == "git_bundle"


def test_submit_bad_sha_and_missing_headers(server, tokens):
    _reserve(server, tokens["a"], "T-3001")
    data = _zip_bytes()
    # 非法 sha 格式（读 body 前就拒）
    hdrs = _submit_headers("T-3001", "agent-a", sha="xyz", data=data)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "bad_sha256"
    # 长度合法但与内容不符
    hdrs = _submit_headers("T-3001", "agent-a", sha="0" * 64, data=data)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "sha_mismatch"
    # 缺必填头
    hdrs = _submit_headers("T-3001", "agent-a", data=data)
    hdrs.pop("X-Hive-Message")
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "missing_header"
    # 身份头与 token 不一致
    hdrs = _submit_headers("T-3001", "agent-b", data=data)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 403 and _json(raw)["error"] == "agent_mismatch"
    # 缺 token / 错 scope
    st, _, raw = _req(server, "POST", "/api/agent/submissions", body=data,
                      headers=_submit_headers("T-3001", "agent-a", data=data))
    assert st == 401
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["limited"], body=data,
                      headers=_submit_headers("T-3001", "limited-c", data=data))
    assert st == 403


def test_submit_too_large_413(monkeypatch, tokens):
    monkeypatch.setenv(gw.MAX_SUBMIT_BYTES_ENV, "180")
    dashboard = api.Dashboard(api.StaticStatus(_cards()), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS, first_wait=1.0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        _reserve(srv, tokens["a"], "T-3001")
        big = _zip_bytes("change.patch", os.urandom(500))
        assert len(big) > 180
        hdrs = _submit_headers("T-3001", "agent-a", data=big)
        st, _, raw = _req(srv, "POST", "/api/agent/submissions",
                          token=tokens["a"], body=big, headers=hdrs)
        assert st == 413 and _json(raw)["error"] == "body_too_large"
        # 提前按 Content-Length 抛 413 也走同一错误 schema
        st, _, raw = _req(srv, "POST", "/api/agent/submissions",
                          token=tokens["a"], body=b"", headers={
                              **hdrs, "Content-Length": "999999",
                          })
        assert st == 413 and _json(raw)["code"] == 413
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_submit_requires_reservation_and_other_agent_conflict(server, tokens):
    data = _zip_bytes()
    # 未预约
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data,
                      headers=_submit_headers("T-3003", "agent-a", data=data))
    assert st == 409 and _json(raw)["error"] == "reservation_required"
    # 已被 b 预约，a 提交 → 409
    _reserve(server, tokens["b"], "T-3003")
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data,
                      headers=_submit_headers("T-3003", "agent-a", data=data))
    assert st == 409 and _json(raw)["error"] == "reserved_by_other"
    # 非 ready 卡
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data,
                      headers=_submit_headers("T-3004", "agent-a", data=data))
    assert st == 409 and _json(raw)["error"] == "card_not_available"
    # 不存在的卡
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data,
                      headers=_submit_headers("T-9999", "agent-a", data=data))
    assert st == 404


def test_submit_replay_is_idempotent(server, tokens, tmp_path):
    _reserve(server, tokens["a"], "T-3001")
    data = _zip_bytes()
    hdrs = _submit_headers("T-3001", "agent-a", data=data)
    st1, _, raw1 = _req(server, "POST", "/api/agent/submissions",
                        token=tokens["a"], body=data, headers=hdrs)
    st2, hdr2, raw2 = _req(server, "POST", "/api/agent/submissions",
                           token=tokens["a"], body=data, headers=hdrs)
    assert st1 == 201 and st2 == 200
    assert _json(raw1)["submission_id"] == _json(raw2)["submission_id"]
    assert _json(raw2)["replayed"] is True
    assert hdr2.get("Idempotent-Replayed") == "true"
    inbox = tmp_path / "runtime" / "external_inbox"
    assert len(list(inbox.glob("*.zip"))) == 1
    assert len(list(inbox.glob("*.json"))) == 1


def test_submit_bad_archive_and_denied_audited(server, tokens, tmp_path):
    _reserve(server, tokens["a"], "T-3001")
    rawdata = b"not a zip"
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=rawdata,
                      headers=_submit_headers("T-3001", "agent-a", data=rawdata))
    assert st == 400 and _json(raw)["error"] == "bad_archive"
    # 空 zip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w"):
        pass
    empty = buf.getvalue()
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=empty,
                      headers=_submit_headers("T-3001", "agent-a", data=empty))
    assert st == 400 and _json(raw)["error"] == "empty_archive"
    # 路径穿越 zip
    trav = _zip_bytes("../evil.py", b"x")
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=trav,
                      headers=_submit_headers("T-3001", "agent-a", data=trav))
    assert st == 400 and _json(raw)["error"] == "path_traversal"
    audit = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert tokens["a"] not in audit
    events = [json.loads(l)["event"] for l in audit.splitlines() if l.strip()]
    assert "agent.submission.create.denied" in events
