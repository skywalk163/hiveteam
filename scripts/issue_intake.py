#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""议题落盘（D2 起点，T-0873）：把一份 markdown 变成 `docs/议题/ISS-<编号>-<标题>.md`。

约定（见 `docs/议题/README.md`）：
  * 文件名 `ISS-<三位编号>-<短标题>.md`，编号单调递增、不复用；
  * front-matter 必有 `id / title / state / opened_by / created / tags / hash`；
  * `hash` = 正文（front-matter 之后所有字节）的 sha256 前 16 位。

两条硬规矩：
  1. **不覆盖**已存在的同名文件（要改请走人，不是走脚本）；
  2. 改正文后 `hash` 不会自动重算，必须显式 `--rehash`——自动修会把「有人改过稿」这件事抹掉。

退出码：0 成功，2 目标已存在/参数不足，1 其他失败。
"""

import argparse
import hashlib
import io
import os
import re
import sys
from datetime import datetime, timedelta, timezone

STATES = ("open", "adjudicated", "archived")
TZ8 = timezone(timedelta(hours=8))


def body_hash(text):
    """正文（front-matter 之后的字节）的 sha256 前 16 位。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def split_doc(text):
    if not text.startswith("---"):
        return None, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return None, text
    body = parts[2][1:] if parts[2].startswith("\n") else parts[2]
    return parts[1], body


def slugify(title, limit=24):
    slug = re.sub(r"[\s/\\:*?\"<>|]+", "-", str(title).strip())
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    return slug[:limit] or "issue"


def build(issue_id, title, owner, body, tags, created=None):
    created = created or datetime.now(TZ8).replace(microsecond=0).isoformat()
    tag_text = ", ".join(str(t) for t in tags) if tags else ""
    head = "\n".join([
        "---",
        "id: %s" % issue_id,
        "title: %s" % title,
        "state: open",
        "opened_by: %s" % owner,
        "created: %s" % created,
        "tags: [%s]" % tag_text,
        "hash: %s" % body_hash(body),
        "---",
    ])
    return head + "\n" + body


def write_issue(root, issue_id, title, owner, body, tags, slug=None, created=None):
    path = os.path.join(root, "ISS-%03d-%s.md" % (int(issue_id), slug or slugify(title)))
    if os.path.exists(path):
        raise FileExistsError(path)
    text = build("%03d" % int(issue_id), title, owner, body, tags, created)
    os.makedirs(root, exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def rehash(path):
    text = io.open(path, encoding="utf-8").read()
    fm, body = split_doc(text)
    if fm is None:
        raise ValueError("没有 front-matter：%s" % path)
    lines = [ln for ln in fm.splitlines() if not ln.startswith("hash:")]
    new_fm = "\n".join(lines + ["hash: " + body_hash(body)])
    io.open(path, "w", encoding="utf-8", newline="\n").write("---" + new_fm + "---" + body)
    return body_hash(body)


def main(argv=None):
    ap = argparse.ArgumentParser(description="议题落盘（ISS-xxx.md）")
    ap.add_argument("--root", default="docs/议题", help="议题目录，默认 docs/议题")
    ap.add_argument("--id", default="", help="三位编号，如 002（--rehash 时可省）")
    ap.add_argument("--title", default="", help="议题标题（--rehash 时可省）")
    ap.add_argument("--owner", default="", help="opened_by（--rehash 时可省）")
    ap.add_argument("--body-file", default="", help="正文文件；不给则从 stdin 读")
    ap.add_argument("--slug", default="", help="文件名里的短标题，默认由 title 生成")
    ap.add_argument("--tags", default="", help="逗号分隔")
    ap.add_argument("--created", default="", help="覆盖 created（测试用）")
    ap.add_argument("--rehash", default="", help="对既有议题重算 hash（必须显式给路径）")
    args = ap.parse_args(argv)

    if args.rehash:
        try:
            digest = rehash(args.rehash)
        except (OSError, ValueError) as exc:
            print("重算失败：%s" % exc)
            return 1
        print("rehashed %s -> %s" % (args.rehash, digest))
        return 0

    if not (args.id and args.title and args.owner):
        print("建新议题必须给 --id / --title / --owner（只有 --rehash 可省）")
        return 2

    if args.body_file:
        body = io.open(args.body_file, encoding="utf-8").read()
    else:
        body = sys.stdin.read()
    if not body.strip():
        print("正文为空：先写内容，再落盘")
        return 2

    tags = [t.strip() for t in args.tags.split(",") if t.strip()]
    try:
        path = write_issue(args.root, args.id, args.title, args.owner, body, tags,
                           slug=args.slug or None, created=args.created or None)
    except FileExistsError as exc:
        print("拒绝覆盖已存在的议题：%s" % exc)
        return 2
    print("created %s (hash %s)" % (path, body_hash(body)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
