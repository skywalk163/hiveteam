#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-1460：业务分享访问审计日志清理（stdlib CLI）。

用法：
  python3 scripts/business_audit_prune.py --audit <FILE> --days <N> [--now ISO8601] [--dry-run|--apply] [--json]

行为：
  * --now：基准时间（ISO8601，缺省当前时间；非法值报错 exit 2），透传 prune_audit(now=...)；
  * 默认 --dry-run：只统计并打印总条数/将保留/将删除，不修改文件；
  * --apply：原子重写审计文件，仅保留 `at` 晚于 now-N 天的条目（含时区 ISO 时间）；
  * 缺失文件 → total/keep/delete/skipped 全 0，退出码 0；
  * 坏行策略：非 JSON、非对象、缺 `at` 或 `at` 无法解析的行计入 `skipped`，
    不参与保留/删除判断；--apply 重写时这些坏行会被丢弃（不静默保留脏数据）。

输出（--json）：
  {"schema":"hiveteam.business-audit-prune/v1","audit":"...","days":N,"dry_run":bool,
   "total":N,"keep":N,"delete":N,"skipped":N}
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import business_view as bv  # noqa: E402

PRUNE_SCHEMA = "hiveteam.business-audit-prune/v1"


def _resolve_now(now=None) -> datetime.datetime:
    local_tz = datetime.datetime.now().astimezone().tzinfo
    if now is None:
        return datetime.datetime.now().astimezone()
    if isinstance(now, datetime.datetime):
        dt = now
    else:
        dt = datetime.datetime.fromisoformat(str(now).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz)
    return dt


def prune_audit(audit_path, days, dry_run=True, now=None) -> dict:
    """按天数清理审计文件；返回统计字典（dry_run 时不写文件）。"""
    try:
        days_val = int(days)
    except (TypeError, ValueError):
        raise ValueError("bad_days")
    if days_val <= 0:
        raise ValueError("bad_days")
    path = Path(str(audit_path))
    base = {
        "schema": PRUNE_SCHEMA,
        "audit": str(path),
        "days": days_val,
        "dry_run": bool(dry_run),
        "total": 0,
        "keep": 0,
        "delete": 0,
        "skipped": 0,
    }
    if not str(audit_path or "").strip() or not path.is_file():
        return base
    now_dt = _resolve_now(now)
    cutoff = now_dt - datetime.timedelta(days=days_val)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return base
    total = keep = delete = skipped = 0
    kept_lines = []
    for line in lines:
        if not line.strip():
            continue
        total += 1
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001 - 坏行计入 skipped
            skipped += 1
            continue
        if not isinstance(rec, dict):
            skipped += 1
            continue
        at_dt = bv.parse_audit_time(rec.get("at"))
        if at_dt is None:
            skipped += 1
            continue
        # 「晚于 now-N 天」才保留：at <= cutoff 视为过期删除
        if at_dt <= cutoff:
            delete += 1
        else:
            keep += 1
            kept_lines.append(line)
    if not dry_run:
        if kept_lines:
            text = "\n".join(kept_lines) + "\n"
        else:
            text = ""
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    base.update({"total": total, "keep": keep, "delete": delete, "skipped": skipped})
    return base


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="清理业务分享访问审计日志（按保留天数）")
    parser.add_argument("--audit", required=True, help="审计 JSONL 文件路径")
    parser.add_argument("--days", required=True, type=int, help="保留最近 N 天（正整数）")
    parser.add_argument("--now", default=None,
                        help="基准时间 ISO8601（缺省当前时间；非法值 exit 2）")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="只统计不写文件（默认）")
    group.add_argument("--apply", action="store_true", help="真正重写审计文件")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    dry_run = not args.apply
    now_dt = None
    if args.now is not None:
        raw_now = str(args.now).strip()
        if not raw_now:
            if args.json:
                print(json.dumps({"error": "bad_now", "message": "now 必须是 ISO8601 时间"},
                                 ensure_ascii=False))
            else:
                print("now 必须是 ISO8601 时间")
            return 2
        try:
            now_dt = _resolve_now(raw_now)
        except (TypeError, ValueError):
            if args.json:
                print(json.dumps({"error": "bad_now", "message": "now 必须是 ISO8601 时间"},
                                 ensure_ascii=False))
            else:
                print("now 必须是 ISO8601 时间")
            return 2
    try:
        out = prune_audit(args.audit, args.days, dry_run=dry_run, now=now_dt)
    except ValueError as exc:
        if str(exc) == "bad_days":
            if args.json:
                print(json.dumps({"error": "bad_days", "message": "days 必须是正整数"},
                                 ensure_ascii=False))
            else:
                print("days 必须是正整数")
            return 2
        raise
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"audit={out['audit']} days={out['days']} dry_run={out['dry_run']} "
              f"total={out['total']} keep={out['keep']} delete={out['delete']} "
              f"skipped={out['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())