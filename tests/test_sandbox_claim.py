# -*- coding: utf-8 -*-
"""T-0921 验收：沙盒接活服务端签发（POST /api/sandbox/claim + GET 验签）。

判据：
  * 缺密钥 fail-closed（503 sandbox_off），不 fail-open；
  * 只接受预置三张示例任务；昵称白名单过滤并截断 24 字符；
  * 签发 → 读回 → 验签一致；篡改载荷 → 409 sig_mismatch；
  * 24h 过期返回 410 expired；按 IP 固定窗口限流 429；
  * 不写盘、不碰 hive 账本，响应不泄露路径/密钥。

跑法：python -m pytest -q tests/test_sandbox_claim.py
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_api as api  # noqa: E402

SECRET = "sandbox-test-secret-0123456789"


def _make_server(sandbox):
    dash = api.Dashboard(api.StaticStatus([
        {"id": "T-0001", "title": "示例卡", "state": "ready"}]), ttl=60.0,
        cache_file=None, source_label="test")
    dash.refresh(force=True)
    srv = api.make_server(dash, host="127.0.0.1", port=0, sandbox=sandbox)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, thread


def _stop(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _request(srv, method, path, body=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(data))
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError:
            parsed = {"raw": raw}
        return resp.status, parsed, raw
    finally:
        conn.close()


@pytest.fixture()
def server():
    srv, thread = _make_server(api.SandboxClaims(SECRET, rate_limit=50))
    try:
        yield srv
    finally:
        _stop(srv, thread)


# ---------------- 密钥加载：缺/短一律 fail-closed ----------------


def test_secret_env_short_or_missing_is_disabled():
    assert api.load_sandbox_secret({}) == ""
    assert api.load_sandbox_secret({"HIVE_SANDBOX_SECRET": "too-short"}) == ""
    assert api.load_sandbox_secret({"HIVE_SANDBOX_SECRET": SECRET}) == SECRET
    assert api.SandboxClaims("short").enabled is False
    assert api.SandboxClaims(SECRET).enabled is True


def test_secret_from_file(tmp_path):
    path = tmp_path / "sandbox_secret"
    path.write_text(SECRET + "\n", encoding="utf-8")
    assert api.load_sandbox_secret({"HIVE_SANDBOX_SECRET_FILE": str(path)}) == SECRET
    assert api.load_sandbox_secret({"HIVE_SANDBOX_SECRET_FILE": str(tmp_path / "nope")}) == ""


# ---------------- 签发 / 验签 / 篡改 / 过期 / 限流 ----------------


def test_issue_and_verify_roundtrip():
    box = api.SandboxClaims(SECRET)
    code, data = box.issue("DEMO-01", "路过的评委", ip="10.0.0.1", now=1_700_000_000)
    assert code == 201 and data["ok"] is True and data["issued"] is True
    payload = data["payload"]
    assert payload["id"].startswith("try-") and len(payload["id"]) > 8
    assert payload["tid"] == "DEMO-01" and payload["issued_by"] == "server"
    assert payload["who"] == "路过的评委"
    assert payload["claimed_at"] and payload["expires_at"]
    assert data["sig"] and len(data["sig"]) == 64

    code2, got = box.get(payload["id"], now=1_700_000_100)
    assert code2 == 200 and got["valid"] is True
    assert got["payload"]["id"] == payload["id"] and got["sig"] == data["sig"]


def test_tampered_record_is_sig_mismatch():
    box = api.SandboxClaims(SECRET)
    _, data = box.issue("DEMO-02", "", ip="10.0.0.1", now=1_700_000_000)
    cid = data["payload"]["id"]
    with box._lock:
        box._items[cid]["payload"]["title"] = "被篡改的标题"
    code, got = box.get(cid, now=1_700_000_001)
    assert code == 409 and got["valid"] is False and got["error"] == "sig_mismatch"


def test_bad_task_and_who_sanitized():
    box = api.SandboxClaims(SECRET)
    code, data = box.issue("T-9999", "x", ip="1.1.1.1")
    assert code == 400 and data["error"] == "bad_task"
    _, data2 = box.issue("DEMO-03", "<script>小红</script>\n" + "长" * 60, ip="1.1.1.1")
    who = data2["payload"]["who"]
    assert "<" not in who and ">" not in who and "\n" not in who
    assert len(who) <= 24
    assert "小红" in who


def test_expiry_is_24h_and_410():
    now = [1_700_000_000.0]
    box = api.SandboxClaims(SECRET, ttl=86400, clock=lambda: now[0])
    _, data = box.issue("DEMO-01", "", ip="10.0.0.2")
    cid = data["payload"]["id"]
    now[0] += 86399
    assert box.get(cid)[0] == 200
    now[0] += 1
    code, got = box.get(cid)
    assert code == 410 and got["expired"] is True and got["valid"] is False


def test_rate_limit_per_ip():
    box = api.SandboxClaims(SECRET, rate_limit=2, rate_window=60.0)
    assert box.issue("DEMO-01", "", ip="10.0.0.3", now=100.0)[0] == 201
    assert box.issue("DEMO-01", "", ip="10.0.0.3", now=101.0)[0] == 201
    code, data = box.issue("DEMO-01", "", ip="10.0.0.3", now=102.0)
    assert code == 429 and data["error"] == "rate_limited"
    # 另一个来源不受影响；窗口滑过后恢复
    assert box.issue("DEMO-01", "", ip="10.0.0.4", now=102.0)[0] == 201
    assert box.issue("DEMO-01", "", ip="10.0.0.3", now=161.0)[0] == 201


def test_disabled_box_fails_closed():
    box = api.SandboxClaims("")
    code, data = box.issue("DEMO-01", "")
    assert code == 503 and data["error"] == "sandbox_off"
    code2, data2 = box.get("try-deadbeef")
    assert code2 == 503 and data2["error"] == "sandbox_off"


# ---------------- HTTP 路由 ----------------


def test_http_issue_then_verify(server):
    status, body, raw = _request(server, "POST", "/api/sandbox/claim",
                                 {"tid": "DEMO-01", "who": "评委"})
    assert status == 201 and body["issued"] is True
    cid = body["payload"]["id"]
    assert str(ROOT) not in raw and SECRET not in raw and "Errno" not in raw

    status2, body2, _ = _request(server, "GET", "/api/sandbox/claim/" + cid)
    assert status2 == 200 and body2["valid"] is True
    assert body2["payload"]["id"] == cid


def test_http_bad_inputs(server):
    status, body, _ = _request(server, "POST", "/api/sandbox/claim", {"tid": "T-9999"})
    assert status == 400 and body["error"] == "bad_task"
    status, body, _ = _request(server, "POST", "/api/sandbox/claim", b"{not json")
    assert status == 400 and body["error"] == "bad_json"
    status, body, _ = _request(server, "GET", "/api/sandbox/claim/try-deadbeef")
    assert status == 404 and body["error"] == "not_found"
    status, body, _ = _request(server, "GET", "/api/sandbox/claim/..%2Fetc")
    assert status == 400 and body["error"] == "bad_id"
    status, body, _ = _request(server, "POST", "/api/sandbox/claim", b"x" * (api.SANDBOX_MAX_BODY + 10))
    assert status == 413 and body["error"] == "body_too_large"


def test_http_disabled_is_503():
    srv, thread = _make_server(api.SandboxClaims(""))
    try:
        status, body, _ = _request(srv, "POST", "/api/sandbox/claim", {"tid": "DEMO-01"})
        assert status == 503 and body["error"] == "sandbox_off"
        status2, body2, _ = _request(srv, "GET", "/api/sandbox/claim/try-deadbeef")
        assert status2 == 503 and body2["error"] == "sandbox_off"
    finally:
        _stop(srv, thread)


def test_http_rate_limited():
    srv, thread = _make_server(api.SandboxClaims(SECRET, rate_limit=2))
    try:
        assert _request(srv, "POST", "/api/sandbox/claim", {"tid": "DEMO-01"})[0] == 201
        assert _request(srv, "POST", "/api/sandbox/claim", {"tid": "DEMO-01"})[0] == 201
        status, body, _ = _request(srv, "POST", "/api/sandbox/claim", {"tid": "DEMO-01"})
        assert status == 429 and body["error"] == "rate_limited"
    finally:
        _stop(srv, thread)


# ---------------- T-1372：演示专用号段 DEMO-01..03，旧真实卡号被拒 ----------------


def test_demo_ids_are_dedicated_demo_range():
    assert sorted(api.SANDBOX_TASKS) == ["DEMO-01", "DEMO-02", "DEMO-03"]
    assert all(not re.match(r"^T-\d{4}$", k) for k in api.SANDBOX_TASKS)
    # 保留原来的三个 title 与 submit_shape
    assert api.SANDBOX_TASKS["DEMO-01"]["title"] == "修复一个测试缺口"
    assert api.SANDBOX_TASKS["DEMO-02"]["title"] == "补一份文档漂移"
    assert api.SANDBOX_TASKS["DEMO-03"]["title"] == "给看板加一条空态提示"
    assert "退出码 0" in api.SANDBOX_TASKS["DEMO-01"]["submit_shape"]


def test_old_real_card_ids_are_rejected_as_bad_task():
    box = api.SandboxClaims(SECRET)
    for old in ("T-0941", "T-0942", "T-0943"):
        code, data = box.issue(old, "x", ip="10.0.0.9", now=1_700_000_000)
        assert code == 400 and data["error"] == "bad_task", old
        assert "DEMO-01" in data["detail"] and "DEMO-03" in data["detail"]
        assert "不对应真实卡" in data["detail"]
    # 同一来源换个新号段照常可签（不是被限流误伤）
    assert box.issue("DEMO-01", "x", ip="10.0.0.9", now=1_700_000_001)[0] == 201


def test_http_old_real_card_id_is_400(server):
    status, body, _ = _request(server, "POST", "/api/sandbox/claim", {"tid": "T-0941"})
    assert status == 400 and body["error"] == "bad_task"
    assert "DEMO-01" in body["detail"]
    # 新号段照常可签
    status2, body2, _ = _request(server, "POST", "/api/sandbox/claim",
                                 {"tid": "DEMO-02", "who": "评委"})
    assert status2 == 201 and body2["payload"]["tid"] == "DEMO-02"