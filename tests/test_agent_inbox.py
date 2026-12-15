# -*- coding: utf-8 -*-
"""收件箱单元验收：只追加、按 event_id 幂等、坏行不炸。

跑法：python -m pytest -q tests/test_agent_inbox.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD = ROOT / "scripts" / "agent_inbox.py"


def _load():
    spec = importlib.util.spec_from_file_location("agent_inbox_under_test", MOD)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_inbox_under_test"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


ai = _load()
T0 = 1_766_000_000


def _event(**over):
    ev = {"event_id": "6f1c2a3b4d5e6f70", "tid": "T-0905", "action": "claim",
          "agent": "doubao-win", "repo": "hiveteam", "ts": T0, "note": "", "evidence": ""}
    ev.update(over)
    return ev


def test_append_then_read(tmp_path):
    rec = ai.append(_event(), tmp_path, now=T0)
    assert rec["seq"] == 1 and rec["duplicate"] is False
    assert rec["receipt_id"].startswith("rc-")
    rows, skipped = ai.read_all(tmp_path)
    assert len(rows) == 1 and skipped == 0
    assert rows[0]["action"] == "claim" and rows[0]["server_ts"] == T0


def test_duplicate_event_id_does_not_add_a_row(tmp_path):
    first = ai.append(_event(), tmp_path, now=T0)
    again = ai.append(_event(), tmp_path, now=T0 + 5)
    assert again["duplicate"] is True
    assert again["seq"] == first["seq"]
    rows, _ = ai.read_all(tmp_path)
    assert len(rows) == 1


def test_bad_action_rejected_without_writing(tmp_path):
    with pytest.raises(ai.EventError, match="action"):
        ai.append(_event(action="delete"), tmp_path, now=T0)
    assert not (tmp_path / "inbox.jsonl").exists()


def test_submit_requires_evidence(tmp_path):
    with pytest.raises(ai.EventError, match="evidence"):
        ai.append(_event(action="submit"), tmp_path, now=T0)


def test_note_length_capped(tmp_path):
    with pytest.raises(ai.EventError, match="note"):
        ai.append(_event(note="x" * 501), tmp_path, now=T0)


def test_bad_ids_rejected(tmp_path):
    with pytest.raises(ai.EventError, match="event_id"):
        ai.append(_event(event_id="NOT-HEX"), tmp_path, now=T0)
    with pytest.raises(ai.EventError, match="tid"):
        ai.append(_event(tid="0905"), tmp_path, now=T0)
    with pytest.raises(ai.EventError, match="agent"):
        ai.append(_event(agent="Doubao Win"), tmp_path, now=T0)
    with pytest.raises(ai.EventError, match="repo"):
        ai.append(_event(repo=""), tmp_path, now=T0)


def test_ts_must_be_positive_int(tmp_path):
    with pytest.raises(ai.EventError, match="ts"):
        ai.append(_event(ts=0), tmp_path, now=T0)


def test_bad_lines_counted_not_fatal(tmp_path):
    ai.append(_event(), tmp_path, now=T0)
    with (tmp_path / "inbox.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{broken\n")
    rows, skipped = ai.read_all(tmp_path)
    assert len(rows) == 1 and skipped == 1


def test_read_since_and_limit(tmp_path):
    for i in range(5):
        ai.append(_event(event_id=f"aaaaaaaaaaaaaaa{i}"), tmp_path, now=T0 + i)
    assert [r["seq"] for r in ai.read_since(tmp_path, 2, 2)] == [3, 4]
    assert len(ai.read_since(tmp_path, 0, 999)) == 5


def test_known_reports_existing_only(tmp_path):
    ai.append(_event(), tmp_path, now=T0)
    assert ai.known(tmp_path, "6f1c2a3b4d5e6f70")["seq"] == 1
    assert ai.known(tmp_path, "ffffffffffffffff") is None