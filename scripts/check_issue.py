#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""议题校验（T-0873）：`docs/议题/ISS-*.md` 的字段、哈希、两节是否都站得住。

判什么（任一不过即判红）：
  1. front-matter 字段齐：id / title / state / opened_by / created / tags / hash
  2. `hash` 与正文重算一致（正文被改过却没 `--rehash` → 这里必须红）
  3. 正文含 `## 主张` 与 `## 反方` 两节
  4. `state` 在 open / adjudicated / archived 之内

输出 `{"checked":N,"issues":[{path, problems:[...]}],"ok":bool}`；
`--fail-on-bad` 时有问题退出 1，扫不到任何议题退出 2（空目录不许判绿）。
"""

import argparse
import hashlib
import json
import os
import re
import sys

STATES = ("open", "adjudicated", "archived")
REQUIRED = ("id", "title", "state", "opened_by", "created", "tags", "hash")


def body_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def split_doc(text):
    if not text.startswith("---"):
        return None, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, text
    body = parts[2][1:] if parts[2].startswith("\n") else parts[2]
    return parts[1], body


def field(fm, key):
    for ln in fm.splitlines():
        if ln.startswith(key + ":"):
            return ln[len(key) + 1:].strip()
    return ""


def check_file(path):
    problems = []
    with open(path, "rb") as f:
        raw = f.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ["不是 UTF-8 文本"]
    fm, body = split_doc(text)
    if fm is None:
        return ["没有 front-matter（--- ... ---）"]

    for key in REQUIRED:
        if not field(fm, key):
            problems.append("front-matter 缺 `%s`" % key)

    state = field(fm, "state")
    if state and state not in STATES:
        problems.append("`state=%s` 不在枚举 %s 内" % (state, "/".join(STATES)))

    declared = field(fm, "hash")
    if declared and declared != body_hash(body):
        problems.append("hash 不匹配：声明 %s，正文实际 %s（改过正文就 `--rehash`）"
                        % (declared, body_hash(body)))

    for need in ("## 主张", "## 反方"):
        if not re.search(r"^%s" % re.escape(need), body, re.M):
            problems.append("正文缺小节 `%s`" % need)

    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description="议题校验")
    ap.add_argument("--root", default=".", help="仓库根（扫其下 docs/议题）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    ap.add_argument("--fail-on-bad", action="store_true", help="有问题即退出 1")
    args = ap.parse_args(argv)

    issue_dir = os.path.join(args.root, "docs", "议题")
    if not os.path.isdir(issue_dir):
        print(json.dumps({"error": "找不到 %s" % issue_dir, "checked": 0}, ensure_ascii=False))
        return 2

    files = sorted(f for f in os.listdir(issue_dir) if f.startswith("ISS-") and f.endswith(".md"))
    if not files:
        print(json.dumps({"error": "目录里没有任何 ISS-*.md", "checked": 0}, ensure_ascii=False))
        return 2

    issues = []
    for name in files:
        problems = check_file(os.path.join(issue_dir, name))
        if problems:
            issues.append({"path": name, "problems": problems})

    payload = {"checked": len(files), "issues": issues, "ok": not issues}
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    if issues and args.fail_on_bad:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
