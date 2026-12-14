#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""议席文档判据（hiveteam G4 讨论轮）。

一张席位的产物必须满足：五节齐全、每节有实质字数、没有占位话、引用仓库里
真实存在的路径。判据是「一条命令 PASS/FAIL」，不接受「人看一眼还行」。

用法：
    python3 scripts/check_discussion.py docs/讨论/G4-A-方向取舍.md
    python3 scripts/check_discussion.py docs/G4-计划-定稿.md --min-refs 6 --require-token 首批

退出码：0 = PASS，2 = FAIL（逐条打印原因），1 = 用法/文件错误。
"""

import argparse
import os
import re
import sys

# 节名（允许带编号，如「## 3. 结论」）与最低字数
REQUIRED = [
    ("结论", 60),
    ("论证", 240),
    ("判据", 100),
    ("风险", 100),
    ("证据", 50),
]

PLACEHOLDERS = ["TODO", "TBD", "待补", "待填", "待定", "XXX", "占位", "略过"]

REF_RE = re.compile(
    r"(?:docs|scripts|tests|web|comms|bridge|governance|contracts|deploy|mcp)"
    r"/[^\s`'\"()\[\]<>，。、；：）】*|]+"
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    if not raw:
        return None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def split_sections(text):
    """按 `## 标题` 切节；标题允许形如「2.1 结论」「结论」。
    同名节重复出现时字数累加（允许分节展开）。"""
    sections, cur, buf = {}, None, []
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*#*\s*$", line)
        if m and not line.startswith("###"):
            if cur:
                sections[cur] = sections.get(cur, "") + "\n".join(buf)
            cur, buf = m.group(1).strip(), []
        elif cur:
            buf.append(line)
    if cur:
        sections[cur] = sections.get(cur, "") + "\n".join(buf)
    return {k: v.strip() for k, v in sections.items()}


def find_section(sections, name):
    for key, body in sections.items():
        stripped = re.sub(r"^[\d\.\s、]+", "", key)
        if stripped.startswith(name) or name in stripped:
            return body
    return None


def collect_refs(text):
    """返回 (路径, 所在行)。提「还没建的文件」时，同一行里写「（新增）」即可豁免存在性检查。"""
    refs = []
    seen = set()
    for line in text.splitlines():
        for m in REF_RE.finditer(line):
            token = m.group(0).rstrip(".,;:")
            token = token.replace("\\", "/")
            token = token.rstrip("）)】]")
            if token and token not in seen:
                seen.add(token)
                refs.append((token, line))
    return refs


def main():
    _safe_stdout()
    ap = argparse.ArgumentParser(description="hiveteam 议席文档判据")
    ap.add_argument("path", help="被检查的 markdown 文件")
    ap.add_argument("--min-refs", type=int, default=3, help="至少引用多少个仓内已存在路径")
    ap.add_argument("--min-total", type=int, default=800, help="正文最少字符数（去空白）")
    ap.add_argument("--require-token", default="", help="正文必须包含的字样（如「首批」）")
    args = ap.parse_args()

    if not os.path.exists(args.path):
        print("[FAIL] 文件不存在: %s" % args.path)
        return 1

    text = read_text(args.path)
    if not text:
        print("[FAIL] 文件为空或不是可识别的文本编码: %s" % args.path)
        return 2

    problems = []
    sections = split_sections(text)

    # 1) 五节齐全 + 字数
    for name, minimum in REQUIRED:
        body = find_section(sections, name)
        if body is None:
            problems.append("缺小节「## %s」（五个必备小节：%s）" % (name, "、".join(n for n, _ in REQUIRED)))
            continue
        n = len(re.sub(r"\s", "", body))
        if n < minimum:
            problems.append("小节「%s」只有 %d 字，至少要 %d 字" % (name, n, minimum))

    # 2) 占位话
    for word in PLACEHOLDERS:
        if word in text:
            problems.append("出现占位/敷衍字样「%s」，要么写完要么删掉" % word)

    # 3) 总字数
    total = len(re.sub(r"\s", "", text))
    if total < args.min_total:
        problems.append("正文只有 %d 字，至少要 %d 字" % (total, args.min_total))

    # 4) 引用必须真实存在（相对仓库根）
    refs = collect_refs(text)
    missing, ok_refs = [], []
    for ref, line in refs:
        if "*" in ref or "<" in ref:
            continue
        if os.path.exists(os.path.join(ROOT, ref)):
            ok_refs.append(ref)
        elif "新增" in line:
            continue
        else:
            missing.append(ref)
    if missing:
        problems.append("引用了仓库里不存在的路径（%d 处）: %s" % (len(missing), ", ".join(missing[:8])))
    if len(ok_refs) < args.min_refs:
        problems.append("有效引用只有 %d 处，至少要 %d 处（要指到真文件，不要写泛称）" % (len(ok_refs), args.min_refs))

    # 5) 必须包含的字样
    if args.require_token and args.require_token not in text:
        problems.append("正文必须出现「%s」" % args.require_token)

    if problems:
        print("[FAIL] %s" % args.path)
        for p in problems:
            print("  - " + p)
        return 2

    print(
        "[PASS] %s | 五节齐全 | %d 字 | 有效引用 %d 处 | 节字数 %s"
        % (
            args.path,
            total,
            len(ok_refs),
            " ".join("%s=%d" % (n, len(re.sub(r"\s", "", find_section(sections, n) or ""))) for n, _ in REQUIRED),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
