# -*- coding: utf-8 -*-
"""写入口验收：验签 → scope → 配额 → 收件箱（起真服务打真请求）。

重点：没有令牌 401、scope 越界 403、令牌过期 401、缺密钥 503 但读接口照常、
重放不重复入账、配额用尽 429 带 Retry-After、body 超限 413。

跑法：python -m pytest -q tests/test_agent_report.py
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import agent_token as at  # noqa: E402
import dashboard_api as api  # noqa: E402

SECRET = b"unit-test-agent-secret-write-01"


def _token(*, tid=None, agent="doubao-win", now=None, days=1):
    return at.mint(agent, ["hiveteam"], [tid] if tid else None, days,
                   secret=SECRET, now=now if now is not None else int(time.time()))


def _event(**over):
    ev = {"event_id": "6f1c2a3b4d5e6f70", "tid": "T-0905", "action": "claim",
          "agent": "doubao-win", "repo": "hiveteam", "ts": int(time.time())}
    ev.update(over)
    return ev


def _server(tmp_path, *, state=True, secret=SECRET):
    return api.make_server(
        api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None),
        host="127.0.0.1", port=0,
        agent_state_dir=str(tmp_path / "state") if state else "",
        agent_secret=secret,
    )


@pytest.fixture()
def server(tmp_path):
    srv = _server(tmp_path)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def post(srv, body, token=None, *, ctype="application/json"):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
    payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
    headers = {"Content-Type": ctype}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn.request("POST", "/api/agent/report", body=payload, headers=headers)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8")
    conn.close()
    try:
        data = json.loads(text)
    except ValueError:
        data = {"raw": text}
    return resp.status, dict(resp.getheaders()), data


def get(srv, path, token=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8")
    conn.close()
    return resp.status, text


def test_report_ok_returns_receipt_and_lands_in_inbox(server):
    status, _h, body = post(server, _event(), _token())
    assert status == 202
    assert body["ok"] is True and body["duplicate"] is False
    assert body["receipt_id"].startswith("rc-")
    code, text = get(server, "/api/agent/inbox")
    assert code == 200
    assert json.loads(text)["count"] == 1


def test_replay_is_duplicate_not_new_row(server):
    post(server, _event(), _token())
    status, _h, body = post(server, _event(), _token())
    assert status == 202 and body["duplicate"] is True
    _code, text = get(server, "/api/agent/inbox")
    assert json.loads(text)["count"] == 1


def test_missing_token_is_401(server):
    status, _h, body = post(server, _event())
    assert status == 401 and body["error"] == "token_missing"


def test_expired_token_is_401(server):
    token = _token(now=int(time.time()) - 3 * 86400)
    status, _h, body = post(server, _event(), token)
    assert status == 401 and "过期" in body["detail"]


def test_scope_denied_is_403(server):
    token = _token(tid="T-0999")
    status, _h, body = post(server, _event(tid="T-0905"), token)
    assert status == 403 and body["error"] == "scope_denied"


def test_agent_mismatch_is_403(server):
    token = _token(agent="other-agent")
    status, _h, body = post(server, _event(agent="doubao-win"), token)
    assert status == 403 and body["error"] == "agent_mismatch"


def test_bad_action_is_400(server):
    status, _h, body = post(server, _event(action="delete"), _token())
    assert status == 400 and body["error"] == "bad_event"


def test_body_too_large_is_413(server):
    status, _h, _body = post(server, b"{" + b" " * (api.AGENT_MAX_BODY + 10) + b"}", _token())
    assert status == 413


def test_wrong_content_type_is_415(server):
    status, _h, body = post(server, _event(), _token(), ctype="text/plain")
    assert status == 415 and body["error"] == "bad_content_type"


def test_second_event_within_interval_is_429(tmp_path):
    srv = _server(tmp_path)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        assert post(srv, _event(), _token())[0] == 202
        status, headers, body = post(srv, _event(event_id="aaaaaaaaaaaaaaaa"), _token())
        assert status == 429 and body["reason"] == "interval"
        assert int(headers["Retry-After"]) > 0
        assert body["next_at"].endswith("Z")
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_missing_secret_blocks_write_but_not_read(tmp_path):
    srv = _server(tmp_path, secret=None)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, _h, body = post(srv, _event(), _token())
        assert status == 503 and body["error"] == "secret_missing"
        # 读接口不受影响：没有快照时是 warming 503，而不是 secret_missing
        code, text = get(srv, "/api/summary")
        assert "secret_missing" not in text
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_write_off_by_default(tmp_path):
    srv = _server(tmp_path, state=False)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, _h, body = post(srv, _event(), _token())
        assert status == 503 and body["error"] == "agent_write_off"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_rejected_body_does_not_poison_keepalive(server):
    """T-0906 线上实测：401 提前 return 会留下没读的 body，keep-alive 下被当成下一行请求。"""
    conn = http.client.HTTPConnection(*server.server_address, timeout=10)
    body = json.dumps(_event(event_id="bbbbbbbbbbbbbbbb"), ensure_ascii=False).encode()
    # 第一条：无令牌 → 401，body 必须已经被读掉
    conn.request("POST", "/api/agent/report", body=body, headers={"Content-Type": "application/json"})
    first = conn.getresponse()
    assert first.status == 401
    first.read()
    # 同一条连接上再发一条合法的：若 body 没读干净，这里会被解析成乱码方法名
    conn.request("POST", "/api/agent/report", body=body,
                 headers={"Content-Type": "application/json",
                          "Authorization": "Bearer " + _token()})
    second = conn.getresponse()
    text = second.read().decode("utf-8")
    conn.close()
    assert second.status == 202, text
    assert json.loads(text)["ok"] is True


# -- 收件箱脱敏：公开面只给打码视图，带令牌才给原文（且按 scope 过滤） --------

def test_public_inbox_is_redacted(server):
    post(server, _event(action="submit", note="内部备注别外传", evidence="2da9a6b"), _token())
    code, text = get(server, "/api/agent/inbox")
    assert code == 200
    data = json.loads(text)
    assert data["redacted"] is True and data["count"] == 1
    ev = data["events"][0]
    # 留：看板本来就公开的
    assert (ev["seq"], ev["tid"], ev["action"], ev["repo"]) == (1, "T-0905", "submit", "hiveteam")
    # 抹：谁、何时（只到日）、说了什么、event_id
    assert ev["agent"] == "dou***"
    assert len(ev["date"]) == 10 and ev["date"].count("-") == 2
    assert ev["has_note"] is True and ev["has_evidence"] is True
    for leaked in ("note", "evidence", "event_id", "ts", "server_ts"):
        assert leaked not in ev
    assert "内部备注别外传" not in text and "2da9a6b" not in text


def test_token_inbox_returns_full_events(server):
    post(server, _event(action="submit", note="备注", evidence="2da9a6b"), _token())
    code, text = get(server, "/api/agent/inbox", token=_token())
    assert code == 200
    data = json.loads(text)
    assert data["redacted"] is False and data["count"] == 1
    ev = data["events"][0]
    assert ev["agent"] == "doubao-win" and ev["event_id"] == "6f1c2a3b4d5e6f70"
    assert ev["note"] == "备注" and ev["evidence"] == "2da9a6b"


def test_token_inbox_is_filtered_by_scope(server):
    post(server, _event(), _token(tid="T-0905"))
    post(server, _event(event_id="cccccccccccccccc", tid="T-0999"), _token(tid="T-0999"))
    _code, text = get(server, "/api/agent/inbox?limit=50", token=_token(tid="T-0905"))
    data = json.loads(text)
    assert [e["tid"] for e in data["events"]] == ["T-0905"]


def test_invalid_token_on_inbox_is_401(server):
    status, text = get(server, "/api/agent/inbox", token="hv_not-a-real-token")
    assert status == 401 and json.loads(text)["error"] == "token_invalid"


def test_inbox_without_secret_serves_redacted_but_rejects_token(tmp_path):
    srv = _server(tmp_path, secret=None)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        code, text = get(srv, "/api/agent/inbox")
        assert code == 200 and json.loads(text)["redacted"] is True
        code2, text2 = get(srv, "/api/agent/inbox", token=_token())
        assert code2 == 503 and json.loads(text2)["error"] == "secret_missing"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


# -- T-0909：服务端按 kid 选钥（密钥表两把并存） -------------------------------

K1 = b"unit-test-keyring-hv1-0123456789"
K2 = b"unit-test-keyring-hv2-0123456789"
RING = {"hv1": K1, "hv2": K2}


def test_keyring_server_accepts_hv2_and_rejects_wrong_key(tmp_path):
    srv = api.make_server(
        api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None),
        host="127.0.0.1", port=0,
        agent_state_dir=str(tmp_path / "state"), agent_secret=dict(RING),
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    now = int(time.time())
    try:
        good = at.mint("doubao-win", ["hiveteam"], ["T-0905"], 1, keyring=RING, now=now, kid="hv2")
        status, _h, body = post(srv, _event(), good)
        assert status == 202 and body["ok"] is True
        # 载荷写 hv2、却拿 hv1 的钥匙签：验签必须失败
        wrong = at.mint("doubao-win", ["hiveteam"], ["T-0905"], 1, secret=K1, now=now, kid="hv2")
        status2, _h2, body2 = post(srv, _event(event_id="dddddddddddddddd"), wrong)
        assert status2 == 401 and body2["error"] == "token_invalid"
        assert "签名" in body2["detail"]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_load_agent_secret_returns_keyring(tmp_path):
    two = tmp_path / "agent_secret"
    two.write_text(f"hv1={K1.decode()}\nhv2={K2.decode()}\n", encoding="utf-8")
    assert api.load_agent_secret(env={"HIVE_AGENT_SECRET_FILE": str(two)}) == RING
    single = tmp_path / "single"
    single.write_bytes(b"s" * 32)
    assert api.load_agent_secret(env={"HIVE_AGENT_SECRET_FILE": str(single)}) == {"hv1": b"s" * 32}
    # 线上真实形态：44 字节 base64 末尾带 `=`（曾被误判为 kid=secret → 写口 503）
    b64 = ("A" * 42 + "B=").encode()
    b64file = tmp_path / "b64"
    b64file.write_bytes(b64)
    assert api.load_agent_secret(env={"HIVE_AGENT_SECRET_FILE": str(b64file)}) == {"hv1": b64}
    bad = tmp_path / "bad"
    bad.write_text(f"hv9={K1.decode()}\n", encoding="utf-8")
    assert api.load_agent_secret(env={"HIVE_AGENT_SECRET_FILE": str(bad)}) is None


# -- T-0910：吊销表走 env 指的路径，吊销后下一次请求立刻 401 -------------------

class _PermitQuota:
    """放行所有写入的假配额：本用例只验吊销，不想被 2 分钟间隔挡住。"""

    def take(self, agent):
        class _D:
            ok = True
        return _D()


def test_revoked_jti_takes_effect_via_env_path(tmp_path, monkeypatch):
    revoked = tmp_path / "agent_revoked.jsonl"
    monkeypatch.setenv("HIVE_AGENT_REVOKED_FILE", str(revoked))
    srv = api.make_server(
        api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None),
        host="127.0.0.1", port=0,
        agent_state_dir=str(tmp_path / "state"), agent_secret=SECRET,
        agent_quota=_PermitQuota(),
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        token = _token()
        assert post(srv, _event(), token)[0] == 202
        jti = at.verify(token, secret=SECRET)["jti"]
        at.revoke(jti, "演练", path=revoked)              # 相当于宿主机上执行 revoke
        status, _h, body = post(srv, _event(event_id="eeeeeeeeeeeeeeee"), token)
        assert status == 401 and body["error"] == "token_invalid"
        assert "吊销" in body["detail"]
        # 没被吊销的另一枚令牌照常能写（吊销只针对 jti，不误伤）
        other = _token()
        assert post(srv, _event(event_id="ffffffffffffffff"), other)[0] == 202
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)

# -- T-1374：公开回执查询 /api/agent/receipt/<receipt_id> --------------------


def _get_json(srv, path, token=None):
    code, text = get(srv, path, token)
    try:
        data = json.loads(text)
    except ValueError:
        data = {"raw": text}
    return code, text, data


def test_public_receipt_lookup_returns_note_and_evidence_without_secrets(server):
    status, _h, body = post(server, _event(action="submit", note="内部备注别外传", evidence="2da9a6b"),
                            _token())
    assert status == 202
    rid = body["receipt_id"]
    code, text, data = _get_json(server, "/api/agent/receipt/" + rid)
    assert code == 200 and data["ok"] is True
    assert data["receipt_id"] == rid and data["seq"] == 1
    assert (data["tid"], data["action"], data["repo"]) == ("T-0905", "submit", "hiveteam")
    assert data["agent"] == "dou***"
    assert data["note"] == "内部备注别外传" and data["evidence"] == "2da9a6b"
    assert len(data["date"]) == 10 and data["date"].count("-") == 2
    # 不泄漏 event_id / server_ts / ts / 令牌 / 内部路径
    for leaked in ("event_id", "server_ts", '"ts"'):
        assert leaked not in text
    assert "6f1c2a3b4d5e6f70" not in text
    assert "hv_" not in text and str(ROOT) not in text
    # 公开 inbox 脱敏规则未回退：无令牌仍看不到 note/evidence 原文，也看不到 event_id
    code2, text2 = get(server, "/api/agent/inbox")
    assert code2 == 200
    pub = json.loads(text2)
    assert pub["redacted"] is True
    assert "内部备注别外传" not in text2 and "2da9a6b" not in text2
    assert "event_id" not in pub["events"][0]
    # 带令牌原文视图也不受影响
    code3, text3 = get(server, "/api/agent/inbox", token=_token())
    assert code3 == 200
    full = json.loads(text3)
    assert full["redacted"] is False and full["events"][0]["event_id"] == "6f1c2a3b4d5e6f70"


def test_public_receipt_lookup_bad_or_unknown(server):
    code, _text, data = _get_json(server, "/api/agent/receipt/not-a-rc")
    assert code == 400 and data["error"] == "bad_receipt_id"
    code, _text, data = _get_json(server, "/api/agent/receipt/hv_not-a-real-token")
    assert code == 400 and data["error"] == "bad_receipt_id"
    code, _text, data = _get_json(server, "/api/agent/receipt/rc-000000000000")
    assert code == 404 and data["error"] == "receipt_not_found"


def test_public_receipt_without_state_dir_is_503(tmp_path):
    srv = _server(tmp_path, state=False)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        code, _text, data = _get_json(srv, "/api/agent/receipt/rc-000000000000")
        assert code == 503 and data["error"] == "agent_write_off"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
