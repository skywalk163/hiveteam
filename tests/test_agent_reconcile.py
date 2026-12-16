# -*- coding: utf-8 -*-
"""对账器验收：六条规则 + 冲突不改卡 + 幂等。

不碰真协调仓：`plan()` 是纯函数，`HiveRepo` 用假的替身，命令层只验 CLI 退出码。

跑法：python -m pytest -q tests/test_agent_reconcile.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD = ROOT / "scripts" / "agent_reconcile.py"


def _load():
    spec = importlib.util.spec_from_file_location("agent_reconcile_under_test", MOD)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_reconcile_under_test"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


ar = _load()


def ev(seq, tid="T-0907", action="claim", agent="doubao-win", **over):
    row = {"event_id": f"{seq:016x}", "seq": seq, "tid": tid, "action": action,
           "agent": agent, "repo": "hiveteam", "ts": 1_766_000_000, "note": "", "evidence": ""}
    row.update(over)
    return row


def card(state="ready", owner=""):
    return {"state": state, "owner": owner}


def test_claim_moves_ready_to_assigned():
    out = ar.plan([ev(1)], {"T-0907": card()})
    assert len(out["apply"]) == 1
    item = out["apply"][0]
    assert (item["from"], item["to"], item["owner_to"]) == ("ready", "assigned", "doubao-win")


def test_claim_on_assigned_is_conflict_and_not_applied():
    out = ar.plan([ev(1)], {"T-0907": card("assigned", "other")})
    assert not out["apply"]
    assert out["conflicts"][0]["reason"] == "state_conflict"


def test_start_keeps_state_but_records():
    out = ar.plan([ev(1, action="start")], {"T-0907": card("assigned", "doubao-win")})
    assert out["apply"][0]["to"] == "assigned"
    assert out["apply"][0]["from"] == "assigned"


def test_start_by_non_owner_is_conflict():
    out = ar.plan([ev(1, action="start", agent="intruder")], {"T-0907": card("assigned", "doubao-win")})
    assert not out["apply"] and out["conflicts"][0]["reason"] == "owner_mismatch"


def test_submit_requires_evidence():
    out = ar.plan([ev(1, action="submit")], {"T-0907": card("assigned", "doubao-win")})
    assert not out["apply"] and out["conflicts"][0]["reason"] == "missing_evidence"


def test_submit_with_evidence_moves_to_submitted():
    out = ar.plan([ev(1, action="submit", evidence="2da9a6b")],
                  {"T-0907": card("assigned", "doubao-win")})
    assert out["apply"][0]["to"] == "submitted"


def test_block_then_unblock_roundtrip():
    first = ar.plan([ev(1, action="block")], {"T-0907": card("assigned", "doubao-win")})
    assert first["apply"][0]["to"] == "blocked"
    second = ar.plan([ev(2, action="unblock")], {"T-0907": card("blocked", "doubao-win")})
    assert second["apply"][0]["to"] == "assigned"


def test_note_never_changes_state():
    out = ar.plan([ev(1, action="note", note="看过了")], {"T-0907": card("done")})
    assert out["apply"][0]["from"] == out["apply"][0]["to"] == "done"


def test_unknown_tid_is_conflict():
    out = ar.plan([ev(1, tid="T-9999")], {})
    assert not out["apply"] and out["conflicts"][0]["reason"] == "unknown_tid"


def test_already_applied_is_skipped_not_conflict():
    out = ar.plan([ev(1)], {"T-0907": card()}, applied={f"{1:016x}"})
    assert not out["apply"] and out["skip"][0]["reason"] == "already_applied"


def test_duplicate_conflicting_in_same_batch():
    """同一批里同 event_id 两条：第一条照做，第二条进冲突（不静默吞掉）。"""
    rows = [ev(1), ev(1, action="block")]
    out = ar.plan(rows, {"T-0907": card()})
    assert len(out["apply"]) == 1
    assert out["conflicts"][0]["reason"] == "duplicate_conflicting"


def test_events_are_sorted_by_seq():
    rows = [ev(2, action="start"), ev(1)]
    out = ar.plan(rows, {"T-0907": card("ready")})
    assert [i["action"] for i in out["apply"]] == ["claim", "start"]


class FakeRepo:
    def __init__(self, cards):
        self.cards = cards
        self.saved = []

    def snapshot(self):
        return self.cards

    def apply_item(self, item):
        self.cards[item["tid"]]["state"] = item["to"]
        self.saved.append(item)


def test_apply_writes_and_marks_applied(tmp_path, monkeypatch):
    repo = FakeRepo({"T-0907": card("ready")})
    monkeypatch.setattr(ar, "HiveRepo", lambda hive_dir: repo)
    inbox = tmp_path / "inbox.jsonl"
    inbox.write_text(json.dumps(ev(1)) + "\n", encoding="utf-8")
    hive_dir = tmp_path / "hive"
    (hive_dir / ".hive").mkdir(parents=True)

    dry = ar.run(inbox_path=str(inbox), hive_dir=str(hive_dir))
    assert dry["applied"] == 0 and repo.saved == []

    real = ar.run(inbox_path=str(inbox), hive_dir=str(hive_dir), apply=True)
    assert real["applied"] == 1
    assert repo.cards["T-0907"]["state"] == "assigned"
    applied = (hive_dir / ".hive" / "agent-applied.jsonl").read_text(encoding="utf-8")
    assert f"{1:016x}" in applied


def test_second_run_is_idempotent(tmp_path, monkeypatch):
    repo = FakeRepo({"T-0907": card("ready")})
    monkeypatch.setattr(ar, "HiveRepo", lambda hive_dir: repo)
    inbox = tmp_path / "inbox.jsonl"
    inbox.write_text(json.dumps(ev(1)) + "\n", encoding="utf-8")
    hive_dir = tmp_path / "hive"
    (hive_dir / ".hive").mkdir(parents=True)
    ar.run(inbox_path=str(inbox), hive_dir=str(hive_dir), apply=True)
    again = ar.run(inbox_path=str(inbox), hive_dir=str(hive_dir), apply=True)
    assert again["applied"] == 0 and again["skip"][0]["reason"] == "already_applied"


def test_missing_input_is_an_error():
    with pytest.raises(ar.ReconcileError):
        ar.run(inbox_path="", from_url="", hive_dir=".")
    with pytest.raises(ar.ReconcileError, match="hive.py"):
        ar.load_hive_module(Path("does-not-exist"))


# -- 脱敏：公开面折不了卡，带令牌才给原文 ------------------------------------

class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_from_url_refuses_redacted_view_without_token(monkeypatch):
    seen = {}

    def fake(req, timeout=20.0):
        seen["auth"] = req.get_header("Authorization")
        return _Resp({"ok": True, "redacted": True, "count": 1,
                      "events": [{"seq": 1, "tid": "T-0907", "action": "claim",
                                  "repo": "hiveteam", "agent": "dou***", "date": "2026-12-15",
                                  "has_note": False, "has_evidence": False}]})

    monkeypatch.setattr(ar.urllib.request, "urlopen", fake)
    with pytest.raises(ar.ReconcileError, match="脱敏"):
        ar.load_from_url("http://x/api/agent/inbox")
    assert seen["auth"] is None


def test_from_url_sends_token_and_returns_full_events(monkeypatch):
    seen = {}

    def fake(req, timeout=20.0):
        seen["auth"] = req.get_header("Authorization")
        return _Resp({"ok": True, "redacted": False, "count": 1, "events": [ev(1)]})

    monkeypatch.setattr(ar.urllib.request, "urlopen", fake)
    rows = ar.load_from_url("http://x/api/agent/inbox", token="hv_abc")
    assert seen["auth"] == "Bearer hv_abc"
    assert rows[0]["event_id"] == f"{1:016x}"