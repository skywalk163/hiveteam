#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0922：给历史已完成任务卡补录「估算节省工时」示例口径。

默认 **dry-run**（只打印计划，不写任何文件）；加 `--apply` 才会写回卡面。
补录的是**示例性质的粗估**（默认每卡 30 分钟，统一 `est_basis` 声明非实测），
不是精确到分钟的实测数据；已有 `est_saved_minutes` 或 `est_basis` 的卡一律跳过。

用法：
    python scripts/backfill_saved_estimates.py --hive-dir ../hive            # 预演
    python scripts/backfill_saved_estimates.py --hive-dir ../hive --apply    # 落盘
    python scripts/backfill_saved_estimates.py --hive-dir ../hive --limit 20 --minutes 30 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DEFAULT_MINUTES = 30
DEFAULT_LIMIT = 20
MIN_MINUTES = 1
MAX_MINUTES = 7 * 24 * 60


def basis_text(minutes: int) -> str:
    """统一口径文案：明确标注是补录示例、粗估、非实测。"""
    return f"历史卡补录示例：同类卡人工处理+对账约 {minutes} 分钟粗估，非实测"


def _frontmatter_bounds(lines: list[str]):
    """返回 (起始行号, 结束分隔线行号)；不是 frontmatter 返回 None。"""
    if not lines or lines[0].strip() != "---":
        return None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            return 0, idx
    return None


def _frontmatter_fields(lines: list[str]):
    bounds = _frontmatter_bounds(lines)
    if not bounds:
        return {}
    out = {}
    for line in lines[bounds[0] + 1:bounds[1]]:
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        out[key.strip()] = value.strip().strip("'\"")
    return out


def _task_files(tasks_dir: Path) -> list[Path]:
    if not tasks_dir.is_dir():
        return []
    files = sorted(tasks_dir.glob("*.md"))
    for sub in sorted(tasks_dir.iterdir()):
        if sub.is_dir():
            files.extend(sorted(sub.glob("*.md")))
    return files


def plan_backfill(tasks_dir, *, minutes=DEFAULT_MINUTES, limit=DEFAULT_LIMIT) -> list[dict]:
    """挑出「done 且没写过估算字段」的历史卡，按卡号排序取前 limit 张（0=不限）。"""
    minutes = int(minutes)
    if minutes < MIN_MINUTES or minutes > MAX_MINUTES:
        raise ValueError(f"minutes 必须在 {MIN_MINUTES}..{MAX_MINUTES} 之间")
    tasks_dir = Path(tasks_dir)
    plan = []
    for path in _task_files(tasks_dir):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines(keepends=True)
        fields = _frontmatter_fields(lines)
        if fields.get("state", "").strip().lower() != "done":
            continue
        if "est_saved_minutes" in fields or "est_basis" in fields:
            continue          # 已有人工填写（哪怕不完整）也不覆盖
        tid = fields.get("id", "").strip()
        if not tid:
            continue
        plan.append({
            "id": tid,
            "path": str(path),
            "minutes": minutes,
            "basis": basis_text(minutes),
        })
    plan.sort(key=lambda item: item["id"])
    if limit and int(limit) > 0:
        plan = plan[:int(limit)]
    return plan


def apply_backfill(plan: list[dict]) -> list[str]:
    """把计划写回卡面 frontmatter；返回写入的文件路径列表。"""
    written = []
    for item in plan:
        path = Path(item["path"])
        text = path.read_text(encoding="utf-8")
        newline = "\r\n" if "\r\n" in text else "\n"
        lines = text.splitlines(keepends=True)
        bounds = _frontmatter_bounds(lines)
        if not bounds:
            continue
        insert_at = bounds[1]
        # 结束分隔线前确保上一行有换行符
        if insert_at > 0 and not lines[insert_at - 1].endswith(("\n", "\r")):
            lines[insert_at - 1] += newline
        block = [
            f"est_saved_minutes: {int(item['minutes'])}{newline}",
            f"est_basis: {item['basis']}{newline}",
        ]
        lines[insert_at:insert_at] = block
        path.write_text("".join(lines), encoding="utf-8", newline="")
        written.append(str(path))
    return written


def run(*, hive_dir="", tasks_dir="", apply=False,
        minutes=DEFAULT_MINUTES, limit=DEFAULT_LIMIT) -> dict:
    if tasks_dir:
        tdir = Path(tasks_dir)
    elif hive_dir:
        tdir = Path(hive_dir) / "tasks"
    else:
        raise ValueError("需要 --hive-dir（协调仓根，含 tasks/）或 --tasks-dir")
    if not tdir.is_dir():
        raise FileNotFoundError(f"找不到任务卡目录：{tdir}")
    plan = plan_backfill(tdir, minutes=minutes, limit=limit)
    written = apply_backfill(plan) if apply else []
    return {
        "tasks_dir": str(tdir),
        "apply": bool(apply),
        "minutes": int(minutes),
        "basis": basis_text(int(minutes)),
        "planned": len(plan),
        "written": len(written),
        "cards": [{"id": p["id"], "path": p["path"]} for p in plan],
    }


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser(description="给历史 done 卡补录估算节省工时（默认 dry-run）")
    parser.add_argument("--hive-dir", default=os.environ.get("HIVE_DIR", ""),
                        help="协调仓根目录（其下有 tasks/）；默认读 $HIVE_DIR")
    parser.add_argument("--tasks-dir", default="", help="直接指定 tasks 目录（优先于 --hive-dir）")
    parser.add_argument("--apply", action="store_true", help="真正写回卡面（默认只预演）")
    parser.add_argument("--minutes", type=int, default=DEFAULT_MINUTES,
                        help=f"每卡补录的示例分钟数（默认 {DEFAULT_MINUTES}，统一口径）")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"最多处理多少张卡（默认 {DEFAULT_LIMIT}，0=不限）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    args = parser.parse_args(argv)
    try:
        result = run(hive_dir=args.hive_dir, tasks_dir=args.tasks_dir, apply=args.apply,
                     minutes=args.minutes, limit=args.limit)
    except (ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"[backfill] {exc}\n")
        return 2
    if args.json:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    else:
        mode = "已写入" if result["apply"] else "dry-run（未写盘；加 --apply 才写）"
        sys.stdout.write(f"[backfill] {mode} · 目标 {result['planned']} 张 · 每卡 {result['minutes']} 分钟\n")
        for card in result["cards"]:
            sys.stdout.write(f"  {card['id']}  {card['path']}\n")
        sys.stdout.write(f"[backfill] 口径：{result['basis']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())