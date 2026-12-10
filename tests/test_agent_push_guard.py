#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0752 交付物 1：外部 agent 写入面护栏（pre-receive）回归测试。

只在本机临时 git 仓里跑，不连 relay、不动真实协调仓。
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import agent_push_guard as g  # noqa: E402

GUARD = ROOT / "scripts" / "agent_push_guard.py"
ZERO = "0" * 40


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
    (path / "tasks").mkdir()
    (path / "tasks" / "hiveteam").mkdir()
    (path / "tasks" / "hiveteam" / "T-9001.md").write_text("card\n", encoding="utf-8")
    (path / "tasks" / "hiveteam" / "T-9002.md").write_text("card\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    _git(path, "checkout", "-q", "-b", "task/T-9001")
    (path / "docs" / "b.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "feat: docs")
    _git(path, "checkout", "-q", "main")
    return path


def _branch_sha(repo, ref="task/T-9001"):
    return _git(repo, "rev-parse", ref)


def _commit_on(repo, branch, files):
    """在 branch 上追加一个提交，files = {相对路径: 内容}。"""
    _git(repo, "checkout", "-q", branch)
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "chore: touch " + ",".join(sorted(files)))
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return sha


def _run_hook(repo, stdin_text, role="agent"):
    env = dict(os.environ, HIVE_PUSH_ROLE=role, HIVE_PUSH_REPO=str(repo),
               PYTHONIOENCODING="utf-8")
    return subprocess.run([sys.executable, str(GUARD)], input=stdin_text, text=True,
                          encoding="utf-8", capture_output=True, env=env)


# --------------------------------------------------------------------------- #
# 规则 1：main / 非 task 分支一律拒
# --------------------------------------------------------------------------- #
def test_agent_cannot_push_main(repo):
    v = g.evaluate(str(repo), [(ZERO, _branch_sha(repo), "refs/heads/main")])[0]
    assert v.allow is False and "main" in v.reason


def test_agent_cannot_push_other_refs(repo):
    v = g.evaluate(str(repo), [(ZERO, _branch_sha(repo), "refs/heads/feature/x")])[0]
    assert v.allow is False and "refs/heads/task/" in v.reason


def test_human_role_passes_main(repo):
    v = g.evaluate(str(repo), [(ZERO, _branch_sha(repo), "refs/heads/main")], role="human")[0]
    assert v.allow is True


# --------------------------------------------------------------------------- #
# 规则 2：删分支 / 动别人的卡
# --------------------------------------------------------------------------- #
def test_agent_cannot_delete_branch(repo):
    v = g.evaluate(str(repo), [(_branch_sha(repo), ZERO, "refs/heads/task/T-9001")])[0]
    assert v.allow is False and "删除" in v.reason


def test_agent_cannot_touch_other_card(repo):
    sha = _commit_on(repo, "task/T-9001", {"tasks/hiveteam/T-9002.md": "hack\n"})
    # 分支名是 T-9007，改动却落在 T-9002 的卡上
    _git(repo, "branch", "task/T-9007", sha)
    v = g.evaluate(str(repo), [(ZERO, sha, "refs/heads/task/T-9007")])[0]
    assert v.allow is False and "别人的任务卡" in v.reason


def test_agent_can_touch_own_card(repo):
    base = _branch_sha(repo)
    sha = _commit_on(repo, "task/T-9001", {"tasks/hiveteam/T-9001.md": "owner: agent-x\n"})
    v = g.evaluate(str(repo), [(base, sha, "refs/heads/task/T-9001")])[0]
    assert v.allow is True


# --------------------------------------------------------------------------- #
# 规则 3：硬禁区
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", [
    "hive.py", "deploy/compose.yml", ".github/workflows/ci.yml",
    "scripts/p5_final_check.sh", "bridge/hive_buzz_bridge.py",
])
def test_hard_deny_paths(repo, path):
    base = _branch_sha(repo)
    sha = _commit_on(repo, "task/T-9001", {path: "x\n"})
    v = g.evaluate(str(repo), [(base, sha, "refs/heads/task/T-9001")])[0]
    assert v.allow is False and "硬禁区" in v.reason


# --------------------------------------------------------------------------- #
# 规则 4：单次只推一个 ref + 空改动
# --------------------------------------------------------------------------- #
def test_multi_ref_rejected(repo):
    sha = _branch_sha(repo)
    verdicts = g.evaluate(str(repo), [(ZERO, sha, "refs/heads/task/T-9001"),
                                      (ZERO, sha, "refs/heads/task/T-9002")])
    assert len(verdicts) == 2
    assert all(v.allow is False for v in verdicts)
    assert "1 个 ref" in verdicts[0].reason


def test_empty_change_rejected(repo):
    main_sha = _git(repo, "rev-parse", "main")
    v = g.evaluate(str(repo), [(main_sha, main_sha, "refs/heads/task/T-9001")])[0]
    assert v.allow is False and "空改动" in v.reason


def test_normal_task_branch_allowed(repo):
    v = g.evaluate(str(repo), [(ZERO, _branch_sha(repo), "refs/heads/task/T-9001")])[0]
    assert v.allow is True and "docs/b.md" not in v.reason


# --------------------------------------------------------------------------- #
# 端到端：stdin 协议 + 退出码
# --------------------------------------------------------------------------- #
def test_hook_exit_0_on_good_push(repo):
    line = "%s %s refs/heads/task/T-9001\n" % (ZERO, _branch_sha(repo))
    proc = _run_hook(repo, line)
    assert proc.returncode == 0, proc.stderr
    assert "[ALLOW]" in proc.stdout


def test_hook_exit_1_on_main_push(repo):
    line = "%s %s refs/heads/main\n" % (ZERO, _branch_sha(repo))
    proc = _run_hook(repo, line)
    assert proc.returncode == 1
    assert "[DENY]" in proc.stdout
    assert "hive submit" in proc.stderr


def test_hook_ignores_malformed_lines(repo):
    proc = _run_hook(repo, "garbage\n")
    assert proc.returncode == 0


def test_hook_human_role_allows_main(repo):
    line = "%s %s refs/heads/main\n" % (ZERO, _branch_sha(repo))
    proc = _run_hook(repo, line, role="human")
    assert proc.returncode == 0 and "[ALLOW]" in proc.stdout
