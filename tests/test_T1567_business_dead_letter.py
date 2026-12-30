# -*- coding: utf-8 -*-
"""T-1567 验收：business_notify.py dead-letter list/retry。

覆盖：只处理 dead_letter 条目、定向 --id、成功标 sent_ok、仍失败保留并累计
attempts、默认 dry-run 不写、无死信 exit 0 空态、--max-attempts 校验。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "business_notify.py"
sys.path.insert(0, str(ROOT / "scripts"))

import business_notify as bn  # noqa: E402


def _rec(rid, status="dead_letter", attempts=3, last_error="timeout"):
    return {
        "id": rid, "subscription_id": "sub-" + rid, "series": "fde-v06",
        "week": "2026-W53", "channel": "webhook", "target": "https://hooks.example.com/" + rid,
        "status": status, "attempts": attempts, "last_error": last_error,
        "markdown": "周报正文", "signature": "should-not-leak",
    }


def _write(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def _read(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=30)


def test_list_json_masks_signature_and_empty_exit_zero(tmp_path):
    outbox = tmp_path / "outbox.jsonl"
    _write(outbox, [_rec("dl1"), _rec("ok1", status="sent_ok")])
    r = _run("dead-letter", "list", "--outbox", str(outbox), "--json")
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert data["schema"] == "hiveteam.business-dead-letter/v1"
    assert data["total"] == 1 and data["items"][0]["id"] == "dl1"
    assert "signature" not in json.dumps(data)

    empty = tmp_path / "empty.jsonl"
    _write(empty, [])
    r = _run("dead-letter", "list", "--outbox", str(empty), "--json")
    assert r.returncode == 0 and json.loads(r.stdout)["total"] == 0


def test_retry_dry_run_then_deliver_and_keep_failed(tmp_path, monkeypatch):
    outbox = tmp_path / "outbox.jsonl"
    _write(outbox, [_rec("dl1"), _rec("dl2"), _rec("ok1", status="sent_ok")])
    before = outbox.read_text(encoding="utf-8")

    # 默认 dry-run 不写
    r = _run("dead-letter", "retry", "--outbox", str(outbox), "--json")
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["dry_run"] is True and out["attempted"] == 2
    assert all(x["status"] == "would_retry" for x in out["results"])
    assert outbox.read_text(encoding="utf-8") == before

    # dl1 恢复成功；dl2 仍失败（定向 --id 只处理 dl2）
    monkeypatch.setattr(bn, "send_webhook",
                        lambda url, payload, timeout=2.0, secret=None: (
                            {"ok": True} if url.endswith("/dl1") else
                            {"ok": False, "error": "still_down"}))
    out = bn.retry_dead_letters(outbox_path=str(outbox), dry_run=False, max_attempts=2)
    assert out["delivered"] == 1 and out["still_dead"] == 1 and out["attempted"] == 2
    rows = {r["id"]: r for r in _read(outbox)}
    assert rows["dl1"]["status"] == "sent_ok" and "last_error" not in rows["dl1"]
    assert rows["dl1"]["attempts"] == 4  # 3 + 1（首轮成功即 break）
    assert rows["dl2"]["status"] == "dead_letter" and rows["dl2"]["attempts"] == 5
    assert rows["dl2"]["last_error"] == "still_down"
    assert rows["ok1"]["status"] == "sent_ok" and rows["ok1"]["attempts"] == 3

    # 定向 --id：只重投 dl2，累计 attempts +1
    out2 = bn.retry_dead_letters(outbox_path=str(outbox), record_id="dl2",
                                 dry_run=False, max_attempts=1)
    assert out2["attempted"] == 1 and out2["still_dead"] == 1
    rows2 = {r["id"]: r for r in _read(outbox)}
    assert rows2["dl2"]["attempts"] == 6

    with pytest.raises(bn.NotifyError) as ei:
        bn.retry_dead_letters(outbox_path=str(outbox), max_attempts=0)
    assert ei.value.code == "bad_max_attempts"
