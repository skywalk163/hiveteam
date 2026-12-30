# -*- coding: utf-8 -*-
"""T-1630 验收：外网 Agent 网关安全加固（路径穿越/zip bomb/sha/body/重放/恒定时间/脱敏）。"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import stat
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


def _zip_with_entries(entries) -> bytes:
    """entries: list of (name, content) 或 (name, content, external_attr_mode)。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in entries:
            name, content = item[0], item[1]
            if len(item) >= 3:
                zi = zipfile.ZipInfo(name)
                zi.external_attr = (int(item[2]) & 0xFFFF) << 16
                zf.writestr(zi, content)
            else:
                zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv(gw.RUNTIME_DIR_ENV, str(tmp_path / "runtime"))
    monkeypatch.setenv(gw.MAX_SUBMIT_BYTES_ENV, str(gw.DEFAULT_MAX_SUBMIT_BYTES))
    monkeypatch.setenv(gw.MAX_ZIP_ENTRIES_ENV, str(gw.DEFAULT_MAX_ZIP_ENTRIES))
    monkeypatch.setenv(gw.MAX_ZIP_UNCOMPRESSED_ENV, str(gw.DEFAULT_MAX_ZIP_UNCOMPRESSED))
    yield
    gw.reset_rate_limits()


@pytest.fixture()
def tokens(tmp_path, monkeypatch):
    toks = {"a": "tok-t1630-agent-a-secret-0001", "b": "tok-t1630-agent-b-secret-0002",
            "limited": "tok-t1630-limited-secret-0003"}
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


def _audit_text(tmp_path):
    return (tmp_path / "audit.jsonl").read_text(encoding="utf-8")


def test_auth_401_403_and_errors_do_not_echo_token(server, tokens, tmp_path):
    # 401 缺令牌
    st, _, raw = _req(server, "GET", "/api/agent/tasks")
    assert st == 401
    body = _json(raw)
    assert body["schema"] == gw.ERROR_SCHEMA and body["error"] == "missing_token"
    # 401 非法令牌（响应不得回显令牌）
    bad_token = "tok-t1630-should-not-echo-9999"
    st, _, raw = _req(server, "GET", "/api/agent/tasks", token=bad_token)
    assert st == 401
    body = _json(raw)
    assert body["schema"] == gw.ERROR_SCHEMA and body["error"] == "invalid_token"
    assert bad_token not in raw.decode("utf-8")
    # 403 scope 不足
    st, _, raw = _req(server, "POST", "/api/agent/tasks/T-3001/reserve",
                      token=tokens["limited"], body=b"{}",
                      headers={"Content-Type": "application/json"})
    assert st == 403 and _json(raw)["error"] == "insufficient_scope"
    assert tokens["limited"] not in raw.decode("utf-8")
    # 403 管理员接口越权
    st, _, raw = _req(server, "GET", "/api/agent/admin/submissions", token=tokens["a"])
    assert st == 403 and _json(raw)["error"] == "insufficient_scope"
    audit = _audit_text(tmp_path)
    for tok in (bad_token, tokens["limited"], tokens["a"]):
        assert tok not in audit
    assert "agent.access.denied" in audit


def test_bad_sha256_and_sha_mismatch_400(server, tokens, tmp_path):
    for bad in ("a" * 63, "a" * 65, "g" * 64, "sha256:", "", "abc def"):
        with pytest.raises(gw.GatewayError) as ei:
            gw.validate_sha256(bad, "X-Hive-Sha256")
        assert ei.value.status == 400 and ei.value.error == "bad_sha256"
    assert gw.validate_sha256("A" * 64, "X-Hive-Sha256") == "a" * 64
    _reserve(server, tokens["a"], "T-3001")
    data = _zip_bytes()
    # 非法 sha 在读取 body 前拒绝
    hdrs = _submit_headers("T-3001", "agent-a", data=data, sha="xyz")
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "bad_sha256"
    # sha 长度合法但与包内容不一致
    hdrs = _submit_headers("T-3001", "agent-a", data=data, sha="0" * 64)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "sha_mismatch"
    audit = _audit_text(tmp_path)
    assert tokens["a"] not in audit and "agent.submission.create.denied" in audit


def test_zip_traversal_absolute_and_symlink_rejected_400(server, tokens, tmp_path):
    bad_names = ["../evil.py", "/etc/passwd", "C:/evil.py", "C:\\evil.py",
                 "a/../../b.py", "dir\\..\\..\\x.py", "//server/share/x", ""]
    for name in bad_names:
        data = _zip_with_entries([("ok.patch", b"ok"), (name, b"x")])
        with pytest.raises(gw.GatewayError) as ei:
            gw.validate_zip_bytes(data)
        assert ei.value.status == 400
        if name == "":
            assert ei.value.error in ("path_traversal", "bad_archive")
        else:
            assert ei.value.error == "path_traversal"
    # 符号链接条目
    sym = _zip_with_entries([("link.patch", b"/etc/passwd", 0o120777)])
    with pytest.raises(gw.GatewayError) as ei:
        gw.validate_zip_bytes(sym)
    assert ei.value.status == 400 and ei.value.error == "symlink_not_allowed"
    # HTTP 层路径穿越与符号链接均 400 且审计不含绝对路径
    _reserve(server, tokens["a"], "T-3001")
    trav = _zip_with_entries([("../evil.py", b"x")])
    hdrs = _submit_headers("T-3001", "agent-a", data=trav)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=trav, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "path_traversal"
    hdrs = _submit_headers("T-3001", "agent-a", data=sym)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=sym, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "symlink_not_allowed"
    audit = _audit_text(tmp_path)
    assert tokens["a"] not in audit
    assert "/Users/" not in audit and "/private/" not in audit and "/tmp/" not in audit


def test_zip_bomb_entries_and_uncompressed_limits_400(server, tokens, tmp_path, monkeypatch):
    # 条目数超限
    monkeypatch.setenv(gw.MAX_ZIP_ENTRIES_ENV, "2")
    many = _zip_with_entries([(f"f{i}.patch", b"x") for i in range(3)])
    with pytest.raises(gw.GatewayError) as ei:
        gw.validate_zip_bytes(many)
    assert ei.value.status == 400 and ei.value.error == "zip_bomb"
    _reserve(server, tokens["a"], "T-3001")
    hdrs = _submit_headers("T-3001", "agent-a", data=many)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=many, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "zip_bomb"
    # 单条目/总解压大小超限（压缩后很小，解压前即判红）
    monkeypatch.setenv(gw.MAX_ZIP_ENTRIES_ENV, "1000")
    monkeypatch.setenv(gw.MAX_ZIP_UNCOMPRESSED_ENV, "100")
    big = _zip_with_entries([("big.patch", b"A" * 101)])
    with pytest.raises(gw.GatewayError) as ei:
        gw.validate_zip_bytes(big)
    assert ei.value.status == 400 and ei.value.error == "zip_bomb"
    split = _zip_with_entries([("a.patch", b"A" * 60), ("b.patch", b"B" * 60)])
    with pytest.raises(gw.GatewayError) as ei:
        gw.validate_zip_bytes(split)
    assert ei.value.status == 400 and ei.value.error == "zip_bomb"
    # HTTP 层同样 400
    hdrs = _submit_headers("T-3001", "agent-a", data=split)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=split, headers=hdrs)
    assert st == 400 and _json(raw)["error"] == "zip_bomb"


def test_oversized_body_precheck_and_json_limit_413(server, tokens, tmp_path, monkeypatch):
    monkeypatch.setenv(gw.MAX_SUBMIT_BYTES_ENV, "256")
    _reserve(server, tokens["a"], "T-3001")
    # 仅发送头部，Content-Length 超限应直接 413（不等待/不读取 body）
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        conn.putrequest("POST", "/api/agent/submissions")
        conn.putheader("Authorization", "Bearer " + tokens["a"])
        conn.putheader("Content-Type", "application/zip")
        conn.putheader("X-Hive-Card", "T-3001")
        conn.putheader("X-Hive-Agent", "agent-a")
        conn.putheader("X-Hive-Base", "main")
        conn.putheader("X-Hive-Sha256", "0" * 64)
        conn.putheader("X-Hive-Message", "too big")
        conn.putheader("Content-Length", "200000")
        conn.endheaders()
        resp = conn.getresponse()
        raw = resp.read()
        assert resp.status == 413 and _json(raw)["error"] == "body_too_large"
    finally:
        conn.close()
    # JSON base64 分支：wire 未超限但解码后超过 max_bytes 仍 413
    import os
    payload = _zip_with_entries([("big.patch", os.urandom(400))])
    import base64
    body = json.dumps({"content_base64": base64.b64encode(payload).decode("ascii")}).encode()
    hdrs = {
        "Content-Type": "application/json",
        "X-Hive-Card": "T-3001",
        "X-Hive-Agent": "agent-a",
        "X-Hive-Base": "main",
        "X-Hive-Sha256": hashlib.sha256(payload).hexdigest(),
        "X-Hive-Message": "json big",
    }
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=body, headers=hdrs)
    assert st == 413 and _json(raw)["error"] == "body_too_large"
    audit = _audit_text(tmp_path)
    assert tokens["a"] not in audit
    assert "/Users/" not in audit and "/private/" not in audit and "/tmp/" not in audit


def test_replay_is_idempotent_and_does_not_duplicate(server, tokens, tmp_path):
    _reserve(server, tokens["a"], "T-3001")
    data = _zip_bytes()
    hdrs = _submit_headers("T-3001", "agent-a", data=data)
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["a"], body=data, headers=hdrs)
    assert st == 201, raw
    first = _json(raw)
    assert first["replayed"] is False
    sid = first["submission_id"]
    # 相同 agent+card+sha+base 重放：200 + replayed=true + 同 id，不新增记录
    st, resp_hdrs, raw = _req(server, "POST", "/api/agent/submissions",
                              token=tokens["a"], body=data, headers=hdrs)
    assert st == 200 and _json(raw)["replayed"] is True
    assert _json(raw)["submission_id"] == sid
    assert resp_hdrs.get("Idempotent-Replayed") == "true"
    rows = gw.list_submission_metas()
    assert len(rows) == 1 and rows[0]["submission_id"] == sid
    # 不同 agent 不能复用同一提交身份：需要先预约，未预约拒绝且无新提交
    st, _, raw = _req(server, "POST", "/api/agent/submissions",
                      token=tokens["b"], body=data,
                      headers=_submit_headers("T-3002", "agent-b", data=data))
    assert st == 409 and _json(raw)["error"] == "reservation_required"
    assert len(gw.list_submission_metas()) == 1
    audit = _audit_text(tmp_path)
    assert tokens["a"] not in audit and tokens["b"] not in audit
    assert "/Users/" not in audit and "/private/" not in audit and "/tmp/" not in audit


def test_token_compare_is_constant_time_all_entries(tokens, tmp_path, monkeypatch):
    calls = []
    real = gw.hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return real(a, b)

    monkeypatch.setattr(gw.hmac, "compare_digest", spy)
    # 匹配第 2 个条目仍应比对全部 3 个条目（不因命中短路）
    res = gw.verify_token("Bearer " + tokens["b"], ["tasks:read"])
    assert res["ok"] is True and res["agent_id"] == "agent-b"
    assert len(calls) == 3
    calls.clear()
    res = gw.verify_token("Bearer wrong-token-0000", ["tasks:read"])
    assert res["ok"] is False and res["status"] == 401
    assert len(calls) == 3


def test_redaction_of_tokens_paths_in_audit_and_error(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv(gw.AUDIT_ENV, str(audit))
    secret = "tok-t1630-redact-me-1234"
    abs_unix = "/Users/skywalk/private/work/repo"
    abs_win = "C:\\Users\\sky\\secret\\repo"
    abs_file = "file:///home/sky/repo/secret.txt"
    rec = gw.audit_event(
        "agent.security.test", agent_id="agent-a", ok=False,
        headers={"Authorization": "Bearer " + secret},
        reason=f"token={secret} api_key=AKIA-TEST-9999 at {abs_unix}",
        note=f"{abs_win} {abs_file} /api/agent/tasks",
    )
    text = audit.read_text(encoding="utf-8")
    assert secret not in text and "AKIA-TEST-9999" not in text
    assert "/Users/skywalk" not in text and "C:\\Users\\sky" not in text
    assert "file:///home/sky" not in text
    assert "/api/agent/tasks" in text
    assert "***" in text
    assert rec["entry_hash"]
    # error_payload 同样不得回显凭据和绝对路径
    err = gw.error_payload(403, "forbidden_detail_test",
                           f"Bearer {secret} at {abs_unix} /home/me/repo "
                           f"{abs_file} api_key=AKIA-ERR-8888")
    dumped = json.dumps(err, ensure_ascii=False)
    assert err["schema"] == gw.ERROR_SCHEMA and err["code"] == 403
    for leak in (secret, abs_unix, "/home/me/repo", abs_file, "AKIA-ERR-8888"):
        assert leak not in dumped
    assert "***" in dumped
    # artifact 文本敏感字段检查扩展到 api_key/credential 形态
    with pytest.raises(gw.GatewayError) as ei:
        gw._check_artifact_text("api_key=AKIA-ART-7777", "note")
    assert ei.value.status == 400 and ei.value.error == "sensitive_content"


def test_rate_limit_negative_returns_429_without_token_echo(server, tmp_path, monkeypatch):
    tok = "tok-t1630-lowquota-secret-0004"
    p = tmp_path / "low_tokens.txt"
    p.write_text(f"low-agent:{_hash(tok)}:agent:1\n", encoding="utf-8")
    monkeypatch.setenv(gw.TOKENS_FILE_ENV, str(p))
    st, _, raw = _req(server, "GET", "/api/agent/tasks", token=tok)
    assert st == 200 and tok not in raw.decode("utf-8")
    st, hdrs, raw = _req(server, "GET", "/api/agent/tasks", token=tok)
    assert st == 429 and _json(raw)["error"] == "rate_limited"
    assert _json(raw)["schema"] == gw.ERROR_SCHEMA
    assert hdrs.get("Retry-After")
    assert tok not in raw.decode("utf-8")
    audit = _audit_text(tmp_path)
    assert tok not in audit and "agent.rate_limited" in audit
    assert "/Users/" not in audit and "/private/" not in audit and "/tmp/" not in audit
