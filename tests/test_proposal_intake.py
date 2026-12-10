# -*- coding: utf-8 -*-
"""T-0758：提案闸门（六道）验收。

判据（卡面）：
  * 六组 fixtures → accepted / rejected / rejected / rejected / needs_info / merged
  * 被拒原因是人话（含字段名与期望值），不是栈回溯
  * 离线可跑（`--check --dir <fixtures>`，不联网）
"""

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "scripts"))

import proposal_intake as pi  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "proposals"
CASES = {
    "01_normal": "accepted",
    "02_no_verify": "rejected",
    "03_inline_python": "rejected",
    "04_danger_path": "rejected",
    "05_oversize": "needs_info",
    "06_duplicate": "merged",
}


def _case(name):
    case = FIXTURES / name
    proposal = json.loads((case / "proposal.json").read_text(encoding="utf-8"))
    repo = pi.load_fixture_repo(case / "repo.json")
    existing = None
    if (case / "existing.json").exists():
        existing = json.loads((case / "existing.json").read_text(encoding="utf-8"))
    return proposal, repo, existing


@pytest.mark.parametrize("name,expected", sorted(CASES.items()))
def test_fixture_status(name, expected):
    proposal, repo, existing = _case(name)
    verdict = pi.screen(proposal, repo, existing, {"proposers": {}}, now=pi.dt.date(2026, 12, 10))
    assert verdict["status"] == expected, verdict["reasons"]


@pytest.mark.parametrize("name,expected", sorted(CASES.items()))
def test_reasons_are_human_readable(name, expected):
    proposal, repo, existing = _case(name)
    verdict = pi.screen(proposal, repo, existing, {"proposers": {}}, now=pi.dt.date(2026, 12, 10))
    if expected == "accepted":
        assert verdict["reasons"] == []
        assert "hive task new" in verdict["suggested"]
        return
    assert verdict["reasons"], "被拒必须给理由"
    for reason in verdict["reasons"]:
        assert "Traceback" not in reason and "Error" not in reason
        assert "闸门" in reason or "字段" in reason


def test_missing_base_commit_rejected():
    proposal, repo, _ = _case("01_normal")
    proposal["base_commit"] = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    verdict = pi.screen(proposal, repo, None, {}, now=pi.dt.date(2026, 12, 10))
    assert verdict["status"] == "rejected"
    assert "base_commit" in verdict["reasons"][0]


def test_verify_redirection_rejected():
    proposal, repo, _ = _case("01_normal")
    proposal["verify"] = ["bash scripts/p5_submission_check.sh > /dev/null"]
    verdict = pi.screen(proposal, repo, None, {}, now=pi.dt.date(2026, 12, 10))
    assert verdict["status"] == "rejected"
    assert "重定向" in verdict["reasons"][0]


def test_verify_path_must_exist_in_base():
    proposal, repo, _ = _case("01_normal")
    proposal["verify"] = ["bash scripts/never_seen.sh"]
    verdict = pi.screen(proposal, repo, None, {}, now=pi.dt.date(2026, 12, 10))
    assert verdict["status"] == "rejected"
    assert "不存在" in verdict["reasons"][0]


def test_verify_pytest_module_form_allowed():
    proposal, repo, _ = _case("01_normal")
    proposal["verify"] = ["python -m pytest -q tests/test_public_projection.py"]
    verdict = pi.screen(proposal, repo, None, {}, now=pi.dt.date(2026, 12, 10))
    assert verdict["status"] == "accepted", verdict["reasons"]


@pytest.mark.parametrize("path", [
    "deploy/golive.sh", ".github/workflows/ci.yml", "bridge/hive_buzz_bridge.py",
    "scripts/proposal_intake.py", "docs/../hive.py", "/etc/passwd",
])
def test_path_whitelist_denies_governance(path):
    ok, why = pi.path_status(path)
    assert not ok and why


@pytest.mark.parametrize("path", ["docs", "docs/for-agents.md", "client/README.md", "tests/fixtures"])
def test_path_whitelist_allows_selfhost(path):
    ok, _ = pi.path_status(path)
    assert ok


def test_quota_three_then_one_after_two_rejects():
    proposal, repo, _ = _case("01_normal")
    day = pi.dt.date(2026, 12, 10)
    week = pi.week_key(day)
    pk = proposal["proposer"]
    quota = {"proposers": {pk: {"week": week, "used": 3, "rejected": 0}}}
    verdict = pi.screen(proposal, repo, None, quota, now=day)
    assert verdict["status"] == "rejected"
    assert "上限 3 张" in verdict["reasons"][0]

    quota = {"proposers": {pk: {"week": week, "used": 1, "rejected": 2}}}
    verdict = pi.screen(proposal, repo, None, quota, now=day)
    assert verdict["status"] == "rejected"
    assert "上限 1 张" in verdict["reasons"][0]


def test_quota_resets_next_week():
    proposal, repo, _ = _case("01_normal")
    quota = {"proposers": {proposal["proposer"]: {"week": "2026-W49", "used": 3, "rejected": 0}}}
    verdict = pi.screen(proposal, repo, None, quota, now=pi.dt.date(2026, 12, 10))
    assert verdict["status"] == "accepted", verdict["reasons"]


def test_bump_quota_counts_rejections():
    proposal, repo, _ = _case("01_normal")
    quota = pi.bump_quota({"proposers": {}}, proposal, "rejected", pi.dt.date(2026, 12, 10))
    entry = quota["proposers"][proposal["proposer"]]
    assert entry["used"] == 1 and entry["rejected"] == 1
    quota = pi.bump_quota(quota, proposal, "accepted", pi.dt.date(2026, 12, 10))
    entry = quota["proposers"][proposal["proposer"]]
    assert entry["used"] == 2 and entry["rejected"] == 1


def test_cli_dir_check_reports_all_cases(capsys):
    code = pi.main(["--dir", str(FIXTURES), "--json", "--now", "2026-12-10"])
    payload = json.loads(capsys.readouterr().out)
    got = dict((row["case"], row["status"]) for row in payload)
    assert got == CASES
    assert code == 1  # 有 rejected/needs_info 就非零，方便主控当面拦下


def test_cli_single_file_without_repo_is_usage_error():
    with pytest.raises(SystemExit) as exc:
        pi.main(["--file", str(FIXTURES / "01_normal" / "proposal.json"), "--json", "--now", "2026-12-10"])
    assert exc.value.code == 2
