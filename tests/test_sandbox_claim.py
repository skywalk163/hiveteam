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

# ---------------- T-1374：沙箱交付证据 submit + 公开证据 proof ----------------


def _issue(box, tid="DEMO-01", who="评委", ip="10.0.0.1", now=1_700_000_000):
    code, data = box.issue(tid, who, ip=ip, now=now)
    assert code == 201, data
    return data["payload"]["id"], data


def test_submit_then_proof_roundtrip():
    box = api.SandboxClaims(SECRET, rate_limit=50)
    cid, _ = _issue(box)
    # 未交付时：proof 可读，delivery 为 None
    code, p0 = box.proof(cid, now=1_700_000_100)
    assert code == 200 and p0["ok"] is True and p0["valid"] is True
    assert p0["delivery"] is None and p0["payload"]["id"] == cid
    assert p0["payload"]["tid"] == "DEMO-01"
    assert "不写 hive 账本" in p0["scope_note"] and "不是真实卡验收" in p0["scope_note"]
    assert "sig" not in p0
    # 提交交付证据
    code, s = box.submit(cid, "sha256:abc123def456", "补了 3 条反例用例",
                         ip="10.0.0.1", now=1_700_000_200)
    assert code == 201 and s["ok"] is True and s["duplicate"] is False
    assert s["id"] == cid and s["tid"] == "DEMO-01"
    assert s["verify_url"] == "/api/sandbox/proof/" + cid
    d = s["delivery"]
    assert d["receipt_id"].startswith("rc-") and len(d["receipt_id"]) == 15
    assert d["evidence"] == "sha256:abc123def456" and d["summary"] == "补了 3 条反例用例"
    assert d["delivered_at"].endswith("+00:00") and "T" in d["delivered_at"]
    # proof 公开读出 delivery
    code, p = box.proof(cid, now=1_700_000_300)
    assert code == 200 and p["delivery"] == d
    # get（claim 验签）保持向后兼容：不因交付而变形
    code, g = box.get(cid, now=1_700_000_300)
    assert code == 200 and g["valid"] is True and "sig" in g and "delivery" not in g


def test_submit_duplicate_same_content_returns_original_receipt():
    box = api.SandboxClaims(SECRET, rate_limit=50)
    cid, _ = _issue(box)
    c1, s1 = box.submit(cid, "证据 A", "摘要 A", ip="10.0.0.1", now=1_700_000_200)
    assert c1 == 201
    c2, s2 = box.submit(cid, " 证据 A ", "摘要 A", ip="10.0.0.2", now=1_700_000_300)
    assert c2 == 200 and s2["duplicate"] is True and s2["ok"] is True
    assert s2["delivery"] == s1["delivery"]
    assert s2["delivery"]["receipt_id"] == s1["delivery"]["receipt_id"]
    # 不同内容 → 409 already_submitted，原记录不变
    c3, s3 = box.submit(cid, "证据 B", "摘要 A", ip="10.0.0.3", now=1_700_000_400)
    assert c3 == 409 and s3["error"] == "already_submitted" and s3["ok"] is False
    c4, s4 = box.submit(cid, "证据 A", "摘要 B", ip="10.0.0.4", now=1_700_000_500)
    assert c4 == 409 and s4["error"] == "already_submitted"
    code, p = box.proof(cid, now=1_700_000_600)
    assert code == 200 and p["delivery"]["evidence"] == "证据 A"
    assert p["delivery"]["summary"] == "摘要 A"


def test_submit_validation_and_error_semantics():
    box = api.SandboxClaims(SECRET, rate_limit=50)
    cid, _ = _issue(box)
    # 缺/空/超长 evidence，非字符串 → 400 bad_evidence，且不落交付
    for bad in ("", "   ", "x" * 301, None, 123):
        code, data = box.submit(cid, bad, "", ip="10.0.0.1", now=1_700_000_100)
        assert code == 400 and data["error"] == "bad_evidence", bad
    code, data = box.submit(cid, "ok 证据", "s" * 501, ip="10.0.0.1", now=1_700_000_100)
    assert code == 400 and data["error"] == "bad_summary"
    code, data = box.submit(cid, "ok 证据", 42, ip="10.0.0.1", now=1_700_000_100)
    assert code == 400 and data["error"] == "bad_summary"
    assert box.proof(cid, now=1_700_000_100)[1]["delivery"] is None
    # 编号格式 / 查无（与 get 同语义）
    assert box.submit("bogus", "e", ip="10.0.0.1", now=1_700_000_100)[0] == 400
    assert box.submit("try-deadbeef", "e", ip="10.0.0.1", now=1_700_000_100)[0] == 404
    assert box.proof("bogus")[0] == 400
    assert box.proof("try-deadbeef")[0] == 404
    # 边界：evidence 300 字 / summary 500 字可以；summary 缺省为空串
    code, ok = box.submit(cid, "e" * 300, "s" * 500, ip="10.0.0.1", now=1_700_000_200)
    assert code == 201 and len(ok["delivery"]["evidence"]) == 300
    assert len(ok["delivery"]["summary"]) == 500
    code2, s2 = box.submit(cid, "e" * 300, "s" * 500, ip="10.0.0.2", now=1_700_000_300)
    assert code2 == 200 and s2["duplicate"] is True
    # 另一个编号只带 evidence（summary 默认空）也能提交
    cid2, _ = _issue(box, tid="DEMO-02", ip="10.0.0.9", now=1_700_000_210)
    code3, s3 = box.submit(cid2, "只有证据", ip="10.0.0.9", now=1_700_000_220)
    assert code3 == 201 and s3["delivery"]["summary"] == ""


def test_submit_and_proof_expire_with_claim_record():
    now = [1_700_000_000.0]
    box = api.SandboxClaims(SECRET, ttl=86400, rate_limit=50, clock=lambda: now[0])
    cid, _ = _issue(box, now=None)
    assert box.submit(cid, "证据", "", ip="10.0.0.1")[0] == 201
    now[0] += 86399
    assert box.proof(cid)[0] == 200
    now[0] += 1
    code, p = box.proof(cid)
    assert code == 410 and p["expired"] is True and p["valid"] is False
    code, s = box.submit(cid, "证据", "", ip="10.0.0.2")
    assert code == 410 and s["error"] == "expired"
    # 过期记录被清理后就是 404：交付随原记录一起过期，不单独续命
    now[0] += 10
    assert box.issue("DEMO-02", "", ip="10.0.0.3")[0] == 201  # 触发惰性 purge
    assert cid not in box._items
    assert box.proof(cid)[0] == 404
    assert box.submit(cid, "证据", "", ip="10.0.0.4")[0] == 404


def test_tampered_record_blocks_submit_and_proof():
    box = api.SandboxClaims(SECRET, rate_limit=50)
    cid, _ = _issue(box)
    with box._lock:
        box._items[cid]["payload"]["title"] = "被篡改的标题"
    code, data = box.proof(cid, now=1_700_000_100)
    assert code == 409 and data["error"] == "sig_mismatch" and data["valid"] is False
    code, data = box.submit(cid, "证据", "", ip="10.0.0.1", now=1_700_000_100)
    assert code == 409 and data["error"] == "sig_mismatch" and data["valid"] is False


def test_submit_and_proof_disabled_is_503():
    box = api.SandboxClaims("")
    code, data = box.submit("try-deadbeef", "证据")
    assert code == 503 and data["error"] == "sandbox_off"
    code, data = box.proof("try-deadbeef")
    assert code == 503 and data["error"] == "sandbox_off"


def test_submit_shares_ip_rate_limit_with_claim():
    box = api.SandboxClaims(SECRET, rate_limit=2, rate_window=60.0)
    cid, _ = _issue(box, now=100.0)                                   # 第 1 次
    assert box.submit(cid, "证据", "", ip="10.0.0.1", now=101.0)[0] == 201  # 第 2 次
    code, data = box.submit(cid, "证据2", "", ip="10.0.0.1", now=102.0)
    assert code == 429 and data["error"] == "rate_limited"           # 第 3 次超限
    # 另一 IP 不受影响（已过限流校验 → 命中重复内容冲突）
    code, data = box.submit(cid, "证据2", "", ip="10.0.0.2", now=102.0)
    assert code == 409 and data["error"] == "already_submitted"
    # 窗口滑过后恢复
    code, data = box.submit(cid, "证据2", "", ip="10.0.0.1", now=161.0)
    assert code == 409 and data["error"] == "already_submitted"


def test_submit_and_proof_do_not_touch_disk(monkeypatch):
    import builtins
    box = api.SandboxClaims(SECRET, rate_limit=50)
    cid, _ = _issue(box)
    real_open = builtins.open

    def boom(*args, **kwargs):
        raise AssertionError("沙箱 submit/proof 不得读写磁盘：%r" % (args,))

    monkeypatch.setattr(builtins, "open", boom)
    try:
        assert box.submit(cid, "证据", "摘要", ip="10.0.0.1", now=1_700_000_200)[0] == 201
        code, p = box.proof(cid, now=1_700_000_300)
        assert code == 200 and p["delivery"]["evidence"] == "证据"
    finally:
        monkeypatch.setattr(builtins, "open", real_open)


def test_http_submit_then_public_proof(server):
    status, claim, _raw0 = _request(server, "POST", "/api/sandbox/claim",
                                    {"tid": "DEMO-01", "who": "评委"})
    assert status == 201
    cid = claim["payload"]["id"]
    # 未提交也能公开看 proof（delivery null）
    status, p0, raw_p0 = _request(server, "GET", "/api/sandbox/proof/" + cid)
    assert status == 200 and p0["valid"] is True and p0["delivery"] is None
    assert "不写 hive 账本" in p0["scope_note"] and SECRET not in raw_p0
    # 缺 evidence → 400
    status, body, _ = _request(server, "POST", "/api/sandbox/submit",
                               {"id": cid, "evidence": ""})
    assert status == 400 and body["error"] == "bad_evidence"
    # 正常提交
    status, s, raw_s = _request(server, "POST", "/api/sandbox/submit",
                                {"id": cid, "evidence": "sha256:abc123", "summary": "三条反例用例"})
    assert status == 201 and s["ok"] is True and s["duplicate"] is False
    rid = s["delivery"]["receipt_id"]
    assert rid.startswith("rc-") and s["verify_url"] == "/api/sandbox/proof/" + cid
    assert str(ROOT) not in raw_s and SECRET not in raw_s and "Errno" not in raw_s
    # 相同内容重复提交（用 cid 别名）→ 200 duplicate true 原回执
    status, s2, _ = _request(server, "POST", "/api/sandbox/submit",
                             {"cid": cid, "evidence": "sha256:abc123", "summary": "三条反例用例"})
    assert status == 200 and s2["duplicate"] is True
    assert s2["delivery"]["receipt_id"] == rid
    # 不同内容 → 409 already_submitted
    status, s3, _ = _request(server, "POST", "/api/sandbox/submit",
                             {"id": cid, "evidence": "另一份证据"})
    assert status == 409 and s3["error"] == "already_submitted"
    # 公开 proof 读出交付，不泄露路径/密钥
    status, p1, raw_p1 = _request(server, "GET", "/api/sandbox/proof/" + cid)
    assert status == 200 and p1["delivery"]["receipt_id"] == rid
    assert p1["delivery"]["evidence"] == "sha256:abc123"
    assert p1["delivery"]["summary"] == "三条反例用例"
    assert p1["delivery"]["delivered_at"] == s["delivery"]["delivered_at"]
    assert str(ROOT) not in raw_p1 and SECRET not in raw_p1
    # 原 claim 验签接口保持向后兼容
    status, g, _ = _request(server, "GET", "/api/sandbox/claim/" + cid)
    assert status == 200 and g["valid"] is True and g["sig"] == claim["sig"]


def test_http_submit_bad_inputs_and_errors(server):
    status, body, _ = _request(server, "POST", "/api/sandbox/submit", b"{not json")
    assert status == 400 and body["error"] == "bad_json"
    status, body, _ = _request(server, "POST", "/api/sandbox/submit",
                               b"x" * (api.SANDBOX_MAX_BODY + 10))
    assert status == 413 and body["error"] == "body_too_large"
    status, body, _ = _request(server, "POST", "/api/sandbox/submit",
                               {"id": "try-deadbeef", "evidence": "e"})
    assert status == 404 and body["error"] == "not_found"
    status, body, _ = _request(server, "POST", "/api/sandbox/submit",
                               {"id": "bogus", "evidence": "e"})
    assert status == 400 and body["error"] == "bad_id"
    status, body, _ = _request(server, "GET", "/api/sandbox/proof/try-deadbeef")
    assert status == 404 and body["error"] == "not_found"
    status, body, _ = _request(server, "GET", "/api/sandbox/proof/..%2Fetc")
    assert status == 400 and body["error"] == "bad_id"


def test_http_submit_and_proof_disabled_is_503():
    srv, thread = _make_server(api.SandboxClaims(""))
    try:
        status, body, _ = _request(srv, "POST", "/api/sandbox/submit",
                                   {"id": "try-deadbeef", "evidence": "e"})
        assert status == 503 and body["error"] == "sandbox_off"
        status2, body2, _ = _request(srv, "GET", "/api/sandbox/proof/try-deadbeef")
        assert status2 == 503 and body2["error"] == "sandbox_off"
    finally:
        _stop(srv, thread)
