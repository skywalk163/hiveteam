# -*- coding: utf-8 -*-
"""T-0889：外部留存演练判定的三档语义。

卡面要求四类夹具：老面孔 / 新人 done / 新人 claim 未 done / 手发 token 痕迹。
判据是「3 个 external 新面孔各 ≥1 done 且审计里各有一条自己签的事件」——
少一个都只能 PARTIAL，手发 token 坐实就不能 PASS。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import retention_check as rc  # noqa: E402

WINDOW = "2026-12-15T00:00:00+08:00"


def roster(entries, window=WINDOW):
    return {"window_start": window, "entries": entries}


def entry(pubkey, cls="external", agent=""):
    return {"pubkey": pubkey, "class": cls, "agent": agent}


def summary(*events):
    return {"events": list(events)}


def ev(agent, to, ts):
    return {"ts": ts, "tid": "T-0001", "from": "claimed", "to": to, "agent": agent}


def audit(*rows):
    return list(rows)


def signed(pubkey, ts="2026-12-15T10:00:00+08:00", action="submit"):
    return {"ts": ts, "action": action, "pubkey": pubkey, "agent": "a", "outcome": "ok", "detail": ""}


def manual_token(pubkey, ts="2026-12-15T09:00:00+08:00"):
    return {"ts": ts, "action": "issue", "pubkey": pubkey, "agent": "", "issued_by": "human",
            "detail": "手发 token 给外部试卡", "outcome": "ok"}


def result(entries, events=(), rows=(), window=WINDOW):
    return rc.evaluate(roster(entries, window), summary(*events), audit(*rows))


# ---------------------------------------------------------------- 三档主路径
def test_three_new_faces_pass():
    entries = [entry("aa" * 32, agent="agent-a"), entry("bb" * 32, agent="agent-b"),
               entry("cc" * 32, agent="agent-c")]
    events = [ev("agent-a", "done", "2026-12-15T10:00:00+08:00"),
              ev("agent-b", "done", "2026-12-15T11:00:00+08:00"),
              ev("agent-c", "done", "2026-12-15T12:00:00+08:00")]
    rows = [signed("aa" * 32), signed("bb" * 32), signed("cc" * 32)]
    out = result(entries, events, rows)
    assert out["verdict"] == "PASS", out
    assert out["counts"]["qualified"] == 3


def test_two_new_faces_is_partial():
    entries = [entry("aa" * 32, agent="agent-a"), entry("bb" * 32, agent="agent-b"),
               entry("cc" * 32, agent="agent-c")]
    events = [ev("agent-a", "done", "2026-12-15T10:00:00+08:00"),
              ev("agent-b", "done", "2026-12-15T11:00:00+08:00")]
    rows = [signed("aa" * 32), signed("bb" * 32)]
    out = result(entries, events, rows)
    assert out["verdict"] == "PARTIAL"
    assert "2/3" in out["reason"]


def test_claim_without_done_is_partial_not_pass():
    entries = [entry("aa" * 32, agent="agent-a")]
    events = [ev("agent-a", "claimed", "2026-12-15T10:00:00+08:00")]
    out = result(entries, events, [signed("aa" * 32)])
    assert out["verdict"] == "PARTIAL"
    assert out["per_pubkey"][0]["first_claim"]
    assert not out["per_pubkey"][0]["first_done"]


def test_no_external_qualified_is_fail():
    entries = [entry("aa" * 32, agent="agent-a")]
    out = result(entries, [], [])
    assert out["verdict"] == "FAIL"
    assert "没有一个" in out["reason"]


# ---------------------------------------------------------------- 边界语义
def test_self_and_sibling_never_count():
    entries = [entry("aa" * 32, "self", "agent-a"), entry("bb" * 32, "sibling", "agent-b"),
               entry("cc" * 32, "external", "agent-c")]
    events = [ev("agent-a", "done", "2026-12-15T10:00:00+08:00"),
              ev("agent-b", "done", "2026-12-15T10:00:00+08:00"),
              ev("agent-c", "done", "2026-12-15T10:00:00+08:00")]
    rows = [signed("aa" * 32), signed("bb" * 32), signed("cc" * 32)]
    out = result(entries, events, rows)
    assert out["counts"]["external"] == 1
    assert out["verdict"] == "PARTIAL", "自己人和兄弟项目交再多也只算 1 个 external"


def test_only_self_and_sibling_is_skip():
    entries = [entry("aa" * 32, "self", "agent-a"), entry("bb" * 32, "sibling", "agent-b")]
    out = result(entries, [ev("agent-a", "done", "2026-12-15T10:00:00+08:00")], [signed("aa" * 32)])
    assert out["verdict"] == "SKIP"
    assert "external" in out["reason"]


def test_no_roster_is_skip():
    out = rc.evaluate({}, {}, [])
    assert out["verdict"] == "SKIP"
    assert "名册" in out["reason"]


def test_done_before_window_is_not_new_face():
    entries = [entry("aa" * 32, agent="agent-a")]
    events = [ev("agent-a", "done", "2026-12-10T10:00:00+08:00")]
    out = result(entries, events, [signed("aa" * 32, ts="2026-12-10T10:00:00+08:00")])
    assert out["per_pubkey"][0]["new_face"] is False
    assert out["verdict"] == "FAIL"


def test_missing_own_signed_event_disqualifies():
    entries = [entry("aa" * 32, agent="agent-a")]
    events = [ev("agent-a", "done", "2026-12-15T10:00:00+08:00")]
    out = result(entries, events, [])   # 只有 summary，没有该 pubkey 自己签的事件
    assert out["verdict"] == "PARTIAL", "交过活但没自己签的事件：不计入 3 个，但也不是没人来"
    assert out["per_pubkey"][0]["signed_events"] == 0
    assert out["per_pubkey"][0]["qualified"] is False


def test_manual_token_blocks_pass():
    entries = [entry(p * 32, agent="agent-%s" % p) for p in ("aa", "bb", "cc")]
    events = [ev("agent-%s" % p, "done", "2026-12-15T10:00:00+08:00") for p in ("aa", "bb", "cc")]
    rows = [signed(p * 32) for p in ("aa", "bb", "cc")] + [manual_token("aa" * 32)]
    out = result(entries, events, rows)
    assert out["verdict"] == "PARTIAL"
    assert out["manual"] and "手发 token" in out["reason"]


# ---------------------------------------------------------------- CLI 与 IO
def test_cli_json_and_exit_codes(tmp_path, capsys):
    roster_path = tmp_path / "roster.json"
    roster_path.write_text(json.dumps(roster([entry("aa" * 32, agent="agent-a")])), encoding="utf-8")
    summ = tmp_path / "summary.json"
    summ.write_text(json.dumps(summary(ev("agent-a", "done", "2026-12-15T10:00:00+08:00"))),
                    encoding="utf-8")
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_text(json.dumps(signed("aa" * 32)) + "\n", encoding="utf-8")

    code = rc.main(["--roster", str(roster_path), "--summary", str(summ),
                    "--audit", str(audit_path), "--offline", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["verdict"] == "PARTIAL"   # 一个新人，不够 3 个


def test_offline_refuses_network(tmp_path):
    roster_path = tmp_path / "roster.json"
    roster_path.write_text(json.dumps(roster([entry("aa" * 32)])), encoding="utf-8")
    with pytest.raises(SystemExit):
        rc.main(["--roster", str(roster_path), "--summary", "https://example.invalid/api",
                 "--offline", "--json"])


def test_tasks_timeline_counts_done_cards(tmp_path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "T-0001.md").write_text(
        "---\nid: T-0001\nstate: done\ncreated: 2026-12-15T09:00:00+08:00\n"
        "finished_at: 2026-12-15T10:00:00+08:00\n---\n", encoding="utf-8")
    (tasks / "T-0002.md").write_text(
        "---\nid: T-0002\nstate: ready\ncreated: 2026-12-15T09:00:00+08:00\n---\n", encoding="utf-8")
    out = rc.tasks_timeline(str(tasks))
    assert out["done"] == 1
    assert out["last_done"].isoformat().startswith("2026-12-15T10:00")