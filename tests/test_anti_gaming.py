"""反刷检测（T-0764）：担保链 / 互刷闭环 / 秒交 / 举报接线 / 熔断。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures" / "anti_gaming"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "bridge"))

import anti_gaming as ag  # noqa: E402
import auto_land  # noqa: E402


def read(name):
    return ag.load_jsonl(FIX / name)


def run_cli(*args):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "anti_gaming.py")] + list(args),
                          capture_output=True, text=True, encoding="utf-8", env=env)


# --------------------------------------------------------------------------- #
# 三组 fixtures
# --------------------------------------------------------------------------- #
def test_normal_five_agents_no_flag():
    payload = ag.classify(read("landings_normal.jsonl"), read("guarantees_normal.jsonl"))
    assert payload["flagged"] == []
    assert payload["cycle_pairs"] == []
    assert all(row["flags"] == [] for row in payload["agents"].values())
    assert len(payload["agents"]) == 5


def test_mutual_loop_flags_both_sides_only():
    payload = ag.classify(read("landings_mutual.jsonl"), read("guarantees_mutual.jsonl"))
    assert payload["flagged"] == ["m-alice", "m-bob"]
    assert payload["agents"]["m-carol"]["flags"] == []
    pair = payload["cycle_pairs"][0]
    assert pair["pair"] == ["m-alice", "m-bob"]
    assert pair["sample"] == 6 and pair["mutual"] == 6
    assert pair["ratio"] == 1.0
    assert any("相互担保" in reason for reason in payload["agents"]["m-alice"]["reasons"])


def test_fast_streak_flags_only_the_rusher():
    payload = ag.classify(read("landings_fast.jsonl"), [])
    assert payload["flagged"] == ["f-dash"]
    assert payload["agents"]["f-slow"]["flags"] == []
    assert any("连续 5 张 low" in reason for reason in payload["agents"]["f-dash"]["reasons"])


def test_fast_needs_three_in_a_row():
    rows = read("landings_fast.jsonl")[:2]
    payload = ag.classify(rows, [])
    assert payload["flagged"] == []
    assert payload["agents"]["f-dash"]["flags"] == ["fast"]


# --------------------------------------------------------------------------- #
# 阈值与误伤
# --------------------------------------------------------------------------- #
def test_cycle_sample_below_floor_not_flagged():
    rows = read("landings_mutual.jsonl")[:3]
    payload = ag.classify(rows, read("guarantees_mutual.jsonl"))
    assert payload["flagged"] == []


def test_cycle_ratio_below_threshold_not_flagged():
    rows = read("landings_mutual.jsonl")
    rows.append({"task": "T-0918", "agent": "m-alice", "requester": "human-mo",
                 "difficulty": "normal", "duration_sec": 5400,
                 "at": "2026-12-03T16:00:00+0800"})
    payload = ag.classify(rows, read("guarantees_mutual.jsonl"))
    # 6/7 ≈ 0.857 仍 > 0.6，说明阈值判定按占比而非绝对量
    assert payload["flagged"] == ["m-alice", "m-bob"]

    strict = ag.classify(rows, read("guarantees_mutual.jsonl"), ratio=0.95)
    assert strict["flagged"] == []


def test_one_way_guarantee_is_not_a_cycle():
    edges = [{"from": "a", "to": "b"}, {"from": "b", "to": "c"}, {"from": "c", "to": "a"}]
    assert ag.closed_pairs(ag.load_guarantees(edges)) == {}


def test_high_score_agent_not_flagged_by_normal_work():
    rows = read("landings_normal.jsonl")
    payload = ag.classify(rows, read("guarantees_normal.jsonl"))
    best = max(payload["agents"].items(), key=lambda kv: sum(
        1 for item in ag.normalize_landings(rows) if item["agent"] == kv[0]))
    assert best[0] == "agent-apollo"
    assert best[1]["flags"] == []


# --------------------------------------------------------------------------- #
# 举报接线
# --------------------------------------------------------------------------- #
def _members():
    return json.loads((FIX / "members.json").read_text(encoding="utf-8"))


def test_report_event_id_and_kind_filter():
    events = read("reports.jsonl")
    good = events[0]
    assert ag.is_report_event(good)
    assert ag.report_event_id(good)  # 缺 id 也能算出稳定 id
    assert not ag.is_report_event(events[-1])  # kind 1 不是举报
    tampered = dict(good, id="f" * 64)
    assert not ag.is_report_event(tampered)


def test_ingest_reports_counts_into_breaker(tmp_path):
    breaker = auto_land.BreakerStore(tmp_path / "breaker.json", report_threshold=3)
    result = ag.ingest_reports(read("reports.jsonl"), _members(), breaker,
                               seen_path=tmp_path / "seen.json")
    assert result["counted"] == {"f-dash": 3}
    assert result["skipped"]["invalid"] == 1
    assert result["degraded"] == ["f-dash"]
    assert breaker.is_degraded("f-dash")
    assert breaker.report_count("f-dash") == 3


def test_ingest_reports_dedupes_by_event_id(tmp_path):
    breaker = auto_land.BreakerStore(tmp_path / "breaker.json", report_threshold=5)
    seen = tmp_path / "seen.json"
    first = ag.ingest_reports(read("reports.jsonl"), _members(), breaker, seen_path=seen)
    second = ag.ingest_reports(read("reports.jsonl"), _members(), breaker, seen_path=seen)
    assert first["counted"] == {"f-dash": 3}
    assert second["counted"] == {}
    assert second["skipped"]["duplicate"] == 3
    assert breaker.report_count("f-dash") == 3


def test_unknown_member_report_skipped(tmp_path):
    breaker = auto_land.BreakerStore(tmp_path / "breaker.json")
    result = ag.ingest_reports(read("reports.jsonl"), {}, breaker)
    assert result["counted"] == {}
    assert result["skipped"]["unknown_member"] == 3


# --------------------------------------------------------------------------- #
# 熔断与 auto_land
# --------------------------------------------------------------------------- #
def _git(repo, *args, env=None):
    proc = subprocess.run(["git", "-C", str(repo)] + list(args), capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env=env)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _repo_with_two_commits(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
    _git(repo, "init", "-q", "-b", "main", env=env)
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "-A", env=env)
    _git(repo, "commit", "-qm", "base", env=env)
    base = _git(repo, "rev-parse", "HEAD", env=env)
    (repo / "docs" / "b.md").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "-A", env=env)
    _git(repo, "commit", "-qm", "head", env=env)
    head = _git(repo, "rev-parse", "HEAD", env=env)
    return repo, base, head


def _decision(tmp_path, breaker):
    repo, base, head = _repo_with_two_commits(tmp_path)
    lander = auto_land.AutoLander(hive_dir=tmp_path, repo=repo, breaker=breaker)
    card = {"id": "T-0931", "paths": ["docs"], "auto-land": "allow",
            "auto-land.paths": "docs", "fence": 1}
    result = {"status": "done", "agent": "f-dash", "branch": "task/T-0931",
              "base": base, "head": head, "fence": 1,
              "verify": [{"cmd": "pytest -q", "code": 0}]}
    return lander, lander.evaluate("T-0931", card=card, result=result, claim={})


def test_clean_breaker_allows_auto_land(tmp_path):
    breaker = auto_land.BreakerStore(tmp_path / "breaker.json", report_threshold=3)
    lander, decision = _decision(tmp_path, breaker)
    assert decision.allow is True, decision.reasons
    assert lander.apply("T-0931", decision=decision, dry_run=True)["dry_run"] is True


def test_degraded_agent_is_sent_back_to_human(tmp_path):
    breaker = auto_land.BreakerStore(tmp_path / "breaker.json", report_threshold=3)
    ag.ingest_reports(read("reports.jsonl"), _members(), breaker,
                      seen_path=tmp_path / "seen.json")
    assert breaker.is_degraded("f-dash")
    lander, decision = _decision(tmp_path, breaker)
    assert decision.allow is False
    assert any("降级" in reason or "举报" in reason for reason in decision.reasons)
    out = lander.apply("T-0931", decision=decision, dry_run=True)
    assert out["landed"] is False
    assert out["decision"]["allow"] is False


def test_recovery_requires_human_key(tmp_path):
    breaker = auto_land.BreakerStore(tmp_path / "breaker.json", report_threshold=1)
    breaker.note_report("f-dash")
    with pytest.raises(PermissionError):
        breaker.recover("f-dash")
    row = breaker.recover("f-dash", by_human=True)
    assert row["degraded"] is False
    assert breaker.report_count("f-dash") == 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_cli_report_exit_codes(tmp_path):
    clean = run_cli("--json", "report", "--landings", str(FIX / "landings_normal.jsonl"),
                    "--guarantees", str(FIX / "guarantees_normal.jsonl"))
    assert clean.returncode == 0, clean.stderr
    assert json.loads(clean.stdout)["flagged"] == []

    dirty = run_cli("--json", "report", "--landings", str(FIX / "landings_mutual.jsonl"),
                    "--guarantees", str(FIX / "guarantees_mutual.jsonl"),
                    "--out", str(tmp_path / "report.json"))
    assert dirty.returncode == 3, dirty.stderr
    assert json.loads(dirty.stdout)["flagged"] == ["m-alice", "m-bob"]
    assert json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))["schema"] == ag.SCHEMA


def test_cli_reports_degrades(tmp_path):
    out = run_cli("--json", "reports", "--reports", str(FIX / "reports.jsonl"),
                  "--members", str(FIX / "members.json"),
                  "--breaker", str(tmp_path / "breaker.json"),
                  "--seen", str(tmp_path / "seen.json"),
                  "--report-threshold", "3")
    assert out.returncode == 0, out.stderr
    payload = json.loads(out.stdout)
    assert payload["counted"] == {"f-dash": 3}
    assert payload["degraded"] == ["f-dash"]
