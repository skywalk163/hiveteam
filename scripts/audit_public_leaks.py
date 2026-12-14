#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公开投影漏卡审计（T-0870）。

干什么：把**协调仓里的卡面**逐张过一遍 `public_projection.assert_public`，回答一个
问题——「还有哪些卡上不了公开看板，为什么」。命中分两桶：

  * `title` 桶：标题级泄露。这类卡会**整卡被隔离**（`meta.projection_skipped[]`），
    看板上直接消失，所以必须归零。
  * `detail` 桶：正文类泄露，只影响 `/api/card/<id>` 的展开（详情已被
    `detail_truncated:true` 桩住）。如实登记即可，逐卡再修。

判据：`--fail-on-title` 时 title 桶非空 → 退出码 1；否则 0。扫不动 / 参数错 → 2。

用法：
    python scripts/audit_public_leaks.py --root <协调仓根> --json
    python scripts/audit_public_leaks.py --root . --json --fail-on-title

为什么不一并把标题洗成占位符：`public_projection.py` 的 docstring 与
`tests/test_public_projection.py::test_leaks_raise` 明确要求 fail closed，
静默替换会破坏那条不变量。该收的是那张卡，不是看板。
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import public_projection as pp  # noqa: E402


def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def read_text(path):
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def split_front_matter(text):
    """返回 (front_matter_lines, body)。没有 front matter 时返回 ([], text)。"""
    if not text.startswith("---"):
        return [], text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return [], text
    return parts[1].splitlines(), parts[2]


def field(fm_lines, key):
    for ln in fm_lines:
        if ln.startswith(key + ":"):
            return ln[len(key) + 1:].strip()
    return ""


def list_field(fm_lines, key):
    """读 `key:` 下的 `- item` 列表。"""
    out, inside = [], False
    for ln in fm_lines:
        if ln.startswith(key + ":"):
            inside = True
            continue
        if inside:
            stripped = ln.strip()
            if stripped.startswith("- "):
                out.append(stripped[2:].strip())
            elif stripped and not ln.startswith(" "):
                break
    return out


def scan_cards(root):
    tasks_dir = os.path.join(root, "tasks")
    scanned = 0
    title_hits, detail_hits = [], []
    for dirpath, _dirnames, filenames in os.walk(tasks_dir):
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            path = os.path.join(dirpath, name)
            text = read_text(path)
            if text is None:
                continue
            scanned += 1
            fm, _body = split_front_matter(text)
            tid = field(fm, "id") or os.path.splitext(name)[0]
            title = field(fm, "title")

            if title:
                try:
                    pp.assert_public({"title": title}, "title")
                except pp.PublicLeakError as exc:
                    title_hits.append({"id": tid, "reason": str(exc)})

            detail_probe = {
                "verify": list_field(fm, "verify"),
                "paths": list_field(fm, "paths"),
            }
            try:
                pp.assert_public(detail_probe, "detail")
            except pp.PublicLeakError as exc:
                detail_hits.append({"id": tid, "reason": str(exc)})

    # results/*.json 的 verify tail 也会经详情接口展开，一并扫
    results_dir = os.path.join(root, "results")
    if os.path.isdir(results_dir):
        for name in sorted(os.listdir(results_dir)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(results_dir, name)
            try:
                with open(path, "rb") as f:
                    data = json.loads(f.read().decode("utf-8-sig"))
            except (OSError, ValueError):
                continue
            tails = []
            for item in data.get("verify") or []:
                if isinstance(item, dict):
                    tails.extend(str(t) for t in (item.get("tail") or []) if isinstance(t, str))
            if not tails:
                continue
            try:
                pp.assert_public(tails, "results." + name + ".tail")
            except pp.PublicLeakError as exc:
                tid = str(data.get("task") or os.path.splitext(name)[0])
                if not any(h["id"] == tid for h in detail_hits):
                    detail_hits.append({"id": tid, "reason": str(exc)})

    return scanned, title_hits, detail_hits


def main(argv=None):
    _safe_stdout()
    ap = argparse.ArgumentParser(description="公开投影漏卡审计")
    ap.add_argument("--root", default=".", help="协调仓根（含 tasks/ 与 results/）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    ap.add_argument("--fail-on-title", action="store_true", help="title 桶非空即退出码 1")
    ap.add_argument("--raw", action="store_true", help="保留命中原样（默认把路径/机器名洗成 [已脱敏]，避免报告自己成为泄露源）")
    ap.add_argument("--brief", action="store_true", help="只留「命中位置 + 类别」，丢掉片段（报告可安全入库）")
    args = ap.parse_args(argv)

    root = os.path.abspath(args.root)
    if not os.path.isdir(os.path.join(root, "tasks")):
        print(json.dumps({"error": "找不到 %s/tasks" % root}, ensure_ascii=False))
        return 2

    scanned, title_hits, detail_hits = scan_cards(root)
    if not args.raw:
        for bucket in (title_hits, detail_hits):
            for hit in bucket:
                if args.brief:
                    hit["reason"] = hit["reason"].split("：")[0]
                else:
                    hit["reason"] = pp.sanitize_text(hit["reason"])
    payload = {
        "root": root if args.raw else "<协调仓根>",
        "scanned": scanned,
        "title": title_hits,
        "detail": detail_hits,
        "title_total": len(title_hits),
        "detail_total": len(detail_hits),
    }
    if not args.json and not sys.stdout.isatty():
        pass
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    if args.fail_on_title and title_hits:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
