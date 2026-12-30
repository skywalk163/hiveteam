# -*- coding: utf-8 -*-
"""T-1623 验收：外网网关运维 CLI（token-hash/tokens/submissions/review）。"""
from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import stat
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "agent_gateway_cli.py"
sys.path.insert(0, str(ROOT / "scripts"))

import agent_gateway as gw  # noqa: E402


def _zip_bytes(tag=b"x") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("change.patch", b"diff --git a/x b/x\n" + tag)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    gw.reset_rate_limits()
    monkeypatch.setenv(gw.AUDIT_ENV, str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv(gw.RUNTIME_DIR_ENV, str(tmp_path / "runtime"))
    monkeypatch.delenv(gw.TOKENS_FILE_ENV, raising=False)
    yield
    gw.reset_rate_limits()


def _run(args, input_text=None, tmp_path=None, extra_env=None):
    env = os.environ.copy()
    env.pop(gw.TOKENS_FILE_ENV, None)
    if tmp_path is not None:
        env[gw.AUDIT_ENV] = str(tmp_path / "audit.jsonl")
        env[gw.RUNTIME_DIR_ENV] = str(tmp_path / "runtime")
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(CLI)] + list(args),
        input=input_text, capture_output=True, text=True, cwd=str(ROOT),
        env=env, timeout=30,
    )


def test_token_hash_from_stdin_no_plaintext_and_valid_line(tmp_path):
    secret = "super-secret-token-xyz-0001"
    tf = tmp_path / "tokens.txt"
    r = _run(["token-hash", "--agent", "ext-1",
              "--scope", "tasks:read,submissions:write", "--quota", "30",
              "--append", str(tf)], input_text=secret + "\n", tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    out = r.stdout.strip()
    assert out.count(":") >= 3
    digest = hashlib.sha256(secret.encode()).hexdigest()
    assert out == f"ext-1:{digest}:tasks:read,submissions:write:30"
    assert secret not in r.stdout and secret not in r.stderr
    file_text = tf.read_text(encoding="utf-8")
    assert secret not in file_text and out in file_text
    assert stat.S_IMODE(tf.stat().st_mode) == 0o600
    entries = gw.load_tokens(tokens_file=tf, now=1000)
    assert len(entries) == 1 and entries[0]["agent_id"] == "ext-1"
    auth = gw.verify_token("Bearer " + secret, ["submissions:write"],
                           tokens_file=tf, now=1000)
    assert auth["ok"] is True and auth["agent_id"] == "ext-1"
    # 空 stdin 拒绝且不回显
    r2 = _run(["token-hash"], input_text="\n", tmp_path=tmp_path)
    assert r2.returncode == 2 and secret not in r2.stderr


def test_tokens_list_hides_plaintext_and_full_digest(tmp_path):
    secret = "list-secret-token-0002"
    digest = hashlib.sha256(secret.encode()).hexdigest()
    tf = tmp_path / "tokens.txt"
    tf.write_text(
        f"agent-a:{digest}:agent:100\n"
        f"admin-1:{hashlib.sha256(b'x').hexdigest()}:admin:10\n",
        encoding="utf-8",
    )
    r = _run(["tokens", "list", "--tokens-file", str(tf), "--json"], tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert len(rows) == 2
    a = [x for x in rows if x["agent_id"] == "agent-a"][0]
    assert a["digest_prefix"] == digest[:8] + "…"
    assert a["quota_per_min"] == 100 and "tasks:read" in a["scopes"]
    assert secret not in r.stdout and digest not in r.stdout
    r2 = _run(["tokens", "list", "--tokens-file", str(tf)], tmp_path=tmp_path)
    assert r2.returncode == 0
    assert digest not in r2.stdout and digest[:8] + "…" in r2.stdout
    assert secret not in r2.stdout


def _make_submission(runtime_dir, card_id, tag=b"one", agent="agent-a"):
    cards = {card_id: {"id": card_id, "state": "ready"}}
    gw.reserve_task(card_id, agent, ttl_seconds=600, runtime_dir=runtime_dir, now=1000)
    data = _zip_bytes(tag)
    sha = gw.sha256_hex(data)
    meta, _ = gw.create_submission(cards, card_id, agent, "main", sha,
                                   "cli test " + tag.decode(), data,
                                   runtime_dir=runtime_dir, now=1001)
    return meta, data


def test_submissions_list_show_export_and_sha_check(tmp_path):
    runtime = tmp_path / "runtime"
    meta, data = _make_submission(runtime, "T-7001", b"one")
    sid = meta["submission_id"]
    r = _run(["submissions", "list", "--runtime-dir", str(runtime), "--json"],
             tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert [x["submission_id"] for x in rows] == [sid]
    r = _run(["submissions", "show", sid, "--runtime-dir", str(runtime), "--json"],
             tmp_path=tmp_path)
    assert r.returncode == 0
    shown = json.loads(r.stdout)
    assert shown["submission_id"] == sid and shown["status"] == "pending_review"
    out = tmp_path / "out" / "bundle.zip"
    r = _run(["submissions", "export", sid, "--out", str(out),
              "--runtime-dir", str(runtime)], tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == data
    assert "sha256 ok" in r.stdout
    # 篡改 manifest sha → 拒绝导出且不落文件
    mp = runtime / "external_inbox" / (sid + ".json")
    m = json.loads(mp.read_text(encoding="utf-8"))
    m["sha256"] = "b" * 64
    mp.write_text(json.dumps(m), encoding="utf-8")
    out2 = tmp_path / "out2.zip"
    r = _run(["submissions", "export", sid, "--out", str(out2),
              "--runtime-dir", str(runtime)], tmp_path=tmp_path)
    assert r.returncode == 1 and "sha256" in r.stderr
    assert not out2.exists()
    # 未知 id
    r = _run(["submissions", "show", "sub_doesnotexist00",
              "--runtime-dir", str(runtime)], tmp_path=tmp_path)
    assert r.returncode == 1


def test_review_local_file_mode(tmp_path):
    runtime = tmp_path / "runtime"
    m1, _ = _make_submission(runtime, "T-7001", b"a")
    m2, _ = _make_submission(runtime, "T-7002", b"b")
    r = _run(["review", "accept", m1["submission_id"], "--note", "cli ok",
              "--runtime-dir", str(runtime), "--json"], tmp_path=tmp_path)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["mode"] == "local" and out["submission"]["status"] == "accepted"
    disk = gw.load_submission_meta(m1["submission_id"], runtime)
    assert disk["status"] == "accepted" and disk["review_by"] == "cli-admin"
    assert disk["review_note"] == "cli ok"
    # 重复审核退出码 1
    r2 = _run(["review", "accept", m1["submission_id"], "--runtime-dir", str(runtime)],
              tmp_path=tmp_path)
    assert r2.returncode == 1
    r3 = _run(["review", "reject", m2["submission_id"], "--note", "nope",
               "--runtime-dir", str(runtime)], tmp_path=tmp_path)
    assert r3.returncode == 0
    assert gw.load_submission_meta(m2["submission_id"], runtime)["status"] == "rejected"


def test_review_http_mode_with_fake_server(tmp_path):
    captured = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured.append({
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            })
            if body.get("note") == "deny":
                payload = json.dumps({"error": "insufficient_scope", "code": 403}).encode()
                self.send_response(403)
            else:
                payload = json.dumps({
                    "ok": True, "schema": gw.SUBMISSION_SCHEMA,
                    "submission": {"submission_id": "sub_abcdef123456",
                                   "status": "accepted", "review_note": body.get("note")},
                }).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                          daemon=True)
    th.start()
    try:
        token = "admin-secret-token-9999"
        tf = tmp_path / "admin.token"
        tf.write_text(token + "\n", encoding="utf-8")
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        r = _run(["review", "accept", "sub_abcdef123456", "--url", url,
                  "--token-file", str(tf), "--note", "looks good", "--json"],
                 tmp_path=tmp_path)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        assert out["mode"] == "http" and out["submission"]["status"] == "accepted"
        assert captured[-1]["path"] == "/api/agent/admin/submissions/sub_abcdef123456/accept"
        assert captured[-1]["authorization"] == "Bearer " + token
        assert captured[-1]["body"] == {"note": "looks good"}
        assert token not in r.stdout and token not in r.stderr
        # HTTP 403 → 退出码 1，且不回显 token
        r2 = _run(["review", "reject", "sub_abcdef123456", "--url", url,
                   "--token-file", str(tf), "--note", "deny"], tmp_path=tmp_path)
        assert r2.returncode == 1 and "403" in r2.stderr
        assert token not in r2.stdout and token not in r2.stderr
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=3)
