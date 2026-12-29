# -*- coding: utf-8 -*-
"""T-1458 验收：通知 v2 —— business_notify.py format（飞书/邮件模板）+ send 重试/退避/死信。"""

from __future__ import annotations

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


class _SeqHandler(http.server.BaseHTTPRequestHandler):
    received = []
    codes = [200]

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
        idx = len(type(self).received) - 1
        code = type(self).codes[min(idx, len(type(self).codes) - 1)]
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
    _SeqHandler.received = []
    _SeqHandler.codes = [200]
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SeqHandler)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/hook"
    yield {"url": url}
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _write_task(coord: Path, tid: str, series: str, state: str,
                demo_ref: str = "", outcome: str = ""):
    folder = coord / "tasks" / "hiveteam"
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {tid}", f"title: 任务 {tid}", "repo: hiveteam", "base: main",
             f"state: {state}", f"series: {series}", "owner: alice"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    if outcome:
        lines.append(f"business_outcome: {outcome}")
    lines += ["---", "", f"# {tid}", ""]
    (folder / f"{tid}.md").write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    subs = tmp_path / "subs.json"
    outbox = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(subs))
    monkeypatch.setenv("HIVE_BUSINESS_OUTBOX", str(outbox))
    coord = tmp_path / "coord"
    _write_task(coord, "T-2001", "alpha", "done",
                "https://example.com/demo/a", "周报里能一眼看到可用结果")
    _write_task(coord, "T-2002", "alpha", "blocked")
    return {"tmp": tmp_path, "subs": subs, "outbox": outbox, "coord": coord}


def _run_cli(*args, env_map=None):
    env = dict(os.environ)
    if env_map:
        env.update(env_map)
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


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
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def _read_rows(path: Path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---------------- format 模板 ----------------
def test_format_feishu_and_email_structure(env):
    p = _run_cli("format", "--series", "alpha", "--week", "2026-W52",
                 "--format", "feishu", "--hive-dir", str(env["coord"]), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["msg_type"] == "interactive"
    title = data["card"]["header"]["title"]
    assert title == {"tag": "plain_text", "content": "FDE 周报 alpha 2026-W52"}
    el = data["card"]["elements"][0]
    assert el["tag"] == "markdown"
    assert "【alpha 业务进展 · 2026-W52】" in el["content"]
    assert "一、正在验证什么" in el["content"]
    # format 不写 outbox
    assert not env["outbox"].exists()

    p2 = _run_cli("format", "--series", "alpha", "--week", "2026-W52",
                  "--format", "email", "--hive-dir", str(env["coord"]), "--json")
    assert p2.returncode == 0
    data2 = json.loads(p2.stdout)
    assert set(data2) == {"subject", "text"}
    assert data2["subject"] == "FDE 周报 alpha 2026-W52"
    assert "alpha" in data2["text"]
    assert not env["outbox"].exists()


def test_format_invalid_inputs_nonzero(env):
    bad_fmt = _run_cli("format", "--series", "alpha", "--week", "2026-W52",
                       "--format", "sms", "--hive-dir", str(env["coord"]), "--json")
    assert bad_fmt.returncode != 0
    assert json.loads(bad_fmt.stdout)["error"] == "bad_format"

    bad_week = _run_cli("format", "--series", "alpha", "--week", "2026-52",
                        "--format", "email", "--hive-dir", str(env["coord"]), "--json")
    assert bad_week.returncode != 0
    assert json.loads(bad_week.stdout)["error"] == "bad_week"

    bad_series = _run_cli("format", "--series", "Bad!", "--week", "2026-W52",
                          "--format", "email", "--hive-dir", str(env["coord"]), "--json")
    assert bad_series.returncode != 0
    assert json.loads(bad_series.stdout)["error"] == "bad_series"


# ---------------- send 重试 / 退避 / 死信 ----------------
def test_send_retry_then_success_attempts_2(tmp_path, stub):
    _SeqHandler.codes = [500, 200]
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [_entry("ob_r", target=stub["url"])])
    env_map = {"HIVE_BUSINESS_OUTBOX": str(outbox)}
    proc = _run_cli("send", "--retries", "1", "--backoff", "0", "--json", env_map=env_map)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    assert out["attempted"] == 1 and out["sent_ok"] == 1
    assert out["sent_fail"] == 0 and out["dead_letter"] == 0
    assert len(_SeqHandler.received) == 2
    row = _read_rows(outbox)[0]
    assert row["status"] == "sent_ok" and row["attempts"] == 2
    assert "last_error" not in row and row.get("sent_at")


def test_send_retries_exhausted_dead_letter_exit_1(tmp_path, stub):
    _SeqHandler.codes = [500, 503, 502]
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [_entry("ob_dead", target=stub["url"])])
    env_map = {"HIVE_BUSINESS_OUTBOX": str(outbox)}
    proc = _run_cli("send", "--retries", "2", "--backoff", "0", "--json", env_map=env_map)
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["attempted"] == 1 and out["dead_letter"] == 1 and out["sent_ok"] == 0
    assert out["results"][0]["status"] == "dead_letter"
    assert out["results"][0]["attempts"] == 3
    assert len(_SeqHandler.received) == 3
    row = _read_rows(outbox)[0]
    assert row["status"] == "dead_letter"
    assert row["attempts"] == 3
    assert "502" in row["last_error"]
    assert "sent_at" not in row


def test_send_retries_zero_keeps_v03_sent_fail(tmp_path, stub):
    _SeqHandler.codes = [500]
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [_entry("ob_old", target=stub["url"])])
    env_map = {"HIVE_BUSINESS_OUTBOX": str(outbox)}
    proc = _run_cli("send", "--json", env_map=env_map)
    assert proc.returncode == 1
    out = json.loads(proc.stdout)
    assert out["sent_fail"] == 1 and out["dead_letter"] == 0
    assert len(_SeqHandler.received) == 1
    row = _read_rows(outbox)[0]
    assert row["status"] == "sent_fail" and row["attempts"] == 1
    assert "500" in row["last_error"]


def test_send_payload_format_feishu_and_email(tmp_path, stub):
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [
        _entry("ob_f", target=stub["url"], series="alpha", week="2026-W52"),
    ])
    env_map = {"HIVE_BUSINESS_OUTBOX": str(outbox)}
    proc = _run_cli("send", "--payload-format", "feishu", "--retries", "0",
                    "--json", env_map=env_map)
    assert proc.returncode == 0, proc.stdout
    body = _SeqHandler.received[-1]["payload"]
    assert body["msg_type"] == "interactive"
    assert body["card"]["header"]["title"]["content"] == "FDE 周报 alpha 2026-W52"
    assert "alpha" in body["card"]["elements"][0]["content"]
    assert "token" not in json.dumps(body, ensure_ascii=False).lower()

    _write_rows(outbox, [_entry("ob_e", target=stub["url"], series="alpha", week="2026-W52")])
    proc2 = _run_cli("send", "--payload-format", "email", "--json", env_map=env_map)
    assert proc2.returncode == 0, proc2.stdout
    body2 = _SeqHandler.received[-1]["payload"]
    assert set(body2) == {"subject", "text"}
    assert body2["subject"] == "FDE 周报 alpha 2026-W52"


def test_send_dead_letter_not_retried_and_params_validated(tmp_path, stub):
    _SeqHandler.codes = [500]
    outbox = tmp_path / "outbox.jsonl"
    _write_rows(outbox, [_entry("ob_dl", target=stub["url"], status="dead_letter",
                                attempts=3, last_error="HTTP 500")])
    env_map = {"HIVE_BUSINESS_OUTBOX": str(outbox)}
    proc = _run_cli("send", "--retries", "2", "--backoff", "0", "--json", env_map=env_map)
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["attempted"] == 0 and out["skipped_sent"] == 1
    assert _SeqHandler.received == []

    bad = _run_cli("send", "--retries", "-1", "--json", env_map=env_map)
    assert bad.returncode != 0
    assert json.loads(bad.stdout)["error"] == "bad_retries"
    bad2 = _run_cli("send", "--payload-format", "xml", "--json", env_map=env_map)
    assert bad2.returncode != 0
    assert json.loads(bad2.stdout)["error"] == "bad_payload_format"


def test_format_weekly_python_api(env):
    out = bn.format_weekly("alpha", "2026-W52", "feishu", hive_dir=str(env["coord"]))
    assert out["msg_type"] == "interactive"
    with pytest.raises(bn.NotifyError) as exc:
        bn.format_weekly("alpha", "2026-W52", "sms", hive_dir=str(env["coord"]))
    assert exc.value.code == "bad_format"