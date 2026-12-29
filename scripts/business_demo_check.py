#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-1402：离线业务 demo_ref 检查（纯标准库，只读）。

扫描协调仓 `tasks/**/*.md` 的 FDE 卡 `demo_ref`：
  * 按 `business_view.classify_demo_ref` 分类形状（url / path / empty / invalid）；
  * `--root` 给定时检查相对路径在仓库里是否存在（不存在标 missing）；
  * `--probe` 时对 URL 做 HEAD 探测（2s 超时，失败只标 unreachable 不抛异常；默认关闭）；
  * 输出清单（卡号 / ref / kind / ok / reason），`--json` 结构化；
  * 有 invalid 或（--root 下）missing 时，`--check` 返回非零退出码。

用法：
  python scripts/business_demo_check.py [--hive-dir <协调仓>] [--root <目录>] [--json] [--probe] [--check]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

try:
    import business_view as bv
except ImportError:  # pragma: no cover - 直接运行 scripts/ 下脚本
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import business_view as bv


def _parse_front_matter(text: str) -> dict:
    lines = (text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^([A-Za-z0-9_]+):\s*(.*)$", line)
        if not m:
            continue
        val = m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[m.group(1)] = val
    return out


def _iter_task_cards(hive_dir: Path):
    task_dir = hive_dir / "tasks"
    if not task_dir.is_dir():
        return []
    rows = []
    for path in sorted(task_dir.rglob("*.md")):
        if "archive" in path.parts:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm = _parse_front_matter(text)
        if not fm or "demo_ref" not in fm:
            continue
        rows.append((fm.get("id") or path.stem, fm.get("demo_ref") or "", fm))
    rows.sort(key=lambda r: r[0])
    return rows


def _probe_url(url: str) -> bool:
    try:
        req = urllib.request.Request(url, method="HEAD",
                                     headers={"User-Agent": "hiveteam-demo-check/1.0"})
        with urllib.request.urlopen(req, timeout=2) as resp:
            code = getattr(resp, "status", 200) or 200
            return 200 <= int(code) < 400
    except Exception:  # noqa: BLE001 - 探测失败只标 unreachable，不抛异常
        return False


def check_demos(hive_dir, root="", probe=False) -> dict:
    """扫描并分类全部 FDE 卡 demo_ref，返回结构化结果。"""
    base = Path(hive_dir) if hive_dir else Path(".")
    root_path = Path(root) if root else None
    items = []
    for tid, raw, _fm in _iter_task_cards(base):
        info = bv.classify_demo_ref(raw)
        ok = bool(info.get("shape_ok"))
        reason = str(info.get("reason") or "")
        kind = str(info.get("kind") or "invalid")
        if kind == "path" and root_path is not None:
            target = root_path / raw.strip()
            if not target.exists():
                ok = False
                reason = "missing"
        if kind == "url" and probe and ok:
            if not _probe_url(raw.strip()):
                ok = False
                reason = "unreachable"
        items.append({
            "id": tid,
            "demo_ref": raw,
            "kind": kind,
            "ok": ok,
            "reason": reason,
        })
    invalid = sum(1 for x in items if x["kind"] == "invalid")
    missing = sum(1 for x in items if x["reason"] == "missing")
    return {
        "hive_dir": str(base),
        "root": str(root or ""),
        "items": items,
        "summary": {
            "total": len(items),
            "ok": sum(1 for x in items if x["ok"]),
            "invalid": invalid,
            "missing": missing,
            "empty": sum(1 for x in items if x["kind"] == "empty"),
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线检查 FDE 卡的 demo_ref 可用性（只读）")
    parser.add_argument("--hive-dir", default=os.environ.get("HIVE_DIR") or ".",
                        help="协调仓根目录（默认 $HIVE_DIR 或当前目录）")
    parser.add_argument("--root", default="", help="仓库根目录：校验相对路径 demo_ref 是否存在")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    parser.add_argument("--probe", action="store_true", help="对 URL 做 HEAD 探测（默认关闭）")
    parser.add_argument("--check", action="store_true", help="有 invalid 或 missing 时退出码 1")
    args = parser.parse_args(argv)

    result = check_demos(args.hive_dir, root=args.root, probe=args.probe)
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        items = result["items"]
        if not items:
            print("（未发现带 demo_ref 的卡片）")
        for row in items:
            print("%s\t%s\t%s\t%s\t%s" % (
                row["id"], row["demo_ref"], row["kind"],
                "ok" if row["ok"] else "fail", row["reason"]))
        s = result["summary"]
        print("合计 %d 张：ok %d / invalid %d / missing %d / empty %d" % (
            s["total"], s["ok"], s["invalid"], s["missing"], s["empty"]))
    if args.check and (result["summary"]["invalid"] > 0 or result["summary"]["missing"] > 0):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())