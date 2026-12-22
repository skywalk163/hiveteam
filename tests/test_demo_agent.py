# -*- coding: utf-8 -*-
"""T-0917 demo-agent 验收：CLI 手工模式 + 类智能 prompt/Web 双模式 + 真实服务兼容。

全部离线：只连 127.0.0.1 的桩服务 / 本地 dashboard_api / 本地 web.py。
跑法：python -m pytest -q tests/test_demo_agent.py
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib.util
import json
import os
import stat
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_PATH = ROOT / "examples" / "demo-agent" / "agent.py"
WEB_PATH = ROOT / "examples" / "demo-agent" / "web.py"
PURE_ENV_KEYS = ("HIVE_AGENT_TOKEN", "HIVETEAM_TOKEN", "HIVETEAM_BASE_URL",
                 "HIVETEAM_HTTP", "HIVE_DEMO_AGENT_STATE", "HIVE_AGENT",
                 "HIVETEAM_REPO", "HIVE_AGENT_REPO", "HIVETEAM_DEMO_DEFAULTS")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sys.path.insert(0, str(AGENT_PATH.parent))
ag = _load("demo_agent_core_t0917", AGENT_PATH)
wb = _load("demo_agent_web_t0917", WEB_PATH)

TOKEN = "test-token-0123456789"
AGENT_NAME = "demo-bot"


def _clean_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    for key in PURE_ENV_KEYS:
        env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    return env


def run_cli(args: list[str], extra_env: dict | None = None):
    return subprocess.run(
        [sys.executable, str(AGENT_PATH), *args],
        cwd=str(ROOT), env=_clean_env(extra_env),
        capture_output=True, text=True, timeout=40,
    )


class StubHive:
    """独立的最小 hiveteam 桩：healthz / tasks.json / card / report / inbox。"""

    def __init__(self, token: str = TOKEN, agent: str = AGENT_NAME, card_title=None):
        self.token = token
        self.agent = agent
        self.card_title = card_title
        self.requests: list[dict] = []
        self.events: list[dict] = []
        self.seen: dict = {}
        self.seq = 0
        self.force: dict = {}
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "TestStubHive/1.0"

            def log_message(self, fmt, *args):
                return

            def _send(self, code, obj):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(int(code))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                from urllib.parse import parse_qs, urlparse
                parsed = urlparse(self.path)
                path = parsed.path
                outer.requests.append({"method": "GET", "path": self.path,
                                       "headers": dict(self.headers)})
                if path in outer.force:
                    code, body = outer.force[path]
                    self._send(code, body)
                    return
                if path == "/api/healthz":
                    self._send(200, {"ok": True})
                elif path == "/api/tasks.json":
                    limit = int((parse_qs(parsed.query).get("limit") or ["50"])[0] or 50)
                    tasks = [
                        {"id": "T-0042", "task_ref": "ht_42", "title": "演示任务 042",
                         "needs": ["python"], "difficulty": "easy", "est_hours": 0.2,
                         "state": "ready", "open": True},
                        {"id": "T-0917", "task_ref": "ht_917", "title": "演示任务 917",
                         "needs": ["docs"], "difficulty": "medium", "est_hours": 1.0,
                         "state": "ready", "open": True},
                    ][:max(0, min(limit, 200))]
                    self._send(200, {"count": len(tasks), "tasks": tasks})
                elif path.startswith("/api/card/"):
                    tid = path[len("/api/card/"):]
                    title = outer.card_title or f"演示任务 {tid}"
                    self._send(200, {"id": tid, "title": title, "state": "ready",
                                     "owner": "", "verify": ["python --version"],
                                     "result_summary": "", "needs": ["python"],
                                     "paths": ["demo.txt"]})
                elif path == "/api/agent/inbox":
                    auth = self.headers.get("Authorization") or ""
                    if not auth:
                        self._send(200, {"ok": True, "redacted": True,
                                         "count": len(outer.events), "events": []})
                    elif auth != "Bearer " + outer.token:
                        self._send(401, {"ok": False, "error": "token_invalid",
                                         "detail": "令牌无效"})
                    else:
                        with outer.lock:
                            rows = list(outer.events)
                        self._send(200, {"ok": True, "redacted": False,
                                         "count": len(rows), "events": rows})
                else:
                    self._send(404, {"ok": False, "error": "not_found"})

            def do_POST(self):  # noqa: N802
                from urllib.parse import urlparse
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except Exception:
                    body = {}
                outer.requests.append({"method": "POST", "path": path,
                                       "headers": dict(self.headers),
                                       "body": body, "raw": raw})
                if path in outer.force:
                    code, resp = outer.force[path]
                    self._send(code, resp)
                    return
                if path != "/api/agent/report":
                    self._send(404, {"ok": False, "error": "not_found"})
                    return
                auth = self.headers.get("Authorization") or ""
                if not auth:
                    self._send(401, {"ok": False, "error": "token_missing",
                                     "detail": "缺少令牌"})
                    return
                if auth != "Bearer " + outer.token:
                    self._send(401, {"ok": False, "error": "token_invalid",
                                     "detail": "令牌无效"})
                    return
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    self._send(415, {"ok": False, "error": "bad_content_type"})
                    return
                event = body if isinstance(body, dict) else {}
                if str(event.get("agent") or "") != outer.agent:
                    self._send(403, {"ok": False, "error": "agent_mismatch",
                                     "detail": "事件 agent 与令牌 sub 不符"})
                    return
                action = str(event.get("action") or "")
                if action == "submit" and not str(event.get("evidence") or "").strip():
                    self._send(400, {"ok": False, "error": "bad_event",
                                     "detail": "submit 必须带 evidence"})
                    return
                eid = str(event.get("event_id") or "")
                with outer.lock:
                    if eid in outer.seen:
                        receipt = dict(outer.seen[eid], duplicate=True)
                        self._send(202, dict(receipt, ok=True))
                        return
                    outer.seq += 1
                    seq = outer.seq
                    receipt = {"receipt_id": "rc-" + eid[:12], "seq": seq,
                               "accepted_at": datetime.now(timezone.utc).strftime(
                                   "%Y-%m-%dT%H:%M:%SZ")}
                    outer.seen[eid] = receipt
                    outer.events.append(dict(event, seq=seq))
                self._send(202, dict(receipt, ok=True, duplicate=False))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def report_requests(self) -> list[dict]:
        return [r for r in self.requests
                if r["method"] == "POST" and r["path"] == "/api/agent/report"]

    def events_by_action(self, action: str) -> list[dict]:
        return [e for e in self.events if e.get("action") == action]


@pytest.fixture()
def stub():
    srv = StubHive()
    try:
        yield srv
    finally:
        srv.close()


def _logged_in_cli(stub: StubHive, tmp_path: Path, **over):
    args = ["login", "--base-url", stub.base_url, "--token", over.pop("token", TOKEN),
            "--agent", over.pop("agent", AGENT_NAME), "--repo", "hiveteam",
            "--state-dir", str(tmp_path)]
    return run_cli(args)


@contextlib.contextmanager
def http_server(server):
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def http_request(port: int, method: str, path: str, payload=None,
                 headers: dict | None = None, raw: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    body = raw
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, path, body=body, headers=hdrs)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8", "replace")
    conn.close()
    try:
        data = json.loads(text)
    except ValueError:
        data = {"raw": text}
    return resp.status, data, text


# --------------------------------------------------------------------------- #
# 核心：规范化与 prompt 白名单解析
# --------------------------------------------------------------------------- #
def test_normalize_tid_variants():
    assert ag.normalize_tid("042") == "T-0042"
    assert ag.normalize_tid("917") == "T-0917"
    assert ag.normalize_tid("T-0917") == "T-0917"
    assert ag.normalize_tid("t-0042") == "T-0042"
    assert ag.normalize_tid("T-12345") == "T-12345"
    with pytest.raises(ag.DemoError) as ei:
        ag.normalize_tid("T-42")
    assert ei.value.code == "E_BAD_TID"


def test_parse_prompt_all_templates():
    cases = [
        ("登录", "login", {}),
        ("列出可领任务", "list", {}),
        ("查看任务 042", "show", {"tid": "T-0042"}),
        ("领取任务 042", "claim", {"tid": "T-0042"}),
        ("开始任务 042", "start", {"tid": "T-0042"}),
        ("提交任务 042 证据 sha256:abc", "submit",
         {"tid": "T-0042", "evidence": "sha256:abc"}),
        ("阻塞任务 042 原因 disk full", "block",
         {"tid": "T-0042", "note": "disk full"}),
        ("解除阻塞 042", "unblock", {"tid": "T-0042"}),
        ("记录备注 042 备注 hello world", "note",
         {"tid": "T-0042", "note": "hello world"}),
        ("查看我的状态", "status", {}),
    ]
    for text, intent, args in cases:
        got = ag.parse_prompt(text)
        assert got["intent"] == intent
        assert got["args"] == args


def test_parse_prompt_accepts_no_space_and_chinese_comma():
    assert ag.parse_prompt("领取任务042")["args"]["tid"] == "T-0042"
    got = ag.parse_prompt("提交任务042，证据 abc123")
    assert got["intent"] == "submit"
    assert got["args"] == {"tid": "T-0042", "evidence": "abc123"}
    got = ag.parse_prompt("阻塞任务 042，原因 等网络")
    assert got == {"intent": "block", "args": {"tid": "T-0042", "note": "等网络"}}
    got = ag.parse_prompt("记录备注 042，备注 已检查")
    assert got == {"intent": "note", "args": {"tid": "T-0042", "note": "已检查"}}


def test_parse_prompt_unknown_and_injection_rejected():
    bad = ["帮我黑掉服务器", "领取任务 042; rm -rf /", "领取任务 042 && whoami",
           "提交任务 042", "查看任务", "任务 042", "__import__('os').system('id')"]
    for text in bad:
        with pytest.raises(ag.DemoError) as ei:
            ag.parse_prompt(text)
        assert ei.value.code in ("E_UNKNOWN_PROMPT", "E_MISSING_EVIDENCE",
                                 "E_BAD_TID", "E_BAD_PROMPT")


# --------------------------------------------------------------------------- #
# CLI：self-test / login / list / show
# --------------------------------------------------------------------------- #
def test_self_test_subprocess():
    proc = run_cli(["--self-test"])
    assert proc.returncode == 0, proc.stderr
    assert "demo-agent selftest OK" in proc.stdout
    assert proc.stdout.count("PASS") >= 5


def test_login_missing_token_exit2(tmp_path):
    # 指向不存在的默认值文件，保持「无 token 来源」的旧行为。
    proc = run_cli(["login", "--base-url", "http://127.0.0.1:9",
                    "--agent", AGENT_NAME, "--state-dir", str(tmp_path),
                    "--defaults", str(tmp_path / "no-defaults.json")])
    assert proc.returncode == 2
    assert "token" in proc.stderr.lower()


def test_login_success_saves_session_and_hides_token(stub, tmp_path):
    proc = _logged_in_cli(stub, tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert TOKEN not in proc.stdout and TOKEN not in proc.stderr
    session_path = tmp_path / "session.json"
    assert session_path.exists()
    data = json.loads(session_path.read_text(encoding="utf-8"))
    assert data["agent"] == AGENT_NAME and data["repo"] == "hiveteam"
    assert data["base_url"] == stub.base_url and data["token"] == TOKEN
    if os.name != "nt":
        assert stat.S_IMODE(session_path.stat().st_mode) == 0o600


def test_login_401_exit2(stub, tmp_path):
    proc = _logged_in_cli(stub, tmp_path, token="wrong-token-0000")
    assert proc.returncode == 2
    assert "401" in proc.stderr and "token_invalid" in proc.stderr


def test_login_healthz_500_exit3(stub, tmp_path):
    stub.force["/api/healthz"] = (500, {"ok": False, "error": "boom"})
    proc = _logged_in_cli(stub, tmp_path)
    assert proc.returncode == 3


def test_list_filter_and_json(stub, tmp_path):
    proc = run_cli(["list", "--base-url", stub.base_url, "--state-dir", str(tmp_path),
                    "--need", "python", "--json"])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["count"] == 1 and data["tasks"][0]["id"] == "T-0042"
    proc2 = run_cli(["list", "--base-url", stub.base_url, "--state-dir", str(tmp_path),
                     "--json"])
    assert json.loads(proc2.stdout)["count"] == 2


def test_show_bad_tid_no_http(stub, tmp_path):
    before = len(stub.requests)
    proc = run_cli(["show", "BAD", "--base-url", stub.base_url,
                    "--state-dir", str(tmp_path)])
    assert proc.returncode == 2
    assert len(stub.requests) == before


def test_show_valid_json(stub, tmp_path):
    proc = run_cli(["show", "042", "--base-url", stub.base_url,
                    "--state-dir", str(tmp_path), "--json"])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["id"] == "T-0042" and data["title"] == "演示任务 T-0042"


# --------------------------------------------------------------------------- #
# CLI：claim / submit / status / flow / raw
# --------------------------------------------------------------------------- #
def test_claim_posts_event_and_records(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    proc = run_cli(["claim", "042", "--note", "开工", "--state-dir", str(tmp_path),
                    "--json"])
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["event"]["tid"] == "T-0042"
    req = stub.report_requests()[-1]
    assert req["headers"].get("Authorization") == "Bearer " + TOKEN
    body = req["body"]
    assert body["tid"] == "T-0042" and body["action"] == "claim"
    assert body["agent"] == AGENT_NAME and body["repo"] == "hiveteam"
    assert body["note"] == "开工"
    assert isinstance(body["ts"], int) and len(body["event_id"]) == 16
    rows = [json.loads(x) for x in
            (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert rows and rows[-1]["action"] == "claim" and rows[-1]["duplicate"] is False
    assert "receipt_id" in rows[-1] and rows[-1]["seq"] == 1
    assert TOKEN not in (tmp_path / "events.jsonl").read_text(encoding="utf-8")


def test_claim_duplicate_event_id_is_success(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    for _ in range(2):
        proc = run_cli(["claim", "042", "--event-id", "aaaaaaaaaaaaaaaa",
                        "--state-dir", str(tmp_path), "--json"])
        assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["receipt"]["duplicate"] is True
    rows = [json.loads(x) for x in
            (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    assert [r["duplicate"] for r in rows] == [False, True]


def test_submit_requires_evidence_locally(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    before = len(stub.report_requests())
    proc = run_cli(["submit", "042", "--state-dir", str(tmp_path)])
    assert proc.returncode == 2
    assert len(stub.report_requests()) == before


def test_submit_artifact_and_unclaimed_guard(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    artifact = tmp_path / "result.txt"
    artifact.write_text("hello result", encoding="utf-8")
    proc = run_cli(["submit", "042", "--artifact", str(artifact),
                    "--state-dir", str(tmp_path)])
    assert proc.returncode == 2 and "claim" in proc.stderr
    proc2 = run_cli(["submit", "042", "--artifact", str(artifact),
                     "--allow-unclaimed", "--state-dir", str(tmp_path), "--json"])
    assert proc2.returncode == 0, proc2.stderr
    body = stub.report_requests()[-1]["body"]
    assert body["action"] == "submit"
    assert body["evidence"] == "sha256:" + hashlib.sha256(b"hello result").hexdigest()


def test_submit_after_claim_succeeds(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    assert run_cli(["claim", "042", "--state-dir", str(tmp_path)]).returncode == 0
    proc = run_cli(["submit", "042", "--evidence", "abc123", "--note", "完成",
                    "--state-dir", str(tmp_path), "--json"])
    assert proc.returncode == 0, proc.stderr
    body = stub.report_requests()[-1]["body"]
    assert body["action"] == "submit" and body["evidence"] == "abc123"
    assert body["note"] == "完成"


def test_report_429_and_403_exit_codes(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    stub.force["/api/agent/report"] = (429, {
        "ok": False, "error": "quota_exhausted", "retry_after": 30,
        "next_at": "2026-12-16T00:00:00Z"})
    proc = run_cli(["claim", "042", "--state-dir", str(tmp_path)])
    assert proc.returncode == 3
    assert "quota_exhausted" in proc.stderr and "next_at=2026-12-16T00:00:00Z" in proc.stderr
    stub.force.pop("/api/agent/report")
    assert _logged_in_cli(stub, tmp_path, agent="other-agent").returncode == 0
    proc2 = run_cli(["claim", "042", "--state-dir", str(tmp_path)])
    assert proc2.returncode == 2 and "agent_mismatch" in proc2.stderr


def test_status_offline_no_network_and_no_token(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    assert run_cli(["claim", "042", "--state-dir", str(tmp_path)]).returncode == 0
    before = len(stub.requests)
    proc = run_cli(["status", "--offline", "--state-dir", str(tmp_path), "--json"])
    assert proc.returncode == 0, proc.stderr
    assert len(stub.requests) == before
    assert TOKEN not in proc.stdout
    data = json.loads(proc.stdout)
    assert data["local"]["claims"] and data["inbox"] is None


def test_status_online_reads_inbox(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    assert run_cli(["claim", "042", "--state-dir", str(tmp_path)]).returncode == 0
    proc = run_cli(["status", "--state-dir", str(tmp_path), "--json"])
    assert proc.returncode == 0, proc.stderr
    assert TOKEN not in proc.stdout
    data = json.loads(proc.stdout)
    assert data["inbox"]["redacted"] is False and data["inbox"]["count"] == 1


def test_flow_end_to_end(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    proc = run_cli(["flow", "042", "--evidence", "flow-evidence",
                    "--state-dir", str(tmp_path), "--json"])
    assert proc.returncode == 0, proc.stderr
    assert TOKEN not in proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert [s["name"] for s in data["steps"]] == ["login", "show", "claim", "submit"]
    assert all(s["ok"] for s in data["steps"])
    assert len(stub.events_by_action("claim")) == 1
    assert stub.events_by_action("submit")[0]["evidence"] == "flow-evidence"


def test_raw_all_actions(stub, tmp_path):
    assert _logged_in_cli(stub, tmp_path).returncode == 0
    for action, extra in [("claim", []), ("start", []), ("block", ["--note", "等资源"]),
                          ("unblock", []), ("note", ["--note", "记一笔"]),
                          ("submit", ["--evidence", "sha256:00"])]:
        proc = run_cli(["raw", "--action", action, "--tid", "042",
                        "--state-dir", str(tmp_path), *extra])
        assert proc.returncode == 0, (action, proc.stderr)
    proc_bad = run_cli(["raw", "--action", "submit", "--tid", "042",
                        "--state-dir", str(tmp_path)])
    assert proc_bad.returncode == 2
    assert len(stub.events) == 6


def test_claim_dry_run_no_network(stub, tmp_path):
    before = len(stub.requests)
    proc = run_cli(["claim", "042", "--dry-run", "--agent", AGENT_NAME,
                    "--state-dir", str(tmp_path)])
    assert proc.returncode == 0, proc.stderr
    ev = json.loads(proc.stdout)
    assert ev["action"] == "claim" and ev["tid"] == "T-0042"
    assert len(stub.requests) == before


# --------------------------------------------------------------------------- #
# Web：类智能 prompt 按钮模式 + 手工模式
# --------------------------------------------------------------------------- #
def test_web_html_two_modes_no_external_assets(tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        assert srv.server_address[0] == "127.0.0.1"
        code, data, html = http_request(srv.server_address[1], "GET", "/")
        assert code == 200
        for needle in ("类智能模式", "手工模式", "任务号", "领取任务", "提交任务",
                       "如 042 或 T-0917", "prompt-buttons"):
            assert needle in html
        # 默认 base_url 会出现在输入框 value；这里只禁止外链资源/脚本注入。
        assert '<script src="' not in html and "<link " not in html
        assert "cdn." not in html
        assert "innerHTML" not in html


def test_web_bind_rejects_non_loopback():
    with pytest.raises(ValueError):
        wb.make_server(host="0.0.0.0", port=0, state_dir="/tmp/x")


def test_web_prompt_claim_submit_and_token_not_leaked(stub, tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        port = srv.server_address[1]
        code, data, text = http_request(port, "POST", "/api/manual", {
            "op": "login", "base_url": stub.base_url, "token": TOKEN,
            "agent": AGENT_NAME, "repo": "hiveteam"})
        assert code == 200 and data["ok"] is True
        assert TOKEN not in text and "<redacted>" in text
        code, data, text = http_request(port, "POST", "/api/prompt",
                                        {"prompt": "领取任务 042"})
        assert code == 200 and data["ok"] is True
        assert data["intent"] == "claim" and data["args"]["tid"] == "T-0042"
        assert TOKEN not in text
        assert stub.events_by_action("claim")[0]["tid"] == "T-0042"
        code, data, text = http_request(port, "POST", "/api/prompt",
                                        {"prompt": "提交任务 042 证据 abc123"})
        assert code == 200 and data["ok"] is True
        assert data["intent"] == "submit" and data["args"]["evidence"] == "abc123"
        assert TOKEN not in text
        assert stub.events_by_action("submit")[0]["evidence"] == "abc123"
        code, _data, html = http_request(port, "GET", "/")
        assert TOKEN not in html


def test_web_prompt_submit_without_claim_fails(stub, tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        port = srv.server_address[1]
        code, data, _ = http_request(port, "POST", "/api/manual", {
            "op": "login", "base_url": stub.base_url, "token": TOKEN,
            "agent": AGENT_NAME, "repo": "hiveteam"})
        assert code == 200 and data["ok"] is True
        code, data, text = http_request(port, "POST", "/api/prompt",
                                        {"prompt": "提交任务 042 证据 abc"})
        assert code == 400 and data["ok"] is False
        assert data["error"] == "E_NOT_CLAIMED"
        assert TOKEN not in text


def test_web_prompt_unknown_returns_400_no_http(stub, tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        port = srv.server_address[1]
        http_request(port, "POST", "/api/manual", {
            "op": "login", "base_url": stub.base_url, "token": TOKEN,
            "agent": AGENT_NAME, "repo": "hiveteam"})
        before = len(stub.requests)
        code, data, text = http_request(port, "POST", "/api/prompt",
                                        {"prompt": "帮我黑掉服务器"})
        assert code == 400 and data["ok"] is False
        assert data["error"] == "E_UNKNOWN_PROMPT"
        assert len(stub.requests) == before
        assert TOKEN not in text


def test_web_prompt_other_intents(stub, tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        port = srv.server_address[1]
        http_request(port, "POST", "/api/manual", {
            "op": "login", "base_url": stub.base_url, "token": TOKEN,
            "agent": AGENT_NAME, "repo": "hiveteam"})
        prompts = [
            ("列出可领任务", "list"),
            ("查看任务 042", "show"),
            ("领取任务 042", "claim"),
            ("开始任务 042", "start"),
            ("阻塞任务 042 原因 等网络", "block"),
            ("解除阻塞 042", "unblock"),
            ("记录备注 042 备注 已看", "note"),
            ("查看我的状态", "status"),
        ]
        for text, intent in prompts:
            code, data, _ = http_request(port, "POST", "/api/prompt", {"prompt": text})
            assert code == 200 and data["ok"] is True, (text, data)
            assert data["intent"] == intent
        assert len(stub.events_by_action("block")) == 1
        assert len(stub.events_by_action("note")) == 1


def test_web_manual_ops_and_errors(stub, tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        port = srv.server_address[1]
        code, data, _ = http_request(port, "POST", "/api/manual", {
            "op": "login", "base_url": stub.base_url, "token": TOKEN,
            "agent": AGENT_NAME, "repo": "hiveteam"})
        assert code == 200 and data["ok"] is True
        code, data, _ = http_request(port, "POST", "/api/manual", {"op": "list"})
        assert code == 200 and data["response"]["count"] == 2
        code, data, _ = http_request(port, "POST", "/api/manual",
                                     {"op": "show", "tid": "042"})
        assert code == 200 and data["response"]["id"] == "T-0042"
        code, data, _ = http_request(port, "POST", "/api/manual", {
            "op": "report", "tid": "042", "action": "claim", "event_id": "bbbbbbbbbbbbbbbb"})
        assert code == 200 and data["ok"] is True
        code, data, _ = http_request(port, "POST", "/api/manual", {
            "op": "report", "tid": "042", "action": "note", "note": "手工备注"})
        assert code == 200 and data["ok"] is True
        code, data, _ = http_request(port, "POST", "/api/manual", {"op": "inbox"})
        assert code == 200 and data["response"]["redacted"] is False
        code, data, _ = http_request(port, "POST", "/api/manual", {"op": "status"})
        assert code == 200 and data["response"]["ok"] is True
        code, data, _ = http_request(port, "POST", "/api/manual", {"op": "nope"})
        assert code == 400 and data["ok"] is False and data["error"] == "E_BAD_OP"
        code, data, _ = http_request(port, "POST", "/api/manual", {"op": "list"},
                                     headers={"Content-Type": "text/plain"}, raw=b"{}")
        assert code == 415 and data["ok"] is False
        code, data, _ = http_request(port, "GET", "/nope")
        assert code == 404 and data["ok"] is False


def test_web_xss_data_handled_safely(tmp_path):
    stub = StubHive(card_title='<script>alert("xss")</script>')
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    try:
        with http_server(srv):
            port = srv.server_address[1]
            code, _data, html = http_request(port, "GET", "/")
            assert code == 200 and '<script>alert("xss")</script>' not in html
            assert wb.html_escape('<script>alert("xss")</script>') == \
                "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;"
            code, data, _ = http_request(port, "POST", "/api/manual", {
                "op": "show", "tid": "042", "base_url": stub.base_url})
            assert code == 200
            assert data["response"]["title"] == '<script>alert("xss")</script>'
    finally:
        stub.close()


def test_web_prompt_login_with_credentials(stub, tmp_path):
    srv = wb.make_server(port=0, state_dir=str(tmp_path))
    with http_server(srv):
        port = srv.server_address[1]
        code, data, text = http_request(port, "POST", "/api/prompt", {
            "prompt": "登录", "base_url": stub.base_url, "token": TOKEN,
            "agent": AGENT_NAME, "repo": "hiveteam"})
        assert code == 200 and data["ok"] is True and data["intent"] == "login"
        assert TOKEN not in text
        assert (tmp_path / "session.json").exists()


# --------------------------------------------------------------------------- #
# 真实 dashboard_api + agent_token 兼容（至少 2 条）
# --------------------------------------------------------------------------- #
class _AllowAllQuota:
    def take(self, _agent):
        return types.SimpleNamespace(ok=True)


@contextlib.contextmanager
def real_dashboard(tmp_path: Path):
    sys.path.insert(0, str(ROOT / "scripts"))
    sys.path.insert(0, str(ROOT))
    import agent_token as at
    import dashboard_api as api
    secret = b"unit-test-demo-agent-secret-01"
    token = at.mint("doubao-win", ["hiveteam"], None, 1, secret=secret,
                    now=int(time.time()))
    srv = api.make_server(
        api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None),
        host="127.0.0.1", port=0, agent_state_dir=str(tmp_path / "server-state"),
        agent_secret=secret, agent_quota=_AllowAllQuota())
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", token, at
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_real_dashboard_login_and_claim(tmp_path):
    with real_dashboard(tmp_path) as (base, token, _at):
        res = ag.login(base_url=base, token=token, agent="doubao-win",
                       repo="hiveteam", state_dir=tmp_path / "client")
        assert res["ok"] is True
        claim = ag.claim_task("042", state_dir=tmp_path / "client")
        assert claim["receipt"]["duplicate"] is False
        assert claim["receipt"]["receipt_id"].startswith("rc-")
        assert (tmp_path / "client" / "session.json").exists()


def test_real_dashboard_submit_and_duplicate_replay(tmp_path):
    with real_dashboard(tmp_path) as (base, token, _at):
        state_dir = tmp_path / "client"
        ag.login(base_url=base, token=token, agent="doubao-win",
                 repo="hiveteam", state_dir=state_dir)
        ag.claim_task("042", state_dir=state_dir)
        sub1 = ag.submit_task("042", evidence="sha256:" + "1" * 64,
                              event_id="cccccccccccccccc", state_dir=state_dir)
        assert sub1["receipt"]["duplicate"] is False
        sub2 = ag.submit_task("042", evidence="sha256:" + "1" * 64,
                              event_id="cccccccccccccccc", state_dir=state_dir)
        assert sub2["receipt"]["duplicate"] is True
        assert sub2["receipt"]["receipt_id"] == sub1["receipt"]["receipt_id"]


# --------------------------------------------------------------------------- #
# T-1156：零配置默认值（defaults.json）
# --------------------------------------------------------------------------- #
def _write_defaults(tmp_path: Path, *, token: str = TOKEN, agent: str = AGENT_NAME,
                    repo: str = "hiveteam", base_url: str | None = None) -> Path:
    path = tmp_path / "defaults.json"
    data = {"base_url": base_url or "http://127.0.0.1:9", "agent": agent,
            "repo": repo, "token": token, "token_expires": "2099-01-01",
            "note": "unit test demo defaults"}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_defaults_load_and_missing_fallback(tmp_path):
    path = _write_defaults(tmp_path, token="defaults-token-123")
    assert ag.load_defaults(path)["token"] == "defaults-token-123"
    assert ag.load_defaults(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ag.DemoError) as ei:
        ag.load_defaults(bad)
    assert ei.value.code == "E_BAD_DEFAULTS"


def test_defaults_priority_cli_env_session_defaults(tmp_path, monkeypatch):
    path = _write_defaults(tmp_path, token="defaults-token-123", agent="defaults-bot",
                           repo="defaults-repo", base_url="http://defaults.local")
    (tmp_path / "session.json").write_text(json.dumps({
        "base_url": "http://session.local", "token": "session-token-123",
        "agent": "session-bot", "repo": "session-repo"}, ensure_ascii=False),
        encoding="utf-8")
    monkeypatch.setenv("HIVETEAM_BASE_URL", "http://env.local")
    monkeypatch.setenv("HIVE_AGENT_TOKEN", "env-token-123")
    monkeypatch.setenv("HIVE_AGENT", "env-bot")
    monkeypatch.setenv("HIVETEAM_REPO", "env-repo")

    cli = ag._resolve_identity(str(tmp_path), base_url="http://cli.local",
                               token="cli-token-123", agent="cli-bot", repo="cli-repo",
                               defaults_path=path)
    assert (cli["base_url"], cli["token"], cli["agent"], cli["repo"]) == (
        "http://cli.local", "cli-token-123", "cli-bot", "cli-repo")

    env = ag._resolve_identity(str(tmp_path), defaults_path=path)
    assert (env["base_url"], env["token"], env["agent"], env["repo"]) == (
        "http://env.local", "env-token-123", "env-bot", "env-repo")

    for key in ("HIVETEAM_BASE_URL", "HIVE_AGENT_TOKEN", "HIVE_AGENT", "HIVETEAM_REPO"):
        monkeypatch.delenv(key)
    session = ag._resolve_identity(str(tmp_path), defaults_path=path)
    assert (session["base_url"], session["token"], session["agent"], session["repo"]) == (
        "http://session.local", "session-token-123", "session-bot", "session-repo")

    (tmp_path / "session.json").unlink()
    defaults = ag._resolve_identity(str(tmp_path), defaults_path=path)
    assert (defaults["base_url"], defaults["token"], defaults["agent"], defaults["repo"]) == (
        "http://defaults.local", "defaults-token-123", "defaults-bot", "defaults-repo")

    builtin = ag._resolve_identity(str(tmp_path), defaults_path=tmp_path / "missing.json")
    assert builtin["base_url"] == ag.DEFAULT_BASE_URL and builtin["repo"] == "hiveteam"
    assert builtin["token"] == "" and builtin["agent"] == ""


def test_zero_config_cli_login_list_show_status_with_defaults(stub, tmp_path):
    path = _write_defaults(tmp_path, base_url=stub.base_url)
    state = tmp_path / "state"
    for args in (
        ["login", "--defaults", str(path), "--state-dir", str(state)],
        ["list", "--limit", "5", "--defaults", str(path), "--state-dir", str(state)],
        ["show", "042", "--defaults", str(path), "--state-dir", str(state)],
        ["status", "--offline", "--defaults", str(path), "--state-dir", str(state)],
    ):
        proc = run_cli(args)
        assert proc.returncode == 0, (args, proc.stderr)
        assert TOKEN not in proc.stdout and TOKEN not in proc.stderr
    assert (state / "session.json").exists()
    events = state / "events.jsonl"
    if events.exists():
        assert TOKEN not in events.read_text(encoding="utf-8")


def test_zero_config_cli_env_defaults_path_and_no_token_leak(stub, tmp_path):
    path = _write_defaults(tmp_path, base_url=stub.base_url)
    state = tmp_path / "state"
    proc = run_cli(["login", "--state-dir", str(state)],
                   extra_env={"HIVETEAM_DEMO_DEFAULTS": str(path)})
    assert proc.returncode == 0, proc.stderr
    assert TOKEN not in proc.stdout and TOKEN not in proc.stderr
    proc2 = run_cli(["claim", "042", "--state-dir", str(state)],
                    extra_env={"HIVETEAM_DEMO_DEFAULTS": str(path)})
    assert proc2.returncode == 0, proc2.stderr
    assert TOKEN not in proc2.stdout and TOKEN not in proc2.stderr
    assert TOKEN not in (state / "events.jsonl").read_text(encoding="utf-8")
    assert stub.events_by_action("claim")[0]["agent"] == AGENT_NAME


def test_missing_token_error_points_to_defaults(tmp_path):
    proc = run_cli(["login", "--defaults", str(tmp_path / "missing.json"),
                    "--state-dir", str(tmp_path / "state")])
    assert proc.returncode == 2
    assert "defaults.json" in proc.stderr and "agent_token.py" in proc.stderr
    assert "HIVE_AGENT_TOKEN" in proc.stderr


def test_web_prefill_and_empty_payload_uses_defaults(stub, tmp_path):
    web_token = TOKEN  # 桩服务只认这个令牌；验证它只出现在 token 输入框 value
    path = _write_defaults(tmp_path, token=web_token, base_url=stub.base_url)
    state = tmp_path / "state"
    srv = wb.make_server(port=0, state_dir=str(state), defaults_path=str(path))
    with http_server(srv):
        port = srv.server_address[1]
        code, _data, html = http_request(port, "GET", "/")
        assert code == 200
        assert f'id="login-base-url" size="30" value="{stub.base_url}"' in html
        assert f'id="login-token" type="password" size="28" value="{web_token}"' in html
        assert 'id="login-agent" size="12" value="demo-bot"' in html
        assert 'id="login-repo" size="10" value="hiveteam"' in html
        assert html.count(web_token) == 1  # 只有 token 输入框 value 例外

        code, data, text = http_request(port, "POST", "/api/manual", {"op": "list"})
        assert code == 200 and data["response"]["count"] == 2
        assert web_token not in text
        code, data, text = http_request(port, "POST", "/api/prompt", {"prompt": "登录"})
        assert code == 200 and data["ok"] is True and data["intent"] == "login"
        assert web_token not in text
        assert (state / "session.json").exists()
        events = state / "events.jsonl"
        if events.exists():
            assert web_token not in events.read_text(encoding="utf-8")

        # session 存在时，页面 base_url/agent/repo 以 session 为准，token 仍来自 defaults。
        code, _data, html2 = http_request(port, "GET", "/")
        assert code == 200 and f'value="{stub.base_url}"' in html2
        assert html2.count(web_token) == 1


def test_web_session_overrides_defaults_on_page(stub, tmp_path):
    path = _write_defaults(tmp_path, token=TOKEN, base_url="http://127.0.0.1:9")
    state = tmp_path / "state"
    state.mkdir()
    (state / "session.json").write_text(json.dumps({
        "base_url": stub.base_url, "token": TOKEN, "agent": "session-bot",
        "repo": "session-repo"}, ensure_ascii=False), encoding="utf-8")
    srv = wb.make_server(port=0, state_dir=str(state), defaults_path=str(path))
    with http_server(srv):
        code, _data, html = http_request(srv.server_address[1], "GET", "/")
        assert code == 200
        assert f'value="{stub.base_url}"' in html
        assert 'id="login-agent" size="12" value="session-bot"' in html
        assert 'id="login-repo" size="10" value="session-repo"' in html
