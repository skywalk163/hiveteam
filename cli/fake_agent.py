#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""假 CLI：只给 `join.py --selftest` 与测试用。

行为（做得很笨，正好用来测 worker loop）：
  * 从 stdin 读 prompt（prompt_mode=stdin）；
  * 如果 prompt 里有 `写文件: <name>`，就在当前目录写这个文件，内容是 `# <name>`；
  * 打印一行 `fake-agent done`，退出 0；
  * 环境里有 `FAKE_AGENT_FAIL=1` → 打印 `FAKE_AUTH_FAIL` 并退 3（模拟认证失败）；
  * 环境里有 `FAKE_AGENT_SLEEP=<sec>` → 睡这么久（模拟超时，被 worker 杀进程组）。
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path


def main() -> int:
    if os.environ.get("FAKE_AGENT_SLEEP"):
        time.sleep(float(os.environ["FAKE_AGENT_SLEEP"]))
    prompt = sys.stdin.read()
    if os.environ.get("FAKE_AGENT_FAIL"):
        print("FAKE_AUTH_FAIL: not logged in", flush=True)
        return 3
    for name in re.findall(r"写文件[:：]\s*([A-Za-z0-9_.\-/]+)", prompt):
        target = Path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# %s\n" % target.name, encoding="utf-8")
        print("fake-agent wrote %s" % name, flush=True)
    print("fake-agent done", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
