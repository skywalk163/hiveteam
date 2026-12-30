"""T-1707：hiveteam 桥接版本号 +0.0.1（0.8.0 → 0.8.1）一致性守卫。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "bridge" / "hive_buzz_bridge.py"
EXPECTED = "0.8.1"


def test_bridge_version_constant():
    text = BRIDGE.read_text(encoding="utf-8")
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert m, "bridge/hive_buzz_bridge.py 里找不到 VERSION 常量"
    assert m.group(1) == EXPECTED


def test_bridge_cli_version_output():
    proc = subprocess.run(
        [sys.executable, str(BRIDGE), "--version"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED in proc.stdout, proc.stdout


def test_changelog_top_entry():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"^##\s+(\d{4}-\d{2}-\d{2})（(.+?)）\s*$", text, re.MULTILINE)
    assert m, "CHANGELOG 顶部找不到日期条目"
    assert m.group(1) == "2026-12-30"
    assert "0.8.1" in m.group(2) and "收官发布" in m.group(2)
    # 历史 2026-12-16 条目仍在
    assert "## 2026-12-16" in text
