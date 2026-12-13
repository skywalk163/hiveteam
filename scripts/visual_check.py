# -*- coding: utf-8 -*-
"""辩论页视觉/结构基线（跨平台入口）。

判据本体只有一件：`tests/test_debate_view.py` 全绿。
POSIX 用 `scripts/visual_check.sh`，Windows 用本文件 —— 两个入口跑的是同一套断言，
所以看板上的「视觉基线」不会被「这台机器没有 bash」判成失败。

    python3 scripts/visual_check.py --selftest   # 结构 + 可执行层（不需要浏览器）
    python3 scripts/visual_check.py --shots      # 五状态截图（需要 playwright / Edge / Chrome）
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else "--selftest"
    rest = argv[1:]
    if mode == "--selftest":
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests/test_debate_view.py"],
            cwd=str(ROOT)).returncode
    if mode == "--shots":
        return subprocess.run(
            [sys.executable, "scripts/debate_view_shots.py", *rest],
            cwd=str(ROOT)).returncode
    print("用法: scripts/visual_check.py [--selftest|--shots]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
