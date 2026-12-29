# -*- coding: utf-8 -*-
"""T-1426 业务快照与周对比（纯标准库、只读写协调仓/快照台账）。

  * record：扫描协调仓 tasks/ 的任务卡 frontmatter，为每个 series 写一行业务投影快照；
  * diff_snapshots(prev, cur)：纯函数，输出周对比（新增/完成/新增阻塞/demo 增减）；
  * 快照台账：HIVE_BUSINESS_SNAPSHOT_LEDGER 或 ~/.hive/business_snapshots.jsonl；
  * 台账只存业务投影所需字段（at/series/done/blocked/demo_covered/cards{state,demo_ok}），
    不写路径、token 等敏感信息。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

try:
    import business_view as _bv
except ImportError:  # pragma: no cover - 包方式导入兜底
    from . import business_view as _bv  # type: ignore

SNAPSHOT_SCHEMA = "hiveteam.business-snapshot/v1"
DIFF_SCHEMA = "hiveteam.business-diff/v1"
LEDGER_ENV = "HIVE_BUSINESS_SNAPSHOT_LEDGER"
DEFAULT_LEDGER_PATH = Path.home() / ".hive" / "business_snapshots.jsonl"
SERIES_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_DELIVERED_STATES = {"done", "verified", "closed", "merged"}


def resolve_ledger_path(ledger_path=None) -> Path:
    if ledger_path:
        return Path(ledger_path)
    env = os.environ.get(LEDGER_ENV, "").strip()
    if env:
        return Path(env)
    return DEFAULT_LEDGER_PATH


def _parse_frontmatter(text: str) -> dict:
    lines = (text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^([A-Za-z0-9_\-]+):\s*(.*)$", line)
        if not m:
            continue
        key = m.group(1).strip()
        val = m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        meta[key] = val
    return meta


def load_cards(hive_dir) -> list:
    """扫描协调仓 tasks/（含子目录，排除 archive）的任务卡 frontmatter。"""
    base = Path(hive_dir) / "tasks"
    if not base.is_dir():
        return []
    found = {}
    for p in sorted(base.rglob("*.md")):
        rel_parts = p.relative_to(base).parts
        if any(part == "archive" for part in rel_parts):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        meta = _parse_frontmatter(text)
        if not meta:
            continue
        tid = str(meta.get("id") or p.stem).strip()
        if not tid:
            continue
        if tid in found:
            continue
        found[tid] = {
            "id": tid,
            "series": str(meta.get("series") or "").strip(),
            "state": str(meta.get("state") or "").strip().lower(),
            "demo_ref": str(meta.get("demo_ref") or "").strip(),
        }
    return [found[k] for k in sorted(found)]


def build_snapshot(cards, series: str, at: str) -> dict:
    """把某 series 的卡片压成一行快照（业务投影）。"""
    name = str(series or "").strip()
    out_cards = {}
    done = 0
    blocked = 0
    demo_covered = 0
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        if str(card.get("series") or "").strip() != name:
            continue
        tid = str(card.get("id") or "").strip()
        if not tid:
            continue
        state = str(card.get("state") or "").strip().lower()
        demo_ref = str(card.get("demo_ref") or "").strip()
        demo_ok = bool(state in _DELIVERED_STATES and demo_ref
                       and _bv.classify_demo_ref(demo_ref).get("shape_ok"))
        if state in _DELIVERED_STATES:
            done += 1
        if state == "blocked":
            blocked += 1
        if demo_ok:
            demo_covered += 1
        out_cards[tid] = {"state": state, "demo_ok": bool(demo_ok)}
    return {
        "at": at,
        "series": name,
        "done": done,
        "blocked": blocked,
        "demo_covered": demo_covered,
        "cards": out_cards,
    }


def read_snapshots(ledger_path=None) -> list:
    p = resolve_ledger_path(ledger_path)
    if not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("series"):
            out.append(rec)
    return out


def latest_two(series, ledger_path=None) -> list:
    """取某 series 最近两条快照（按台账写入顺序）；不足两条如实返回已有条数。"""
    name = str(series or "").strip()
    rows = [r for r in read_snapshots(ledger_path)
            if str(r.get("series") or "") == name]
    return rows[-2:]


def diff_snapshots(prev, cur) -> dict:
    """T-1426：对比两条同组快照（纯函数）。"""
    prev = prev if isinstance(prev, dict) else {}
    cur = cur if isinstance(cur, dict) else {}
    prev_cards = prev.get("cards") if isinstance(prev.get("cards"), dict) else {}
    cur_cards = cur.get("cards") if isinstance(cur.get("cards"), dict) else {}
    prev_ids = set(prev_cards)
    cur_ids = set(cur_cards)
    both = prev_ids & cur_ids

    def _st(cards, tid):
        item = cards.get(tid) if isinstance(cards.get(tid), dict) else {}
        return str(item.get("state") or "").strip().lower()

    def _demo(cards, tid):
        item = cards.get(tid) if isinstance(cards.get(tid), dict) else {}
        return item.get("demo_ok") is True

    cards_added = sorted(cur_ids - prev_ids)
    cards_done = sorted(t for t in both if _st(cur_cards, t) == "done" and _st(prev_cards, t) != "done")
    newly_blocked = sorted(t for t in cur_ids if _st(cur_cards, t) == "blocked" and _st(prev_cards, t) != "blocked")
    demo_added = sorted(t for t in both if _demo(cur_cards, t) and not _demo(prev_cards, t))
    demo_removed = sorted(t for t in both if _demo(prev_cards, t) and not _demo(cur_cards, t))
    return {
        "schema": DIFF_SCHEMA,
        "available": True,
        "from": prev.get("at"),
        "to": cur.get("at"),
        "cards_added": cards_added,
        "cards_done": cards_done,
        "newly_blocked": newly_blocked,
        "demo_added": demo_added,
        "demo_removed": demo_removed,
    }


def record_snapshots(hive_dir=None, series=None, ledger_path=None, at=None) -> dict:
    """采集并写入快照台账（同 (at, series) 幂等跳过）。"""
    at_iso = str(at or time.strftime("%Y-%m-%dT%H:%M:%S%z")).strip()
    if not at_iso:
        at_iso = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    cards = load_cards(hive_dir)
    if series:
        name = str(series).strip()
        if not SERIES_RE.fullmatch(name):
            raise ValueError("bad_series")
        names = [name]
    else:
        names = sorted({str(c.get("series") or "").strip() for c in cards
                        if str(c.get("series") or "").strip()})
    ledger = resolve_ledger_path(ledger_path)
    existing = read_snapshots(ledger)
    seen = {(str(r.get("at") or ""), str(r.get("series") or "")) for r in existing}
    to_write = []
    skipped = []
    for name in names:
        key = (at_iso, name)
        if key in seen:
            skipped.append(name)
            continue
        to_write.append(build_snapshot(cards, name, at_iso))
        seen.add(key)
    if to_write:
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as fh:
            for snap in to_write:
                fh.write(json.dumps(snap, ensure_ascii=False, separators=(",", ":")) + "\n")
    return {
        "schema": SNAPSHOT_SCHEMA,
        "ledger": str(ledger),
        "at": at_iso,
        "recorded": [s["series"] for s in to_write],
        "skipped": skipped,
        "snapshots": to_write,
    }


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="业务快照与周对比（T-1426）")
    sub = parser.add_subparsers(dest="cmd")
    rec = sub.add_parser("record", help="采集协调仓任务卡并写入快照台账")
    rec.add_argument("--hive-dir", required=True, help="协调仓目录（含 tasks/）")
    rec.add_argument("--series", default="", help="只采集某个 series（缺省全部）")
    rec.add_argument("--ledger", default="", help="快照台账路径（默认 HIVE_BUSINESS_SNAPSHOT_LEDGER 或 ~/.hive/business_snapshots.jsonl）")
    rec.add_argument("--at", default="", help="快照时间（ISO8601，缺省当前时间；同 at+series 幂等）")
    rec.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    args = parser.parse_args(argv)
    if args.cmd != "record":
        parser.print_help()
        return 2
    try:
        result = record_snapshots(hive_dir=args.hive_dir, series=args.series or None,
                                  ledger_path=args.ledger or None, at=args.at or None)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"recorded={len(result['recorded'])} skipped={len(result['skipped'])} ledger={result['ledger']}")
    return 0


if __name__ == "__main__":
    sys.exit(_main())
