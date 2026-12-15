#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日任务流水线（T-0899）：公开数据 → 规范化 JSON。

只做三件事：取、洗、写。取不到就退出码 3，**绝不写一份假数据充数**。

用法
    python examples/g6-jobs/fetch_jobs.py --dry-run          # 用夹具跑一遍，不落盘
    python examples/g6-jobs/fetch_jobs.py                    # 夹具 → out/jobs.json
    python examples/g6-jobs/fetch_jobs.py --url <公开JSON>    # 真源（形状见 README）
    python examples/g6-jobs/fetch_jobs.py --limit 5          # 只取前 5 条
    python examples/g6-jobs/fetch_jobs.py --now 2026-12-15   # 固定"今天"，便于复现

输出（规范 JSON：键升序、无多余空白、UTF-8）
    {"generated_at": "...", "source": "...", "stats": {...}, "jobs": [...]}

退出码
    0 成功 / 2 参数错 / 3 取不到数据或数据为空
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable

HERE = Path(__file__).resolve().parent
DEFAULT_FIXTURE = HERE / "fixture-sample.json"
DEFAULT_OUT = HERE / "out" / "jobs.json"
MAX_LOG_LINES = 10
DUE_SOON_DAYS = 7


class SourceError(RuntimeError):
    """源取不到 / 数据为空；调用方应当非零退出，而不是写空文件。"""


def _parse_day(text: str) -> dt.date | None:
    if not text:
        return None
    try:
        return dt.date.fromisoformat(str(text)[:10])
    except ValueError:
        return None


def _clean_url(url: str) -> str:
    url = str(url or "").strip()
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return ""


def normalize(raw: Iterable[dict], *, now: dt.date) -> tuple[list[dict], int]:
    """把原始条目洗成统一形状；坏条目丢掉并计数，不猜、不补。"""
    seen: set[str] = set()
    jobs: list[dict] = []
    dropped = 0

    for item in raw:
        if not isinstance(item, dict):
            dropped += 1
            continue
        jid = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        org = str(item.get("org") or "").strip()
        url = _clean_url(item.get("url"))
        if not jid or not title or not org or not url:
            dropped += 1
            continue
        if jid in seen:
            dropped += 1
            continue
        seen.add(jid)

        deadline = _parse_day(item.get("deadline"))
        if deadline is None:
            status = "unknown"          # 缺截止就写 unknown，不编一个日期
        elif deadline < now:
            status = "expired"
        elif (deadline - now).days <= DUE_SOON_DAYS:
            status = "due_soon"
        else:
            status = "open"

        jobs.append({
            "id": jid,
            "title": title,
            "org": org,
            "url": url,
            "deadline": deadline.isoformat() if deadline else None,
            "status": status,
        })

    jobs.sort(key=lambda j: (j["deadline"] is None, j["deadline"] or "", j["id"]))
    return jobs, dropped


def stats_of(jobs: list[dict]) -> dict:
    return {
        "total": len(jobs),
        "open": sum(1 for j in jobs if j["status"] == "open"),
        "due_soon": sum(1 for j in jobs if j["status"] == "due_soon"),
        "expired": sum(1 for j in jobs if j["status"] == "expired"),
        "missing_deadline": sum(1 for j in jobs if j["deadline"] is None),
    }


def load_source(*, url: str | None, fixture: Path, timeout: float = 10.0) -> tuple[list[dict], str]:
    """返回 (原始条目, 来源标识)。取不到就抛 SourceError。"""
    if not url:
        if not fixture.exists():
            raise SourceError(f"夹具不存在：{fixture}")
        data = json.loads(fixture.read_text(encoding="utf-8"))
        return _unwrap(data), f"fixture:{fixture.name}"

    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "hiveteam-g6-jobs/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 只允许显式传入的公开 URL
            if resp.status != 200:
                raise SourceError(f"源返回 HTTP {resp.status}")
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise SourceError(f"取不到数据：{exc}") from exc
    return _unwrap(data), url


def _unwrap(data) -> list[dict]:
    if isinstance(data, dict):
        data = data.get("jobs")
    if not isinstance(data, list):
        raise SourceError("源数据不是列表（或没有 jobs 字段）")
    if not data:
        raise SourceError("源数据为空；空不等于零，拒绝写空文件")
    return data


def write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".jobs-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text + "\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run(argv: list[str] | None = None, *, now: dt.date | None = None, out_path: Path | None = None) -> int:
    ap = argparse.ArgumentParser(description="公开数据 → 规范化每日任务 JSON（取不到就不写）")
    ap.add_argument("--url", default="", help="公开 JSON 源；缺省用夹具")
    ap.add_argument("--fixture", default=str(DEFAULT_FIXTURE))
    ap.add_argument("--out", default=str(out_path or DEFAULT_OUT))
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 条（0 = 全部）")
    ap.add_argument("--now", default="", help="把今天固定成 YYYY-MM-DD，便于复现")
    ap.add_argument("--dry-run", action="store_true", help="只跑不写")
    args = ap.parse_args(argv)

    today = _parse_day(args.now) if args.now else (now or dt.date.today())
    if today is None:
        print(f"参数错：--now 不是合法日期：{args.now}", file=sys.stderr)
        return 2
    if args.limit < 0:
        print("参数错：--limit 不能为负", file=sys.stderr)
        return 2

    try:
        raw, source = load_source(url=args.url or None, fixture=Path(args.fixture))
    except SourceError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        print("退出码 3：没有写任何文件（不拿假数据顶）。", file=sys.stderr)
        return 3

    jobs, dropped = normalize(raw, now=today)
    if args.limit:
        jobs = jobs[: args.limit]
    if not jobs:
        print("失败：清洗后没有一条可用任务（字段缺失或重复）。", file=sys.stderr)
        print("退出码 3：没有写任何文件。", file=sys.stderr)
        return 3

    st = stats_of(jobs)
    payload = {
        "generated_at": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "source": source,
        "stats": st,
        "jobs": jobs,
    }

    lines = [
        f"源：{source}",
        f"今天：{today.isoformat()}",
        f"取到：{len(raw)} 条 → 可用 {st['total']} 条（丢弃 {dropped}）",
        f"状态：open {st['open']} · due_soon {st['due_soon']} · expired {st['expired']} · 缺截止 {st['missing_deadline']}",
    ]
    if args.dry_run:
        lines.append("dry-run：未写文件")
    else:
        write_atomic(Path(args.out), payload)
        lines.append(f"已写：{args.out}")
    print("\n".join(lines[:MAX_LOG_LINES]))
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())