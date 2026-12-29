# -*- coding: utf-8 -*-
"""T-1428 验收：business_notify.py send webhook 发送桩（本地回环 stub，不真实外发，默认 dry-run）。"""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_notify as bn  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_notify.py"


class _StubHandler(http.server.BaseHTTPRequestHandler):
    received = []
    status_code = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = None
        type(self).received.append({
            "path": self.path,
            "content_type": self.headers.get("Content-Type", ""),
            "payload": payload,
        })
        code = type(self).status_code
        body = b'{"ok":true}' if 200 <= code < 300 else b'{"ok":false}'
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture()
def stub():
    _StubHandler.received = []
    _StubHandler.status_code = 200
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/hook"
    yield {"url": url, "port": srv.server_address[1]}
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _free_closed_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _entry(eid="ob_1", **extra):
    rec = {
        "id": eid,
        "subscription_id": "sub_" + eid,
        "series": "alpha",
        "week": "2026-W52",
        "channel": "webhook",
        "target": "",
        "created_at": "2026-12-28T09:00:00+08:00",
        "markdown": "【alpha 业务进展 · 2026-W52】\n\n正文",
        "status": "draft",
        "attempts": 0,
    }
    rec.update(extra)
    return rec


def _write_rows(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _read_rows(path: Path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _run_cli(env_map, *args):
    env = dict(os.environ)
    env.update(env_map)
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


def _base_env(tmp_path):
    return {
        "HIVE_BUSINESS_SUBSCRIPTIONS": str(tmp_path / "subs.json"),
        "HIVE_BUSINESS_OUTBOX": str(tmp_path / "outbox.jsonl"),
    }


# ---------------- send_webhook 适配器 ----------------
def test_send_webhook_posts_exact_payload_and_timeout(stub):
    payload = {"series": "alpha", "week": "2026-W52", "markdown": "正文"}
    res = bn.send_webhook(stub["url"], payload, 2)
    assert res == {"ok": True, "status": 200, "error": ""}
    assert len(_StubHandler.received) == 1
    got = _StubHandler.received[0]
    assert got["path"] == "/hook"
    assert "application/json" in got["content_type"]
    assert got["payload"] == payload
    assert set(got["payload"]) == {"series", "week", "markdown"}


def test_send_webhook_http_error_and_bad_url(stub):
    _StubHandler.status_code = 500
    res = bn.send_webhook(stub["url"], {"series": "alpha"}, 2)
    assert res["ok"] is False and res["status"] == 500
    assert "500" in res["error"]

    for url in ("file:///etc/passwd", "ftp://example.com/x", "not-a-url", "", None):
        r = bn.send_webhook(url, {"series": "alpha"}, 2)
        assert r["ok"] is False and r["error"] == "bad_url"


def test_send_webhook_unreachable_never_raises():
    port = _free_closed_port()
    res = bn.send_webhook(f"http://127.0.0.1:{port}/hook", {"series": "alpha"}, 1)
    assert res["ok"] is False and res["status"] is None
    assert res["error"]


def test_send_webhook_monkeypatchable():
    calls = []

    def fake(url, payload, timeout):
        calls.append((url, payload, timeout))
        return {"ok": True, "status": 200, "error": ""}

    old = bn.send_webhook
    try:
        bn.send_webhook = fake
        res = bn.send_outbox(outbox_path=str(Path("/tmp") / "unused-T1428.jsonl"))
        assert res["attempted"] == 0 and len(calls) == 0
    finally:
        bn.send_webhook = old


# ---------------- CLI send ----------------
def test_cli_send_success_writes_sent_ok_and_exit_0(tmp_path, stub):
    env = _base_env(tmp_path)
    outbox = Path(env["HIVE_BUSINESS_OUTBOX"])
    _write_rows(outbox, [
        _entry("ob_ok", target=stub["url"], markdown="# alpha 周报"),
        _entry("ob_dry", channel="dry-run", target="https://never.example/x"),
    ])
    proc = _run_cli(env, "send", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    assert out["schema"] == "hiveteam.business-notify-send/v1"
    assert out["attempted"] == 1 and out["sent_ok"] == 1 and out["sent_fail"] == 0
    assert out["skipped_dry_run"] == 1

    rows = {r["id"]: r for r in _read_rows(outbox)}
    ok = rows["ob_ok"]
    assert ok["status"] == "sent_ok"
    assert ok["attempts"] == 1
    assert ok["sent_at"]
    assert "last_error" not in ok
    # dry-run 条目不动
    assert rows["ob_dry"]["status"] == "draft" and rows["ob_dry"]["attempts"] == 0
    # stub 只收到 webhook 条目的请求，且请求体仅含三字段
    assert len(_StubHandler.received) == 1
    payload = _StubHandler.received[0]["payload"]
    assert payload == {"series": "alpha", "week": "2026-W52", "markdown": "# alpha 周报"}
    assert "token" not in json.dumps(payload).lower()


def test_cli_send_http_500_marks_sent_fail_exit_1(tmp_path, stub):
    _StubHandler.status_code = 500
    env = _base_env(tmp_path)
    outbox = Path(env["HIVE_BUSINESS_OUTBOX"])
    _write_rows(outbox, [_entry("ob_500", target=stub["url"])])
    proc = _run_cli(env, "send", "--json")
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["attempted"] == 1 and out["sent_fail"] == 1 and out["sent_ok"] == 0
    row = _read_rows(outbox)[0]
    assert row["status"] == "sent_fail"
    assert row["attempts"] == 1
    assert "500" in row["last_error"]
    assert "sent_at" not in row


def test_cli_send_unreachable_marks_sent_fail_exit_1(tmp_path):
    env = _base_env(tmp_path)
    outbox = Path(env["HIVE_BUSINESS_OUTBOX"])
    port = _free_closed_port()
    _write_rows(outbox, [_entry("ob_dead", target=f"http://127.0.0.1:{port}/hook")])
    proc = _run_cli(env, "send", "--timeout", "1", "--json")
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["sent_fail"] == 1
    row = _read_rows(outbox)[0]
    assert row["status"] == "sent_fail" and row["attempts"] == 1
    assert row["last_error"]


def test_cli_send_dry_run_never_sends_and_exit_0(tmp_path, stub):
    env = _base_env(tmp_path)
    outbox = Path(env["HIVE_BUSINESS_OUTBOX"])
    _write_rows(outbox, [_entry("ob_dry", channel="dry-run", target=stub["url"])])
    proc = _run_cli(env, "send", "--json")
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["attempted"] == 0 and out["skipped_dry_run"] == 1
    assert _StubHandler.received == []
    row = _read_rows(outbox)[0]
    assert row["status"] == "draft" and row["attempts"] == 0


def test_cli_send_repeat_does_not_resend_sent_ok(tmp_path, stub):
    env = _base_env(tmp_path)
    outbox = Path(env["HIVE_BUSINESS_OUTBOX"])
    _write_rows(outbox, [_entry("ob_ok", target=stub["url"])])
    p1 = _run_cli(env, "send", "--json")
    assert p1.returncode == 0 and len(_StubHandler.received) == 1
    p2 = _run_cli(env, "send", "--json")
    assert p2.returncode == 0
    out2 = json.loads(p2.stdout)
    assert out2["attempted"] == 0 and out2["skipped_sent"] == 1
    assert len(_StubHandler.received) == 1
    row = _read_rows(outbox)[0]
    assert row["status"] == "sent_ok" and row["attempts"] == 1


def test_cli_send_retries_sent_fail_and_filters(tmp_path, stub):
    env = _base_env(tmp_path)
    outbox = Path(env["HIVE_BUSINESS_OUTBOX"])
    _write_rows(outbox, [
        _entry("ob_a", target=stub["url"], week="2026-W52", subscription_id="sub_A"),
        _entry("ob_b", target=stub["url"], week="2026-W53", subscription_id="sub_B"),
        _entry("ob_fail", target=stub["url"], week="2026-W52", subscription_id="sub_A",
               status="sent_fail", attempts=1, last_error="HTTP 503"),
    ])
    # --week 过滤：只发 W52 的 A（draft + 可重试的 sent_fail）
    p = _run_cli(env, "send", "--week", "2026-W52", "--subscription", "sub_A", "--json")
    assert p.returncode == 0, p.stdout
    out = json.loads(p.stdout)
    assert out["attempted"] == 2 and out["sent_ok"] == 2
    rows = {r["id"]: r for r in _read_rows(outbox)}
    assert rows["ob_a"]["status"] == "sent_ok" and rows["ob_a"]["attempts"] == 1
    assert rows["ob_fail"]["status"] == "sent_ok" and rows["ob_fail"]["attempts"] == 2
    assert "last_error" not in rows["ob_fail"]
    assert rows["ob_b"]["status"] == "draft" and rows["ob_b"]["attempts"] == 0

    # 非法 week → 非 0
    bad = _run_cli(env, "send", "--week", "2026-52", "--json")
    assert bad.returncode != 0
    assert json.loads(bad.stdout)["error"] == "bad_week"


def test_no_send_subcommand_never_requests(tmp_path, monkeypatch):
    # 进程内验证：subscribe / list / run 都不调用发送适配器
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(tmp_path / "subs.json"))
    monkeypatch.setenv("HIVE_BUSINESS_OUTBOX", str(tmp_path / "outbox.jsonl"))

    def boom(*args, **kwargs):
        raise AssertionError("不应发起任何 webhook 请求")

    old = bn.send_webhook
    try:
        bn.send_webhook = boom
        rec = bn.subscribe("alpha", "webhook", "https://hooks.example.com/hive")
        assert rec["id"].startswith("sub_")
        assert bn.list_subscriptions()["subscriptions"][0]["id"] == rec["id"]
        coord = tmp_path / "coord"
        (coord / "tasks").mkdir(parents=True)
        out = bn.run_week("2026-W52", hive_dir=str(coord))
        assert out["written"] == 1
        assert len(bn.read_outbox()) == 1
        assert bn.read_outbox()[0]["status"] == "draft"
    finally:
        bn.send_webhook = old
