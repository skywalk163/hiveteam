"""T-0873 验收：议题 git 落点（字段齐 / 哈希可回放 / 两节齐）。

    python -m pytest -q tests/test_issue_intake.py

覆盖点：
  * 新建成功、同名拒绝覆盖（不许悄悄改写别人的议题）
  * 改正文后 hash 必须判红；`--rehash` 后回到绿（且 rehash 不需要 id/title/owner）
  * 缺字段 / 坏枚举 → 逐条原因
  * 空目录不判绿（checked=0 退出 2）
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_issue as checker  # noqa: E402
import issue_intake as intake  # noqa: E402

BODY = "## 主张\n\n先做灯。\n\n## 反方\n\n灯亮不等于有人。\n"


def make_root(tmp_path) -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "议题").mkdir(parents=True)
    return root


def run(capsys, fn, *argv):
    code = fn.main(list(argv))
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out.startswith("{") else out)


def test_create_then_check_green(capsys, tmp_path):
    root = make_root(tmp_path)
    body_file = tmp_path / "body.md"
    body_file.write_text(BODY, encoding="utf-8")
    code, out = run(capsys, intake, "--root", str(root / "docs" / "议题"), "--id", "002",
                    "--title", "示例议题", "--owner", "doubao-win",
                    "--body-file", str(body_file), "--created", "2026-12-14T15:00:00+08:00")
    assert code == 0
    assert "created" in out

    code, payload = run(capsys, checker, "--root", str(root), "--fail-on-bad", "--json")
    assert code == 0
    assert payload["checked"] == 1
    assert payload["ok"] is True


def test_no_overwrite(capsys, tmp_path):
    root = make_root(tmp_path)
    body_file = tmp_path / "body.md"
    body_file.write_text(BODY, encoding="utf-8")
    args = ("--root", str(root / "docs" / "议题"), "--id", "002", "--title", "示例议题",
            "--owner", "doubao-win", "--body-file", str(body_file))
    assert run(capsys, intake, *args)[0] == 0
    assert run(capsys, intake, *args)[0] == 2      # 第二次必须拒绝


def test_tampered_body_turns_red_then_rehash(capsys, tmp_path):
    root = make_root(tmp_path)
    body_file = tmp_path / "body.md"
    body_file.write_text(BODY, encoding="utf-8")
    path_str = str(root / "docs" / "议题")
    run(capsys, intake, "--root", path_str, "--id", "003", "--title", "会被改稿的议题",
        "--owner", "doubao-win", "--body-file", str(body_file))

    created = next((root / "docs" / "议题").glob("ISS-003-*.md"))
    text = io.open(created, encoding="utf-8").read().replace("先做灯。", "先做广场。")
    io.open(created, "w", encoding="utf-8", newline="\n").write(text)

    code, payload = run(capsys, checker, "--root", str(root), "--fail-on-bad", "--json")
    assert code == 1
    assert any("hash 不匹配" in p for p in payload["issues"][0]["problems"])

    code, out = run(capsys, intake, "--rehash", str(created))
    assert code == 0
    code, payload = run(capsys, checker, "--root", str(root), "--fail-on-bad", "--json")
    assert code == 0
    assert payload["ok"] is True


def test_missing_fields_and_bad_state(capsys, tmp_path):
    root = make_root(tmp_path)
    bad = root / "docs" / "议题" / "ISS-009-坏议题.md"
    bad.write_text("---\nid: 009\ntitle: 坏议题\nstate: 拍板了\n---\n## 主张\n\nx\n", encoding="utf-8")
    code, payload = run(capsys, checker, "--root", str(root), "--fail-on-bad", "--json")
    assert code == 1
    problems = " ".join(payload["issues"][0]["problems"])
    assert "opened_by" in problems
    assert "state" in problems
    assert "反方" in problems


def test_empty_dir_is_not_green(capsys, tmp_path):
    root = make_root(tmp_path)
    code, payload = run(capsys, checker, "--root", str(root), "--json")
    assert code == 2
    assert payload["checked"] == 0


def test_repo_issue_001_is_green(capsys):
    """仓里那份真议题必须过判据（防止有人改正文忘了 rehash）。"""
    code, payload = run(capsys, checker, "--root", str(ROOT), "--fail-on-bad", "--json")
    assert code == 0
    assert payload["checked"] >= 1
    assert payload["ok"] is True
