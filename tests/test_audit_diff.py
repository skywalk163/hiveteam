# -*- coding: utf-8 -*-
"""T-0762：交付审计 + 证据复现验收。

判据（卡面）：
  * 五条规则各就位：越界 / 敏感文件 / 空交付 fail，超体量与意图不符 warn；
  * `audit.json` schema 固定；
  * 干净重跑同一 commit → 同一 `diff_hash`；
  * 篡改 `log_hash` 后 `replay_verify.sh` 非零退出。
"""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import audit_diff as ad  # noqa: E402
import replay_verify as rv  # noqa: E402


def git(repo, *args):
    proc = subprocess.run(["git"] + list(args), cwd=str(repo), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("base\n", encoding="utf-8")
    (root / "scripts" / "keep.py").write_text("x = 1\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    base = git(root, "rev-parse", "HEAD")
    return root, base


def commit_file(repo, path, text, message="change"):
    target = Path(repo) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def test_pass_case(repo):
    root, base = repo
    head = commit_file(root, "docs/b.md", "hello\n")
    result, evidence = ad.audit(str(root), base, head, paths=["docs"], needs=["docs"],
                                max_files=8, max_lines=200)
    assert result["verdict"] == "pass", result["checks"]
    assert [c["name"] for c in result["checks"]] == ["paths", "size", "intent", "sensitive", "non_empty"]
    assert set(evidence) >= {"base_commit", "commit", "diff_hash", "files", "lines"}
    assert evidence["diff_hash"]


def test_out_of_scope_is_fail(repo):
    root, base = repo
    head = commit_file(root, "scripts/hack.py", "print(1)\n")
    result, _ = ad.audit(str(root), base, head, paths=["docs"], needs=["docs"])
    assert result["verdict"] == "fail"
    assert any(c["name"] == "paths" and c["verdict"] == "fail" for c in result["checks"])


def test_sensitive_file_is_fail(repo):
    root, base = repo
    head = commit_file(root, "docs/secret.key", "k\n")
    result, _ = ad.audit(str(root), base, head, paths=["docs"])
    assert result["verdict"] == "fail"
    assert any(c["name"] == "sensitive" and c["verdict"] == "fail" for c in result["checks"])


def test_empty_diff_is_fail(repo):
    root, base = repo
    result, _ = ad.audit(str(root), base, base, paths=["docs"])
    assert result["verdict"] == "fail"
    assert any(c["name"] == "non_empty" for c in result["checks"])


def test_size_over_declared_is_warn(repo):
    root, base = repo
    head = commit_file(root, "docs/big.md", "\n".join("line %d" % i for i in range(50)) + "\n")
    result, _ = ad.audit(str(root), base, head, paths=["docs"], max_lines=5)
    assert result["verdict"] == "warn"
    assert any(c["name"] == "size" and c["verdict"] == "warn" for c in result["checks"])


def test_intent_mismatch_is_warn(repo):
    root, base = repo
    head = commit_file(root, "tests/test_x.py", "def test_x():\n    assert True\n")
    result, _ = ad.audit(str(root), base, head, paths=["tests"], needs=["docs"])
    assert result["verdict"] == "warn"
    assert any(c["name"] == "intent" and c["verdict"] == "warn" for c in result["checks"])


def test_diff_hash_is_stable_across_runs(repo):
    root, base = repo
    head = commit_file(root, "docs/c.md", "abc\n")
    first = ad.diff_hash(str(root), base, head)
    time.sleep(0.05)
    second = ad.diff_hash(str(root), base, head)
    assert first == second


def test_llm_disabled_by_default(repo, monkeypatch):
    root, base = repo
    head = commit_file(root, "docs/d.md", "d\n")
    monkeypatch.setattr(ad.shutil, "which", lambda _name: None)
    result, _ = ad.audit(str(root), base, head, paths=["docs"], llm=True)
    assert result["llm"]["enabled"] is False
    assert "未启用" in result["llm"]["note"]
    assert result["verdict"] == "pass"  # 摘要不影响判定


def test_normalize_log_removes_noise_but_keeps_verdict_words():
    a = "[hive 12:00:01] ran in 3.21s at C:\\tmp\\x\n19 passed"
    b = "[hive 23:59:59] ran in 88.00s at /tmp/y\n19 passed"
    assert ad.normalize_log(a) == ad.normalize_log(b)
    assert ad.hash_log(a) == ad.hash_log(b)
    assert ad.hash_log(a) != ad.hash_log(a.replace("passed", "failed"))


def test_replay_passes_on_intact_evidence(repo, tmp_path, capsys):
    root, base = repo
    head = commit_file(root, "docs/e.md", "e\n")
    result, evidence = ad.audit(str(root), base, head, paths=["docs"], needs=["docs"])
    logs, codes = ad.run_verify(str(root), ["python -c \"print('19 passed')\""])
    evidence["verify"] = ["python -c \"print('19 passed')\""]
    evidence["log_hashes"] = dict((cmd, info["hash"]) for cmd, info in logs.items())
    evidence_path = tmp_path / "evidence.json"
    ad.write_json(evidence_path, evidence)

    code, problems = rv.replay(str(root), json.loads(evidence_path.read_text(encoding="utf-8")))
    assert code == 0, problems


def test_replay_detects_tampered_log_hash(repo, tmp_path):
    root, base = repo
    head = commit_file(root, "docs/f.md", "f\n")
    _result, evidence = ad.audit(str(root), base, head, paths=["docs"])
    cmd = "python -c \"print('19 passed')\""
    logs, _ = ad.run_verify(str(root), [cmd])
    evidence["verify"] = [cmd]
    evidence["log_hashes"] = {cmd: logs[cmd]["hash"]}
    evidence["log_hashes"][cmd] = "0" * 64  # 篡改
    code, problems = rv.replay(str(root), evidence)
    assert code == 1
    assert any("log_hash" in p for p in problems)


def test_replay_detects_tampered_diff_hash(repo):
    root, base = repo
    head = commit_file(root, "docs/g.md", "g\n")
    _result, evidence = ad.audit(str(root), base, head, paths=["docs"])
    evidence["diff_hash"] = "f" * 64
    code, problems = rv.replay(str(root), evidence)
    assert code == 1
    assert any("diff_hash" in p for p in problems)


def test_cli_writes_audit_and_evidence(repo, tmp_path):
    root, base = repo
    head = commit_file(root, "docs/h.md", "h\n")
    out = tmp_path / "results" / "ht_test" / "audit.json"
    code = ad.main(["--repo", str(root), "--base", base, "--commit", head,
                    "--task-ref", "ht_test", "--paths", "docs", "--needs", "docs",
                    "--out", str(out)])
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["verdict"] == "pass"
    assert "generated_at" in payload
    assert (out.parent / "evidence.json").exists()
