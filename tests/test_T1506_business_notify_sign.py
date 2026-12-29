# -*- coding: utf-8 -*-
"""T-1506 验收：通知 webhook 签名（send --secret-file → X-Hive-Signature HMAC-SHA256）。"""

from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_notify as bn  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_notify.py"
SECRET = b"unit-test-webhook-secret-\xe5\xaf\x86\xe9\x92\xa5\n"


class _StubHandler(http.server.BaseHTTPRequestHandler):
    received = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        type(self).received.append({
            "path": self.path,
            "raw": raw,
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        return


@pytest.fixture()
def stub():
    _StubHandler.received = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/hook"
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _entry(eid="ob_1", **extra):
    rec = {
        "id": eid, "subscription_id": "sub_" + eid, "series": "alpha",
        "week": "2026-W52", "channel": "webhook", "target": "",
        "created_at": "2026-12-28T09:00:00+08:00",
        "markdown": "【alpha 业务进展 · 2026-W52】\n\n正文",
        "status": "draft", "attempts": 0,
    }
    rec.update(extra)
    return rec


def _write_rows(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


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


def test_send_webhook_signature_header_and_verify(stub):
    payload = {"series": "alpha", "week": "2026-W52", "markdown": "正文"}
    res = bn.send_webhook(stub, payload, 2, secret=SECRET)
    assert res == {"ok": True, "status": 200, "error": ""}
    assert len(_StubHandler.received) == 1
    req = _StubHandler.received[0]
    body = req["raw"]
    header = req["headers"].get("x-hive-signature", "")
    expected = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    assert header == expected
    assert bn.verify_signature(SECRET, body, header) is True
    # 换密钥 / 篡改 body / 篡改头 → 不通过
    assert bn.verify_signature(b"other-secret", body, header) is False
    assert bn.verify_signature(SECRET, body + b"x", header) is False
    assert bn.verify_signature(SECRET, body, header[:-1] + "0") is False
    assert bn.verify_signature(SECRET, body, "md5=abc") is False


def test_cli_send_signed_and_outbox_no_secret(tmp_path, stub):
    outbox = tmp_path / "outbox.jsonl"
    secret_file = tmp_path / "secret.bin"
    secret_file.write_bytes(SECRET)
    _write_rows(outbox, [_entry(target=stub)])

    p = _run_cli(_base_env(tmp_path), "send", "--secret-file", str(secret_file),
                 "--outbox", str(outbox), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["sent_ok"] == 1
    assert out["signed"] is True and out["signature_alg"] == "hmac-sha256"

    assert len(_StubHandler.received) == 1
    req = _StubHandler.received[0]
    header = req["headers"].get("x-hive-signature", "")
    assert header == "sha256=" + hmac.new(SECRET, req["raw"], hashlib.sha256).hexdigest()
    # 请求体确实是 outbox 的 raw 三字段 payload
    sent_payload = json.loads(req["raw"].decode("utf-8"))
    assert sent_payload == {"series": "alpha", "week": "2026-W52",
                            "markdown": _entry()["markdown"]}

    rows = _read_rows(outbox)
    row = rows[0]
    assert row["status"] == "sent_ok"
    assert row["signature_alg"] == "hmac-sha256"
    assert row["signature"] == hmac.new(SECRET, req["raw"], hashlib.sha256).hexdigest()
    # outbox 不得泄露密钥
    raw_text = outbox.read_text(encoding="utf-8")
    assert SECRET.decode("utf-8").strip() not in raw_text
    assert "unit-test-webhook-secret" not in raw_text


def test_cli_send_dry_run_records_signature_without_request(tmp_path, stub):
    outbox = tmp_path / "outbox.jsonl"
    secret_file = tmp_path / "secret.bin"
    secret_file.write_bytes(SECRET)
    _write_rows(outbox, [
        _entry("ob_dry", channel="dry-run", target=stub),
        _entry("ob_hook", target=stub),
    ])
    p = _run_cli(_base_env(tmp_path), "send", "--secret-file", str(secret_file),
                 "--outbox", str(outbox), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["skipped_dry_run"] == 1 and out["sent_ok"] == 1
    # dry-run 条目没有发请求：stub 只收到 webhook 那一条
    assert len(_StubHandler.received) == 1

    rows = {r["id"]: r for r in _read_rows(outbox)}
    dry = rows["ob_dry"]
    assert dry["status"] == "draft"
    assert dry["signature_alg"] == "hmac-sha256"
    dry_payload = bn._format_send_payload("alpha", "2026-W52", _entry()["markdown"], "raw")
    assert dry["signature"] == hmac.new(SECRET, bn.payload_bytes(dry_payload),
                                        hashlib.sha256).hexdigest()
    assert rows["ob_hook"]["signature_alg"] == "hmac-sha256"
    assert rows["ob_hook"]["signature"]
    raw_text = outbox.read_text(encoding="utf-8")
    assert "unit-test-webhook-secret" not in raw_text


def test_cli_send_without_secret_backward_compatible(tmp_path, stub):
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [_entry(target=stub)])
    p = _run_cli(_base_env(tmp_path), "send", "--outbox", str(outbox), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["sent_ok"] == 1 and "signature_alg" not in out
    assert "x-hive-signature" not in _StubHandler.received[0]["headers"]
    row = _read_rows(outbox)[0]
    assert "signature" not in row and "signature_alg" not in row


def test_cli_send_bad_secret_file_rejected(tmp_path, stub):
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [_entry(target=stub)])
    missing = tmp_path / "nope.secret"
    empty = tmp_path / "empty.secret"
    empty.write_bytes(b"")
    adir = tmp_path / "somedir"
    adir.mkdir()
    for bad in (missing, empty, adir):
        p = _run_cli(_base_env(tmp_path), "send", "--secret-file", str(bad),
                     "--outbox", str(outbox), "--json")
        assert p.returncode == 2, (bad, p.stdout, p.stderr)
        assert "bad_secret_file" in (p.stdout + p.stderr)
        assert _StubHandler.received == []
    assert _read_rows(outbox)[0]["status"] == "draft"