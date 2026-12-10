# -*- coding: utf-8 -*-
"""T-0760：提案 → #tasks 摘要广播。

判据（卡面）：
  * `--dry-run` 对 3 条 fixtures 输出 2 条事件（accepted + needs_info），rejected 不发；
    **重复跑 0 条**（账本记账）；
  * content 里查不到 `paths` / `verify` / goal 正文 / `/home/` / `192.168`；
  * `task_ref` 合规、`proposer_ref` 不可反推；
  * 幂等键 `proposal_id:event:revision`。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))
sys.path.insert(0, str(ROOT / "scripts"))

import proposal_feed as feed  # noqa: E402
from pointers import is_task_ref  # noqa: E402

CHANNEL = "11111111-2222-3333-4444-555555555555"
PK = "ab" * 32


def row(pid, state, **over):
    proposal = {
        "title": "补一页接入说明",
        "goal": "把闸门写成能照抄的一页 /home/skywalk/work 与 192.168.1.5 的地址不该出现",
        "repo_namespace": "skywalk163/hiveteam",
        "paths": ["docs"],
        "verify": ["bash scripts/p5_submission_check.sh"],
        "difficulty": "low",
        "est_hours": 2,
        "proposer": PK,
    }
    proposal.update(over)
    return {"id": pid, "state": state, "proposal": proposal, "verdict": {"reasons": []}}


ROWS = [
    row("P-0001", "accepted"),
    row("P-0002", "needs_info"),
    row("P-0003", "rejected"),
]


def test_only_proposed_and_accepted_are_broadcast():
    events, sent = feed.pending(ROWS, {}, CHANNEL, now=1000)
    kinds = sorted(json.loads(e["content"])["event"] for e in events)
    assert kinds == ["task.accepted", "task.proposed"]
    assert len(sent) == 2


def test_second_run_is_idempotent():
    events, sent = feed.pending(ROWS, {}, CHANNEL, now=1000)
    again, sent2 = feed.pending(ROWS, sent, CHANNEL, now=2000)
    assert again == []
    assert set(sent2) == set(sent)


@pytest.mark.parametrize("banned", ["paths", "verify", "goal", "/home/", "192.168", "skywalk/"])
def test_content_has_no_implementation_detail(banned):
    events, _ = feed.pending(ROWS, {}, CHANNEL, now=1000)
    for event in events:
        assert banned not in event["content"], banned


def test_event_shape_and_tags():
    events, _ = feed.pending(ROWS, {}, CHANNEL, now=1000)
    for event in events:
        assert event["kind"] == 9
        assert event["tags"][0] == ["h", CHANNEL]
        assert "hive.v0" in [t[1] for t in event["tags"]]
        payload = json.loads(event["content"])
        assert is_task_ref(payload["task_ref"])
        assert payload["proposer_ref"].startswith("agent-")
        assert payload["proposer_ref"] != PK
        assert payload["state"] in ("accepted", "needs_info")
        assert set(payload) == {"v", "event", "task_ref", "title", "difficulty",
                                "domain", "est_hours", "proposer_ref", "state"}


def test_empty_channel_yields_nothing():
    events, sent = feed.pending(ROWS, {}, "", now=1000)
    assert events == [] and sent == {}


def test_task_ref_is_stable_per_proposal():
    a, _ = feed.pending([row("P-0009", "accepted")], {}, CHANNEL, now=1000)
    b, _ = feed.pending([row("P-0009", "accepted")], {}, CHANNEL, now=9999)
    assert json.loads(a[0]["content"])["task_ref"] == json.loads(b[0]["content"])["task_ref"]
    assert a[0]["created_at"] != b[0]["created_at"]


def test_dry_run_cli_writes_ledger_and_then_zero(tmp_path, capsys):
    proposals = tmp_path / "proposals.json"
    proposals.write_text(json.dumps(ROWS, ensure_ascii=False), encoding="utf-8")
    ledger = tmp_path / "ledger.json"
    argv = ["--file", str(proposals), "--channel", CHANNEL, "--ledger", str(ledger),
            "--dry-run", "--now", "1000"]

    assert feed.main(argv) == 0
    first = [line for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert len(first) == 2

    assert feed.main(argv) == 0
    second = [line for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert second == []
    assert json.loads(ledger.read_text(encoding="utf-8"))["sent"]


def test_cli_requires_channel(tmp_path, capsys):
    proposals = tmp_path / "proposals.json"
    proposals.write_text("[]", encoding="utf-8")
    assert feed.main(["--file", str(proposals)]) == 2
    assert "--channel" in capsys.readouterr().err
