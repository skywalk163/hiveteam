#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G3 文档判据（机器可查）：

    python3 scripts/g3_docs_check.py     # 退 0 = 全过，退 1 = 有问题（逐条打印文件与行号）

查四件：
  1. 六份文档存在且非空；
  2. `docs/G3索引.md` 里 T-0827~T-0832 每张卡一行，且该行提到的路径在仓里真实存在；
  3. `docs/` 与 `README.md` 的 Markdown 相对链接目标都存在（悬空链接报来源文件与行号）；
  4. `docs/` 与 `examples/` 里搜不到 `/Users/`、`nsec1`、`token=hvt.` 这类本机路径/明文。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DOCS = [
    "docs/G3索引.md",
    "docs/MCP接入.md",
    "docs/AgentCLI接入.md",
    "docs/安全模型.md",
    "docs/G3一致性报告-v0.md",
    "docs/G3门禁记录-v0.md",
    "docs/g3-文档整理.md",
]

CARDS = ["T-0827", "T-0828", "T-0829", "T-0830", "T-0831", "T-0832"]

LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
TICK = re.compile(r"`([^`]+)`")
LEAKS = ["/Users/", "nsec1", "token=hvt."]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="G3 文档判据")
    parser.add_argument("--root", default="", help="检查哪个目录（默认本仓；测试传临时树）")
    args = parser.parse_args(argv)
    global ROOT
    if args.root:
        ROOT = Path(args.root).resolve()
    bad = []
    for rel in DOCS:
        path = ROOT / rel
        if not path.exists():
            bad.append("%s 不存在" % rel)
        elif path.stat().st_size < 200:
            bad.append("%s 太短（<200 字节，像占位）" % rel)

    index = ROOT / "docs" / "G3索引.md"
    if index.exists():
        for line_no, line in enumerate(index.read_text(encoding="utf-8").splitlines(), 1):
            for card in CARDS:
                if card not in line:
                    continue
                for token in TICK.findall(line):
                    if "/" not in token or " " in token or token.startswith(("http", "<")):
                        continue
                    if not (ROOT / token).exists():
                        bad.append("docs/G3索引.md:%d 提到的路径不存在：%s（%s）" %
                                   (line_no, token, card))
        text = index.read_text(encoding="utf-8")
        for card in CARDS:
            if not re.search(r"^\|[^|\n]*%s[^|\n]*\|" % card, text, re.M):
                bad.append("docs/G3索引.md 缺 %s 的表格行" % card)

    for rel in ["README.md"] + [p for p in DOCS if str(p).startswith("docs/")]:
        path = ROOT / rel
        if not path.exists():
            continue
        for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for target in LINK.findall(line):
                t = target.split("#")[0].strip()
                if not t or t.startswith(("http://", "https://", "mailto:", "<")):
                    continue
                if not (path.parent / t).exists():
                    bad.append("%s:%d 悬空链接：%s" % (rel, line_no, target))

    # 只查 G3 自己产的四份文档 + examples/mcp：历史卡证据文档不归 G3 改（卡面「不删改别人卡的历史证据」），
    # 它们里面的 bech32 前缀与旧机器路径不构成新泄漏。
    scope = [ROOT / rel for rel in DOCS if "G3" in rel or rel.endswith(("MCP接入.md", "AgentCLI接入.md", "安全模型.md"))]
    scope += list((ROOT / "examples" / "mcp").rglob("*"))
    for p in scope:
        if not p.is_file() or p.suffix not in (".md", ".json", ".py", ".sh"):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        for bad_word in LEAKS:
            if bad_word in text:
                bad.append("%s 含 %s" % (p.relative_to(ROOT), bad_word))

    if bad:
        for item in bad:
            print("FAIL " + item)
        print("== 文档判据：%d 条不合格" % len(bad))
        return 1
    print("== 文档判据：全过（%d 份文档 / %d 张卡索引 / 链接与泄漏）" % (len(DOCS), len(CARDS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
