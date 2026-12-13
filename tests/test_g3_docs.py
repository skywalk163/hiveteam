# -*- coding: utf-8 -*-
"""T-0833 验收：文档判据（存在 / 索引行 / 悬空链接 / 泄漏）+ 三个反例。

跑法：python3 -m pytest -q tests/test_g3_docs.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_checker(root=None):
    cmd = [sys.executable, str(ROOT / "scripts" / "g3_docs_check.py")]
    if root:
        cmd += ["--root", str(root)]
    return subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True, timeout=120)


def test_docs_check_green():
    r = run_checker()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "文档判据：全过" in r.stdout


def copy_docs(tmp: Path):
    """把真实 docs/ 复制到临时树（索引里的路径断言得在原位置成立才公平）。"""
    dst = tmp / "docs"
    dst.mkdir()
    for name in ("G3索引.md", "MCP接入.md", "AgentCLI接入.md", "安全模型.md",
                 "G3一致性报告-v0.md", "G3门禁记录-v0.md", "g3-文档整理.md"):
        shutil.copy(ROOT / "docs" / name, dst / name)
    return dst


def test_missing_card_row_is_red():
    tmp = Path(tempfile.mkdtemp(prefix="g3docs-row-"))
    try:
        docs = copy_docs(tmp)
        index = docs / "G3索引.md"
        lines = [l for l in index.read_text(encoding="utf-8").splitlines()
                 if not l.startswith("| T-0828 ")]
        index.write_text("\n".join(lines) + "\n", encoding="utf-8")
        r = run_checker(tmp)
        assert r.returncode == 1
        assert "缺 T-0828" in r.stdout
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_dangling_link_is_red_with_source_line():
    tmp = Path(tempfile.mkdtemp(prefix="g3docs-link-"))
    try:
        docs = copy_docs(tmp)
        bad = docs / "G3一致性报告-v0.md"
        bad.write_text(bad.read_text(encoding="utf-8") +
                       "\n[悬空](这个文件不存在-v0.md)\n", encoding="utf-8")
        r = run_checker(tmp)
        assert r.returncode == 1
        assert "G3一致性报告-v0.md" in r.stdout and "悬空链接" in r.stdout
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_leak_is_red():
    tmp = Path(tempfile.mkdtemp(prefix="g3docs-leak-"))
    try:
        docs = copy_docs(tmp)
        leak = docs / "G3一致性报告-v0.md"
        leak.write_text(leak.read_text(encoding="utf-8") +
                        "\n示例路径：/Users/someone/repo\n", encoding="utf-8")
        r = run_checker(tmp)
        assert r.returncode == 1
        assert "含 /Users/" in r.stdout
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
