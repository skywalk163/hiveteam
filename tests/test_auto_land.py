#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0752 受限自动合入：七条护栏、审计、熔断、三层回滚的回归测试。

这些测试只在本机临时 git 仓里跑，不连 relay、不动真实协调仓、不写 main。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))

import auto_land as al  # noqa: E402


# --------------------------------------------------------------------------- #
# 夹具：一个真 git 仓（main 有基线，task 分支加文件）
# --------------------------------------------------------------------------- #
def _git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo)] + list(args),
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "tester")
    (path / "docs").mkdir()
    (path / "docs" / "a.md").write_text("base\n", encoding="utf-8")
    (path / "web").mkdir()
    (path / "web" / "x.html").write_text("<html></html>\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    _git(path, "checkout", "-q", "-b", "task/T-9001")
    (path / "docs" / "b.md").write_text("hello\nworld\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "feat: docs")
    _git(path, "checkout", "-q", "main")
    return path


def _head(repo, ref="task/T-9001"):
    return _git(repo, "rev-parse", ref)


def _card(**extra):
    card = {
        "id": "T-9001",
        "state": "submitted",
        "paths": ["docs", "web"],
        "fence": 1,
        "auto-land": "allow",
        "auto-land.paths": ["docs/"],
        "open": "true",
    }
    card.update(extra)
    return card


def _result(repo, **extra):
    result = {
        "task": "T-9001",
        "status": "done",
        "agent": "agent-x",
        "branch": "task/T-9001",
        "head": _head(repo),
        "base": "main",
        "fence": 1,
        "lease_id": "lease-1",
        "verify": [{"cmd": "bash scripts/p5_submission_check.sh", "code": 0}],
    }
    result.update(extra)
    return result


def _lander(tmp_path, repo, **kw):
    return al.AutoLander(hive_dir=tmp_path / "hive", repo=repo,
                         breaker=kw.pop("breaker", None),
                         audit=kw.pop("audit", None),
                         land_cmd=kw.pop("land_cmd", None))


def _guards(decision):
    return {g.name: g for g in decision.guards}


# --------------------------------------------------------------------------- #
# 卡面策略
# --------------------------------------------------------------------------- #
def test_policy_defaults_closed():
    policy = al.CardPolicy.from_card({"id": "T-1"})
    assert policy.allow is False
    assert policy.paths == []
    assert policy.max_lines == al.DEFAULT_MAX_LINES
    assert policy.max_files == al.DEFAULT_MAX_FILES


def test_policy_allow_and_limits():
    policy = al.CardPolicy.from_card({
        "id": "T-1", "auto-land": "allow",
        "auto-land.paths": ["docs/", "web/**"],
        "auto-land.max_lines": "50", "auto-land.max_files": "3",
        "paths": ["docs"],
    })
    assert policy.allow is True
    assert policy.paths == ["docs", "web/**"]
    assert policy.max_lines == 50 and policy.max_files == 3
    assert policy.card_paths == ["docs"]


def test_parse_card_frontmatter_reads_lists_and_scalars():
    text = ("---\nid: T-1\npaths:\n  - docs\n  - web\nauto-land: allow\n"
            "auto-land.paths:\n  - docs/\n---\n正文\n")
    data = al.parse_card_frontmatter(text)
    assert data["id"] == "T-1"
    assert data["paths"] == ["docs", "web"]
    assert data["auto-land"] == "allow"
    assert data["auto-land.paths"] == ["docs/"]


# --------------------------------------------------------------------------- #
# 七条护栏逐条
# --------------------------------------------------------------------------- #
def test_guard_card_absent_means_manual(tmp_path, repo):
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(**{"auto-land": ""}), result=_result(repo), claim={})
    assert decision.allow is False
    assert _guards(decision)["card"].ok is False
    assert "缺省人工" in decision.summary()


def test_guard_verify_red_rejects(tmp_path, repo):
    result = _result(repo, verify=[{"cmd": "bash x.sh", "code": 1}])
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(), result=result, claim={})
    assert decision.allow is False
    assert _guards(decision)["verify"].ok is False


def test_guard_fencing_stale_rejects(tmp_path, repo):
    result = _result(repo, fence=0)
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(fence=2), result=result, claim={})
    assert decision.allow is False
    assert "租约" in _guards(decision)["fencing"].detail


def test_guard_fencing_lease_mismatch_rejects(tmp_path, repo):
    result = _result(repo, lease_id="old-lease")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(), result=result, claim={"lease_id": "new-lease"})
    assert decision.allow is False
    assert "lease_id" in _guards(decision)["fencing"].detail


def test_guard_paths_denies_hive_py(tmp_path, repo):
    # 在 task 分支上动 hive.py
    _git(repo, "checkout", "-q", "task/T-9001")
    (repo / "hive.py").write_text("# hacked\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "touch hive.py")
    _git(repo, "checkout", "-q", "main")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(**{"auto-land.paths": ["hive.py", "docs/"]}),
        result=_result(repo), claim={})
    assert decision.allow is False
    assert _guards(decision)["paths"].ok is False
    assert "hive.py" in _guards(decision)["paths"].detail


def test_guard_size_rejects_too_many_files(tmp_path, repo):
    _git(repo, "checkout", "-q", "task/T-9001")
    for i in range(3):
        (repo / "docs" / ("extra%d.md" % i)).write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "many")
    _git(repo, "checkout", "-q", "main")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(**{"auto-land.max_files": "2"}),
        result=_result(repo), claim={})
    assert decision.allow is False
    assert "文件数" in _guards(decision)["size"].detail


def test_guard_size_rejects_too_many_lines(tmp_path, repo):
    _git(repo, "checkout", "-q", "task/T-9001")
    (repo / "docs" / "big.md").write_text("line\n" * 300, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "big")
    _git(repo, "checkout", "-q", "main")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(**{"auto-land.max_lines": "50"}),
        result=_result(repo), claim={})
    assert decision.allow is False
    assert "行" in _guards(decision)["size"].detail


def test_guard_intent_outside_declared_paths(tmp_path, repo):
    # 卡只允许 docs/，但分支动了 web/
    _git(repo, "checkout", "-q", "task/T-9001")
    (repo / "web" / "x.html").write_text("<html>changed</html>\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "web change")
    _git(repo, "checkout", "-q", "main")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(), result=_result(repo), claim={})
    assert decision.allow is False
    assert _guards(decision)["intent"].ok is False
    assert "auto-land.paths" in _guards(decision)["intent"].detail


def test_guard_intent_requires_declared_paths(tmp_path, repo):
    card = _card()
    card.pop("auto-land.paths")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=card, result=_result(repo), claim={})
    assert decision.allow is False
    assert "没有声明" in _guards(decision)["intent"].detail


def test_all_guards_pass(tmp_path, repo):
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(), result=_result(repo), claim={})
    assert decision.allow is True, decision.summary()
    assert all(g.ok for g in decision.guards)


def test_global_switch_off_rejects(tmp_path, repo, monkeypatch):
    monkeypatch.setenv("HIVE_AUTO_LAND", "0")
    decision = _lander(tmp_path, repo).evaluate(
        "T-9001", card=_card(), result=_result(repo), claim={})
    assert decision.allow is False
    assert any("全局" in r for r in decision.reasons)


# --------------------------------------------------------------------------- #
# 熔断
# --------------------------------------------------------------------------- #
def test_breaker_degrades_after_revert_streak(tmp_path):
    store = al.BreakerStore(tmp_path / "b.json", revert_streak=2)
    assert store.check("agent-x").ok is True
    store.note_revert("agent-x")
    assert store.check("agent-x").ok is True
    store.note_revert("agent-x")
    assert store.is_degraded("agent-x") is True
    assert store.check("agent-x").ok is False


def test_breaker_reports_threshold(tmp_path):
    store = al.BreakerStore(tmp_path / "b.json", report_threshold=2)
    store.note_report("agent-x")
    assert store.is_degraded("agent-x") is False
    store.note_report("agent-x")
    assert store.is_degraded("agent-x") is True


def test_breaker_recover_requires_human(tmp_path):
    store = al.BreakerStore(tmp_path / "b.json", revert_streak=1)
    store.note_revert("agent-x")
    with pytest.raises(PermissionError):
        store.recover("agent-x")
    row = store.recover("agent-x", by_human=True)
    assert row["degraded"] is False
    assert store.check("agent-x").ok is True


def test_degraded_agent_cannot_auto_land(tmp_path, repo):
    store = al.BreakerStore(tmp_path / "b.json", revert_streak=1)
    store.note_revert("agent-x")
    decision = _lander(tmp_path, repo, breaker=store).evaluate(
        "T-9001", card=_card(), result=_result(repo), claim={})
    assert decision.allow is False
    assert _guards(decision)["breaker"].ok is False


# --------------------------------------------------------------------------- #
# 审计 + 执行 + 回滚
# --------------------------------------------------------------------------- #
def test_apply_dry_run_does_not_call_land(tmp_path, repo):
    calls = []

    def fake_land(cmd, **kw):
        calls.append(cmd)
        raise AssertionError("dry-run 不该跑 land")

    lander = _lander(tmp_path, repo)
    decision = lander.evaluate("T-9001", card=_card(), result=_result(repo), claim={})
    payload = lander.apply("T-9001", decision=decision, dry_run=True)
    assert payload["dry_run"] is True and payload["landed"] is False
    assert calls == []


def test_apply_writes_audit_and_notifies_breaker(tmp_path, repo, monkeypatch):
    audit = al.AuditLog(tmp_path / "audit.jsonl")
    store = al.BreakerStore(tmp_path / "b.json", revert_streak=2)
    store.note_revert("agent-x")     # 1 次：还没降级，成功后应清零

    class Proc:
        returncode = 0
        stdout = "T-9001  已合入并关闭 [ff]  branch=task/T-9001\n".encode("utf-8")
        stderr = b""

    real_run = al.subprocess.run        # 只假 hive land，git diff 仍走真 git

    def fake_run(cmd, *a, **k):
        if "land" in [str(x) for x in cmd]:
            return Proc()
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(al.subprocess, "run", fake_run)
    lander = _lander(tmp_path, repo, breaker=store, audit=audit)
    decision = lander.evaluate("T-9001", card=_card(), result=_result(repo), claim={})
    payload = lander.apply("T-9001", decision=decision, result=_result(repo))

    assert payload["landed"] is True
    assert payload["commit"] == _head(repo)
    records = audit.tail(5)
    assert len(records) == 1
    record = records[0]
    assert record["type"] == "card.landed"
    assert record["task"] == "T-9001"
    assert record["commit"] == _head(repo)
    assert record["revert"] == "git revert " + _head(repo)
    assert any(g["guard"] == "paths" for g in record["guards"])
    assert record["snapshot"]["policy"]["allow"] is True
    assert store.state("agent-x")["revert_streak"] == 0


def test_apply_refuses_when_guard_fails(tmp_path, repo):
    lander = _lander(tmp_path, repo)
    decision = lander.evaluate("T-9001", card=_card(**{"auto-land": ""}),
                               result=_result(repo), claim={})
    payload = lander.apply("T-9001", decision=decision)
    assert payload["landed"] is False
    assert "decision" in payload


def test_audit_tail_survives_broken_lines(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text('{"type": "card.landed", "task": "T-1"}\nnot json\n', encoding="utf-8")
    rows = al.AuditLog(path).tail(10)
    assert len(rows) == 1 and rows[0]["task"] == "T-1"


def test_load_card_from_coordinator(tmp_path):
    hive = tmp_path / "hive"
    (hive / "tasks" / "proj").mkdir(parents=True)
    (hive / "tasks" / "proj" / "T-9001.md").write_text(
        "---\nid: T-9001\npaths:\n  - docs\nauto-land: allow\n"
        "auto-land.paths:\n  - docs/\n---\n正文\n", encoding="utf-8")
    card = al.load_card(hive, "T-9001")
    assert card["id"] == "T-9001"
    assert card["auto-land"] == "allow"
    assert card["auto-land.paths"] == ["docs/"]
    with pytest.raises(FileNotFoundError):
        al.load_card(hive, "T-0000")
