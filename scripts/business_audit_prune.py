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


class ArchiveWriteError(RuntimeError):
    """归档写入失败：此时绝不裁剪原审计文件。"""


def _write_archive(archive_path, records, archived_at) -> None:
    """原子写归档 JSONL；每条附 archived_at。失败抛 ArchiveWriteError。"""
    path = Path(str(archive_path))
    lines = []
    for rec in records:
        row = dict(rec)
        row["archived_at"] = archived_at
        lines.append(json.dumps(row, ensure_ascii=False, sort_keys=True))
    text = ("\n".join(lines) + "\n") if lines else ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError) as exc:
        raise ArchiveWriteError("archive_write_failed: %s" % exc) from exc


def prune_audit(audit_path, days, dry_run=True, now=None, archive_path=None) -> dict:
    """按天数清理审计文件；可选先把待删条目写归档 JSONL（含 archived_at）。

    T-1561：归档先于裁剪；归档写失败抛 ArchiveWriteError，原审计文件保持不动。
    dry_run 时既不写归档也不裁剪。
    """
    try:
        days_val = int(days)
    except (TypeError, ValueError):
        raise ValueError("bad_days")
    if days_val <= 0:
        raise ValueError("bad_days")
    path = Path(str(audit_path))
    arch = str(archive_path or "").strip()
    base = {
        "schema": PRUNE_SCHEMA,
        "audit": str(path),
        "days": days_val,
        "dry_run": bool(dry_run),
        "archive": arch or None,
        "archived": 0,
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
    deleted_rows = []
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
            deleted_rows.append(rec)
        else:
            keep += 1
            kept_lines.append(line)
    if not dry_run:
        # 先归档再裁剪：任何归档写失败都直接中断，不触碰原文件
        if arch and deleted_rows:
            archived_at = now_dt.astimezone().isoformat(timespec="seconds")
            _write_archive(arch, deleted_rows, archived_at)
            base["archived"] = len(deleted_rows)
        if kept_lines:
            text = "\n".join(kept_lines) + "\n"
        else:
            text = ""
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            raise ArchiveWriteError("audit_write_failed: %s" % exc) from exc
    base.update({"total": total, "keep": keep, "delete": delete, "skipped": skipped})
    return base


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="清理业务分享访问审计日志（按保留天数）")
    parser.add_argument("--audit", required=True, help="审计 JSONL 文件路径")
    parser.add_argument("--days", required=True, type=int, help="保留最近 N 天（正整数）")
    parser.add_argument("--archive", default=None,
                        help="待删条目归档 JSONL 路径（--apply 时先归档再裁剪；dry-run 不写）")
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
        out = prune_audit(args.audit, args.days, dry_run=dry_run, now=now_dt,
                          archive_path=args.archive)
    except ValueError as exc:
        if str(exc) == "bad_days":
            if args.json:
                print(json.dumps({"error": "bad_days", "message": "days 必须是正整数"},
                                 ensure_ascii=False))
            else:
                print("days 必须是正整数")
            return 2
        raise
    except ArchiveWriteError as exc:
        if args.json:
            print(json.dumps({"error": "archive_write_failed", "message": str(exc)},
                             ensure_ascii=False))
        else:
            print("归档写失败，未裁剪：%s" % exc)
        return 3
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"audit={out['audit']} days={out['days']} dry_run={out['dry_run']} "
              f"total={out['total']} keep={out['keep']} delete={out['delete']} "
              f"skipped={out['skipped']} archive={out.get('archive') or '-'} "
              f"archived={out['archived']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())