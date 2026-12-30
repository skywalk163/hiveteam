# -*- coding: utf-8 -*-
"""T-1622 验收：admin 审核外网提交（列表 / accept / reject / 下载）。"""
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


def _zip_bytes(tag: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("change.patch", b"diff --git a/x b/x\n" + tag)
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
    toks = {"admin": "tok-t1622-admin-0001", "a": "tok-t1622-agent-a-0002",
            "limited": "tok-t1622-limited-0003"}
    p = tmp_path / "tokens.txt"
    p.write_text(
        f"admin-1:{_hash(toks['admin'])}:admin:1000\n"
        f"agent-a:{_hash(toks['a'])}:agent:1000\n"
        f"limited-c:{_hash(toks['limited'])}:tasks:read:1000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    return toks


def _cards():
    return [
        {"id": f"T-600{i}", "title": f"任务{i}", "state": "ready", "series": "s",
         "business_outcome": f"交付{i}", "paths": [f"{i}.py"], "verify": [],
         "needs": [], "complexity": "low",
         "updated_at": "2026-12-30T10:00:00+08:00"}
        for i in (1, 2)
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


def _submit(srv, token, agent, card, tag):
    st, _, raw = _req(srv, "POST", f"/api/agent/tasks/{card}/reserve", token=token,
                      body=b'{"ttl_seconds":300}',
                      headers={"Content-Type": "application/json"})
    assert st == 201, raw
    data = _zip_bytes(tag)
    hdrs = {
        "Content-Type": "application/zip",
        "X-Hive-Card": card, "X-Hive-Agent": agent, "X-Hive-Base": "main",
        "X-Hive-Sha256": hashlib.sha256(data).hexdigest(),
        "X-Hive-Message": "submit " + tag.decode(),
    }
    st, _, raw = _req(srv, "POST", "/api/agent/submissions", token=token,
                      body=data, headers=hdrs)
    assert st == 201, raw
    return _json(raw)["submission_id"], data


def test_admin_list_auth_and_filters(server, tokens):
    s1, _ = _submit(server, tokens["a"], "agent-a", "T-6001", b"one")
    s2, _ = _submit(server, tokens["a"], "agent-a", "T-6002", b"two")
    st, _, raw = _req(server, "GET", "/api/agent/admin/submissions",
                      token=tokens["admin"])
    assert st == 200
    body = _json(raw)
    assert body["schema"] == gw.SUBMISSIONS_SCHEMA and body["count"] == 2
    assert {r["submission_id"] for r in body["submissions"]} == {s1, s2}
    st, _, raw = _req(server, "GET", "/api/agent/admin/submissions?status=pending_review",
                      token=tokens["admin"])
    assert st == 200 and _json(raw)["count"] == 2
    st, _, raw = _req(server, "GET", "/api/agent/admin/submissions?status=accepted",
                      token=tokens["admin"])
    assert st == 200 and _json(raw)["count"] == 0
    st, _, raw = _req(server, "GET", "/api/agent/admin/submissions?status=bogus",
                      token=tokens["admin"])
    assert st == 400 and _json(raw)["error"] == "bad_status"
    # 普通 agent 令牌 / 无令牌 / 错 scope → 403/401
    st, _, raw = _req(server, "GET", "/api/agent/admin/submissions", token=tokens["a"])
    assert st == 403 and _json(raw)["error"] == "insufficient_scope"
    st, _, _ = _req(server, "GET", "/api/agent/admin/submissions")
    assert st == 401
    st, _, _ = _req(server, "GET", "/api/agent/admin/submissions", token=tokens["limited"])
    assert st == 403


def test_accept_and_reject_state_machine(server, tokens, tmp_path):
    s1, _ = _submit(server, tokens["a"], "agent-a", "T-6001", b"one")
    s2, _ = _submit(server, tokens["a"], "agent-a", "T-6002", b"two")
    # 普通 agent 不能审核
    st, _, _ = _req(server, "POST", f"/api/agent/admin/submissions/{s1}/accept",
                    token=tokens["a"], body=b"{}",
                    headers={"Content-Type": "application/json"})
    assert st == 403
    st, _, _ = _req(server, "POST", f"/api/agent/admin/submissions/{s1}/accept",
                    body=b"{}", headers={"Content-Type": "application/json"})
    assert st == 401
    # accept
    st, _, raw = _req(server, "POST", f"/api/agent/admin/submissions/{s1}/accept",
                      token=tokens["admin"],
                      body=json.dumps({"note": "looks good"}).encode(),
                      headers={"Content-Type": "application/json"})
    assert st == 200, raw
    sub = _json(raw)["submission"]
    assert sub["status"] == "accepted" and sub["review_note"] == "looks good"
    assert sub["review_by"] == "admin-1" and sub["review_at"]
    meta = json.loads((tmp_path / "runtime" / "external_inbox" / (s1 + ".json"))
                      .read_text(encoding="utf-8"))
    assert meta["status"] == "accepted" and meta["review_by"] == "admin-1"
    # 终态不可再审核
    for act in ("accept", "reject"):
        st, _, raw = _req(server, "POST", f"/api/agent/admin/submissions/{s1}/{act}",
                          token=tokens["admin"], body=b"{}",
                          headers={"Content-Type": "application/json"})
        assert st == 409 and _json(raw)["error"] == "not_pending"
    # reject 另一个
    st, _, raw = _req(server, "POST", f"/api/agent/admin/submissions/{s2}/reject",
                      token=tokens["admin"],
                      body=json.dumps({"note": "missing tests"}).encode(),
                      headers={"Content-Type": "application/json"})
    assert st == 200
    sub2 = _json(raw)["submission"]
    assert sub2["status"] == "rejected" and sub2["review_note"] == "missing tests"
    # 未知 id 404
    st, _, raw = _req(server, "POST", "/api/agent/admin/submissions/sub_doesnotexist00/accept",
                      token=tokens["admin"], body=b"{}",
                      headers={"Content-Type": "application/json"})
    assert st == 404


def test_admin_download_and_integrity(server, tokens, tmp_path):
    s1, data1 = _submit(server, tokens["a"], "agent-a", "T-6001", b"dl")
    # 权限
    st, _, raw = _req(server, "GET", f"/api/agent/admin/submissions/{s1}/download",
                      token=tokens["a"])
    assert st == 403
    st, _, _ = _req(server, "GET", f"/api/agent/admin/submissions/{s1}/download")
    assert st == 401
    # 管理员下载，字节与上传一致
    st, hdrs, raw = _req(server, "GET", f"/api/agent/admin/submissions/{s1}/download",
                         token=tokens["admin"])
    assert st == 200 and raw == data1
    assert hdrs.get("Content-Type") == "application/zip"
    assert s1 in (hdrs.get("Content-Disposition") or "")
    assert hdrs.get("X-Content-Type-Options") == "nosniff"
    # 未知 404
    st, _, raw = _req(server, "GET",
                      "/api/agent/admin/submissions/sub_doesnotexist00/download",
                      token=tokens["admin"])
    assert st == 404
    # 文件被篡改 → 500 integrity_error
    zp = tmp_path / "runtime" / "external_inbox" / (s1 + ".zip")
    orig = zp.read_bytes()
    zp.write_bytes(orig + b"tamper")
    st, _, raw = _req(server, "GET", f"/api/agent/admin/submissions/{s1}/download",
                      token=tokens["admin"])
    assert st == 500 and _json(raw)["error"] == "integrity_error"
    # 文件缺失 → 404
    zp.unlink()
    st, _, raw = _req(server, "GET", f"/api/agent/admin/submissions/{s1}/download",
                      token=tokens["admin"])
    assert st == 404


def test_admin_actions_audited_without_token(server, tokens, tmp_path):
    s1, _ = _submit(server, tokens["a"], "agent-a", "T-6001", b"audit")
    _req(server, "GET", "/api/agent/admin/submissions", token=tokens["admin"])
    _req(server, "POST", f"/api/agent/admin/submissions/{s1}/accept",
         token=tokens["admin"], body=b'{"note":"ok"}',
         headers={"Content-Type": "application/json"})
    _req(server, "GET", f"/api/agent/admin/submissions/{s1}/download",
         token=tokens["admin"])
    text = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    for tok in (tokens["admin"], tokens["a"]):
        assert tok not in text
    events = [json.loads(l)["event"] for l in text.splitlines() if l.strip()]
    for expected in ("agent.admin.submissions.list", "agent.submission.accept",
                     "agent.admin.submission.download"):
        assert expected in events
