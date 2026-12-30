# -*- coding: utf-8 -*-
"""T-1626 验收：外网 Agent 示例客户端（stdlib）完整流程与错误处理。"""
from __future__ import annotations

import hashlib
import io
import json
import socket
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agent_demo_client as cli  # noqa: E402

TOKEN = "demo-token-abcdef-123456"
URL = "http://gateway.local"
PATCH_TEXT = (
    "diff --git a/allowed.txt b/allowed.txt\n"
    "--- a/allowed.txt\n"
    "+++ b/allowed.txt\n"
    "@@ -1 +1 @@\n"
    "-old\n"
    "+new\n"
)


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, headers=None, body=None, timeout=30):
        self.calls.append({
            "method": method, "url": url, "headers": dict(headers or {}),
            "body": body, "timeout": timeout,
        })
        return self.handler(method, url, dict(headers or {}), body, timeout)


def _json_resp(status, obj, headers=None):
    return status, dict(headers or {}), json.dumps(obj).encode("utf-8")


def _run(argv, *, env=None, transport=None):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, env=env or {}, transport=transport, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def _base_env():
    return {
        cli.URL_ENV: URL,
        cli.TOKEN_ENV: TOKEN,
        cli.AGENT_ENV: "demo-agent",
    }


def test_full_flow_tasks_reserve_submit_status(tmp_path):
    patch_file = tmp_path / "fix.patch"
    patch_file.write_text(PATCH_TEXT, encoding="utf-8")
    state = {"submission": None, "reservation": None}

    def handler(method, url, headers, body, timeout):
        assert headers.get("Authorization") == "Bearer " + TOKEN
        if method == "GET" and url.startswith(URL + "/api/agent/tasks?"):
            assert "state=ready" in url and "limit=5" in url
            return _json_resp(200, {
                "schema": "hiveteam.agent.tasks/v1", "total": 1, "count": 1,
                "tasks": [{"id": "T-1000", "title": "演示任务",
                           "state_label": "ready"}],
            })
        if method == "POST" and url == URL + "/api/agent/tasks/T-1000/reserve":
            payload = json.loads(body.decode("utf-8"))
            assert payload == {"ttl_seconds": 120}
            state["reservation"] = {
                "reservation_id": "rsv_demo", "card_id": "T-1000",
                "status": "active", "expires_at": "2026-12-30T12:00:00+00:00",
            }
            return _json_resp(201, {"ok": True, "schema": "hiveteam.agent.reservation/v1",
                                    "reservation": state["reservation"]})
        if method == "POST" and url == URL + "/api/agent/submissions":
            assert headers.get("Content-Type") == "application/zip"
            assert headers.get("X-Hive-Card") == "T-1000"
            assert headers.get("X-Hive-Agent") == "demo-agent"
            assert headers.get("X-Hive-Base") == "main"
            # 中文 message 以 UTF-8 字节放进 latin-1 header
            msg = headers["X-Hive-Message"].encode("latin-1").decode("utf-8")
            assert msg == "修复问题"
            assert headers.get("X-Hive-Sha256") == hashlib.sha256(body).hexdigest()
            with zipfile.ZipFile(io.BytesIO(body)) as zf:
                names = zf.namelist()
                assert names == ["fix.patch"]
                assert zf.read("fix.patch").decode("utf-8") == PATCH_TEXT
            state["submission"] = {
                "submission_id": "sub_demo0001", "card_id": "T-1000",
                "agent_id": "demo-agent", "status": "pending_review",
                "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                "created_at": "2026-12-30T10:00:00+00:00",
                "updated_at": "2026-12-30T10:00:00+00:00",
            }
            return _json_resp(201, {
                "schema": "hiveteam.agent.submission/v1",
                "submission_id": "sub_demo0001", "status": "pending_review",
                "url": "/api/agent/submissions/sub_demo0001", "replayed": False,
                "submission": state["submission"],
            }, headers={"Location": "/api/agent/submissions/sub_demo0001",
                        "Idempotent-Replayed": "false"})
        if method == "GET" and url == URL + "/api/agent/submissions/sub_demo0001":
            return _json_resp(200, {"schema": "hiveteam.agent.submission/v1",
                                    "submission": state["submission"]})
        if method == "GET" and url == URL + "/api/agent/reservations":
            return _json_resp(200, {"schema": "hiveteam.agent.reservations/v1",
                                    "count": 1,
                                    "reservations": [state["reservation"]]})
        if method == "GET" and url.startswith(URL + "/api/agent/submissions"):
            return _json_resp(200, {"schema": "hiveteam.agent.submissions/v1",
                                    "count": 1,
                                    "submissions": [state["submission"]]})
        return _json_resp(404, {"schema": "hiveteam.agent.error/v1",
                                "code": 404, "error": "not_found"})

    transport = FakeTransport(handler)
    env = _base_env()
    code, out, err = _run(["tasks", "--limit", "5"], env=env, transport=transport)
    assert code == 0 and "T-1000" in out and "演示任务" in out, (out, err)
    code, out, err = _run(["reserve", "T-1000", "--ttl", "120"], env=env,
                          transport=transport)
    assert code == 0 and "rsv_demo" in out, (out, err)
    code, out, err = _run(
        ["submit", "--card", "T-1000", "--patch", str(patch_file),
         "--message", "修复问题", "--base", "main"], env=env, transport=transport)
    assert code == 0 and "sub_demo0001" in out and "pending_review" in out, (out, err)
    assert TOKEN not in out and TOKEN not in err
    code, out, err = _run(["status", "sub_demo0001"], env=env, transport=transport)
    assert code == 0 and "sub_demo0001" in out and "pending_review" in out, (out, err)
    code, out, err = _run(["status", "--json"], env=env, transport=transport)
    assert code == 0
    combined = json.loads(out)
    assert combined["reservations"]["count"] == 1
    assert combined["submissions"]["count"] == 1
    # 校验请求头/URL/方法，且所有调用都携带脱敏前的 bearer（仅内存中）
    methods = [(c["method"], c["url"]) for c in transport.calls]
    assert ("GET", URL + "/api/agent/tasks?state=ready&limit=5") in methods
    assert ("POST", URL + "/api/agent/tasks/T-1000/reserve") in methods
    assert ("POST", URL + "/api/agent/submissions") in methods


def test_build_submission_zip_bundle_and_passthrough(tmp_path):
    bundle = tmp_path / "change.bundle"
    bundle.write_bytes(b"# v2 git bundle\n@refs/heads/main\n")
    data = cli.build_submission_zip(bundle=str(bundle))
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert zf.namelist() == ["change.bundle"]
        assert zf.read("change.bundle").startswith(b"# v2 git bundle")
    # 已存在的 zip 原样透传
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("submission.bundle", b"# v2 git bundle\n")
    zpath = tmp_path / "ready.zip"
    zpath.write_bytes(buf.getvalue())
    assert cli.build_submission_zip(patch=str(zpath)) == buf.getvalue()
    # 非法文件与参数组合
    bad = tmp_path / "bad.bundle"
    bad.write_text("not a bundle", encoding="utf-8")
    try:
        cli.build_submission_zip(bundle=str(bad))
        raise AssertionError("should reject invalid bundle")
    except cli.ClientError as exc:
        assert exc.code == "bad_bundle"
    try:
        cli.build_submission_zip()
        raise AssertionError("should require one source")
    except cli.ClientError as exc:
        assert exc.code == "usage_error"


def test_token_redaction_on_api_error_network_exception_and_json(tmp_path):
    secret = "tok-super-secret-998877"
    env = {cli.URL_ENV: URL, cli.TOKEN_ENV: secret, cli.AGENT_ENV: "demo-agent"}
    # 1) 服务端错误 body 回显 token -> 打印前脱敏
    def api_handler(method, url, headers, body, timeout):
        return _json_resp(401, {"schema": "hiveteam.agent.error/v1", "code": 401,
                                "error": "invalid_token",
                                "detail": "bad token " + secret})
    code, out, err = _run(["tasks"], env=env, transport=FakeTransport(api_handler))
    assert code == 1
    assert "401" in err and "invalid_token" in err and "HIVE_AGENT_TOKEN" in err
    assert secret not in out and secret not in err
    # 2) 网络异常消息里带 token -> 脱敏并给出断网提示
    def boom(method, url, headers, body, timeout):
        raise RuntimeError("connection reset with Bearer " + secret)
    code, out, err = _run(["tasks"], env=env, transport=FakeTransport(boom))
    assert code == 1
    assert "network_error" in err and "HIVE_AGENT_URL" in err
    assert secret not in out and secret not in err
    # 3) --json 输出同样脱敏
    def echo_handler(method, url, headers, body, timeout):
        return _json_resp(200, {"tasks": [], "total": 0,
                                "note": "Bearer " + secret + " " + secret})
    code, out, err = _run(["--json", "tasks"], env=env,
                          transport=FakeTransport(echo_handler))
    assert code == 0
    assert secret not in out
    assert "***" in out
    # 静态检查脚本源码不包含任何硬编码密钥
    src = (ROOT / "scripts" / "agent_demo_client.py").read_text(encoding="utf-8")
    assert secret not in src and "demo-token-abcdef" not in src


def test_clear_errors_for_missing_config_403_and_bad_json(tmp_path):
    # 缺 URL
    code, out, err = _run(["tasks"], env={cli.TOKEN_ENV: TOKEN})
    assert code == 1 and "HIVE_AGENT_URL" in err
    # 缺 TOKEN
    code, out, err = _run(["tasks"], env={cli.URL_ENV: URL})
    assert code == 1 and "HIVE_AGENT_TOKEN" in err
    # 403 scope 不足提示
    def forbidden(method, url, headers, body, timeout):
        return _json_resp(403, {"schema": "hiveteam.agent.error/v1", "code": 403,
                                "error": "insufficient_scope",
                                "detail": "缺少 submissions:write"})
    code, out, err = _run(["tasks"], env=_base_env(),
                          transport=FakeTransport(forbidden))
    assert code == 1
    assert "403" in err and "insufficient_scope" in err and "scope" in err.lower()
    # 413 提示大小限制/artifact
    def too_large(method, url, headers, body, timeout):
        return _json_resp(413, {"schema": "hiveteam.agent.error/v1", "code": 413,
                                "error": "body_too_large", "detail": "超过上限"})
    patch = tmp_path / "p.patch"
    patch.write_text(PATCH_TEXT, encoding="utf-8")
    code, out, err = _run(
        ["submit", "--card", "T-1000", "--patch", str(patch), "--message", "x"],
        env=_base_env(), transport=FakeTransport(too_large))
    assert code == 1 and "413" in err and "artifact" in err
    # 非 JSON 响应
    def broken(method, url, headers, body, timeout):
        return 200, {}, b"<html>bad gateway</html>"
    code, out, err = _run(["tasks"], env=_base_env(), transport=FakeTransport(broken))
    assert code == 1 and "bad_response" in err
    # 互斥参数：argparse 拒绝
    code, out, err = _run(["submit", "--card", "T-1", "--patch", str(patch),
                           "--bundle", str(patch), "--message", "x"], env=_base_env())
    assert code == 2


def test_network_error_hint_real_closed_port(tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    env = {cli.URL_ENV: "http://127.0.0.1:%s" % port, cli.TOKEN_ENV: TOKEN}
    code, out, err = _run(["--timeout", "2", "tasks"], env=env)
    assert code == 1, (out, err)
    assert "network_error" in err and "HIVE_AGENT_URL" in err
    assert "Traceback" not in err


def test_real_local_http_server_roundtrip(tmp_path):
    received = {"tasks": 0, "reserve": 0, "submit": None, "status": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, obj):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self):
            return self.headers.get("Authorization") == "Bearer " + TOKEN

        def do_GET(self):
            if not self._auth_ok():
                return self._send(401, {"schema": "hiveteam.agent.error/v1",
                                        "code": 401, "error": "missing_token"})
            if self.path.startswith("/api/agent/tasks"):
                received["tasks"] += 1
                return self._send(200, {"schema": "hiveteam.agent.tasks/v1",
                                        "total": 1, "count": 1,
                                        "tasks": [{"id": "T-2000",
                                                   "state_label": "ready",
                                                   "title": "本地服务任务"}]})
            if self.path.startswith("/api/agent/submissions/sub_real0001"):
                received["status"] += 1
                return self._send(200, {"schema": "hiveteam.agent.submission/v1",
                                        "submission": {"submission_id": "sub_real0001",
                                                       "status": "pending_review",
                                                       "card_id": "T-2000",
                                                       "agent_id": "demo-agent"}})
            return self._send(404, {"schema": "hiveteam.agent.error/v1",
                                    "code": 404, "error": "not_found"})

        def do_POST(self):
            if not self._auth_ok():
                return self._send(401, {"schema": "hiveteam.agent.error/v1",
                                        "code": 401, "error": "missing_token"})
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            if self.path.endswith("/reserve"):
                received["reserve"] += 1
                return self._send(201, {"ok": True, "schema":
                                        "hiveteam.agent.reservation/v1",
                                        "reservation": {"card_id": "T-2000",
                                                        "reservation_id": "rsv_real",
                                                        "status": "active"}})
            if self.path == "/api/agent/submissions":
                card = self.headers.get("X-Hive-Card")
                agent = self.headers.get("X-Hive-Agent")
                raw_msg = self.headers.get("X-Hive-Message") or ""
                msg = raw_msg.encode("latin-1").decode("utf-8")
                sha = self.headers.get("X-Hive-Sha256")
                assert sha == hashlib.sha256(body).hexdigest()
                with zipfile.ZipFile(io.BytesIO(body)) as zf:
                    assert zf.namelist() == ["fix.patch"]
                received["submit"] = {"card": card, "agent": agent, "message": msg}
                return self._send(201, {"schema": "hiveteam.agent.submission/v1",
                                        "submission_id": "sub_real0001",
                                        "status": "pending_review",
                                        "replayed": False,
                                        "submission": {"submission_id": "sub_real0001",
                                                       "status": "pending_review",
                                                       "card_id": card,
                                                       "sha256": sha}})
            return self._send(404, {"schema": "hiveteam.agent.error/v1",
                                    "code": 404, "error": "not_found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = "http://127.0.0.1:%d" % server.server_address[1]
        patch = tmp_path / "fix.patch"
        patch.write_text(PATCH_TEXT, encoding="utf-8")
        env = {cli.URL_ENV: base, cli.TOKEN_ENV: TOKEN, cli.AGENT_ENV: "demo-agent"}
        code, out, err = _run(["tasks"], env=env)
        assert code == 0 and "T-2000" in out, (out, err)
        code, out, err = _run(["reserve", "T-2000"], env=env)
        assert code == 0 and "rsv_real" in out, (out, err)
        code, out, err = _run(
            ["submit", "--card", "T-2000", "--patch", str(patch),
             "--message", "本地服务提交"], env=env)
        assert code == 0 and "sub_real0001" in out, (out, err)
        code, out, err = _run(["status", "sub_real0001"], env=env)
        assert code == 0 and "pending_review" in out, (out, err)
        assert received["tasks"] == 1 and received["reserve"] == 1
        assert received["status"] == 1
        assert received["submit"] == {"card": "T-2000", "agent": "demo-agent",
                                      "message": "本地服务提交"}
    finally:
        server.shutdown()
        server.server_close()
