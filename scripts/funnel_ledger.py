#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""参与漏斗台账（T-0885）：把「建卡 → 领取 → 提交 → 落地」四段从 git 与任务卡里数出来。

为什么要有这个脚本：看板能回答「数据新不新鲜」（`data_age_s`），回答不了「人从哪一步掉的」。
G5 计划（`docs/G5-有活干-计划-讨论稿.md` §2.1）把它定为调查前置：先有数，再谈造卡、留人、立规矩。

口径（写死在代码里，不接受口头解释）：

* 队列按**建卡日**分桶（cohort）：某天建了多少张，这批卡里有多少被领取过 / 提交过 / 落地过。
  这样掉点率的分母永远是当天真建出来的卡，不会被「当天老卡被领走」污染。
* **领取证据是残缺的**：`take`/`assign`/`claim` 提交只覆盖一部分卡（大部分领取由 daemon 写进
  store，不落户 git 提交标题）。所以分成两个字段：`assigned` 只认**带时间**的领取提交（能排到日
  期上），`claimed_any` 认任何领取痕迹（提交或卡面 `owner` 非空）。两者之比即 `claim_dated_pct`；
  覆盖率低于 50% 时 `drop_rate_claim` 直接输出 `null` 并标 `claim_evidence_sparse`——**测不准
  就报测不准，不硬凑一个好看的比例**。
* `done` 取卡面 `finished_at`。`done_after_claim` 只数「领取过且已落地」的，
  `drop_rate_land` 的分母是 `assigned`——否则会出现 `done > assigned` 的负掉点率（本脚本首版
  真跑就撞上了，`drop_rate_land = -3.0`），那是数据口径错，不是业务差。
* 分母为 0 时掉点率输出 `null`，**不用 0 冒充**。
* 数据只读三样：任务卡 front matter、`git log` 的提交标题、可选的 `/api/summary` 事件数组。
  不连 relay、不新增常驻进程。

用法：

    python scripts/funnel_ledger.py --tasks ../hive/tasks --repo ../hive --json
    python scripts/funnel_ledger.py --tasks ../hive/tasks --repo ../hive --csv
    python scripts/funnel_ledger.py --tasks ../hive/tasks --repo ../hive --agent-report
    python scripts/funnel_ledger.py --tasks ../hive/tasks --log-file ev.jsonl --events summary.json

退出码：0 = 正常出数；2 = 输入不可用或交叉校验不一致。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import statistics
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))

TAKE_RE = re.compile(r"^(?:take|assign)\s+(T-\d+)", re.I)
SUBMIT_RE = re.compile(r"^submit(?:ted)?\s+(T-\d+)", re.I)
CLOSE_RE = re.compile(r"^(?:close|land)\s+(T-\d+)", re.I)
ANY_TID_RE = re.compile(r"\bT-\d{3,}\b")


# ---------------------------------------------------------------- 任务卡解析


def parse_front_matter(text: str) -> dict:
    """极简 front matter 解析：`key: value` + 顶层 `- item` 块列表。

    只认这几个键，够用就好——不引 yaml 依赖，也不假装能解析任意 YAML。
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict = {}
    current_list: str | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        stripped = line.strip()
        if stripped.startswith("- ") and current_list:
            out.setdefault(current_list, []).append(stripped[2:].strip())
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if value == "":
                current_list = key
                out.setdefault(key, [])
            else:
                current_list = None
                out[key] = value
    return out


def _as_text(value) -> str:
    """front matter 里 `key:` 后面留空会解析成空列表，统一收成字符串。"""
    if isinstance(value, list):
        return " ".join(str(v) for v in value).strip()
    return str(value or "").strip()


def load_cards(tasks_dir: Path) -> list[dict]:
    cards = []
    for path in sorted(tasks_dir.rglob("T-*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm = parse_front_matter(text)
        tid = _as_text(fm.get("id")) or path.stem
        if not tid.startswith("T-"):
            tid = path.stem
        cards.append(
            {
                "id": tid,
                "state": _as_text(fm.get("state")),
                "owner": _as_text(fm.get("owner")),
                "created": _as_text(fm.get("created")),
                "finished_at": _as_text(fm.get("finished_at")),
                "path": str(path),
            }
        )
    return cards


# ---------------------------------------------------------------- 事件来源


def events_from_git(repo: Path) -> list[dict]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "log", "--all", "--format=%aI%x09%s"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git log 失败：{proc.stderr.strip()[:200]}")
    out = []
    for line in proc.stdout.splitlines():
        ts, _, subject = line.partition("\t")
        if ts and subject:
            out.append({"ts": ts, "subject": subject})
    return out


def events_from_file(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        out.append({"ts": rec["ts"], "subject": rec["subject"]})
    return out


def classify(events: list[dict]) -> tuple[dict, int]:
    """把提交标题归成 take/submit/close 三类，返回 (按 tid 的事件表, 未匹配条数)。"""
    table: dict[str, dict] = {}
    unmatched = 0
    for ev in sorted(events, key=lambda e: e["ts"]):
        subject = ev["subject"]
        for kind, regex in (("take", TAKE_RE), ("submit", SUBMIT_RE), ("close", CLOSE_RE)):
            m = regex.search(subject)
            if not m:
                continue
            slot = table.setdefault(m.group(1), {})
            if kind not in slot:
                slot[kind] = ev["ts"]
            break
        else:
            if ANY_TID_RE.search(subject):
                unmatched += 1
    return table, unmatched


def to_dt(value: str) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    return dt.astimezone(CST)


def day_of(value: str) -> date | None:
    dt = to_dt(value)
    return dt.date() if dt else None


# ---------------------------------------------------------------- 台账计算


def build_ledger(cards: list[dict], events: dict, *, since: date | None, until: date | None) -> dict:
    records = []
    for card in cards:
        ready_at = to_dt(card["created"])
        if ready_at is None:
            continue
        ready_day = ready_at.date()
        if since and ready_day < since:
            continue
        if until and ready_day > until:
            continue
        ev = events.get(card["id"], {})
        assigned_at = to_dt(ev.get("take", ""))
        submitted_at = to_dt(ev.get("submit", ""))
        done_at = to_dt(card["finished_at"]) or to_dt(ev.get("close", ""))
        claimed = bool(assigned_at) or bool(card["owner"].strip())
        records.append(
            {
                "id": card["id"],
                "owner": card["owner"],
                "ready_at": ready_at,
                "ready_day": ready_day,
                "assigned_at": assigned_at,
                "submitted_at": submitted_at,
                "done_at": done_at,
                "claimed": claimed,
            }
        )

    days: dict[date, list[dict]] = {}
    for rec in records:
        days.setdefault(rec["ready_day"], []).append(rec)

    rows = []
    for day in sorted(days):
        cohort = days[day]
        ready_n = len(cohort)
        assigned_n = sum(1 for r in cohort if r["assigned_at"])
        claimed_any_n = sum(1 for r in cohort if r["claimed"])
        submitted_n = sum(1 for r in cohort if r["submitted_at"])
        done_n = sum(1 for r in cohort if r["done_at"])
        done_after_claim_n = sum(1 for r in cohort if r["claimed"] and r["done_at"])
        waits = [
            (r["assigned_at"] - r["ready_at"]).total_seconds() / 3600.0
            for r in cohort
            if r["assigned_at"]
        ]
        latencies = [
            (r["done_at"] - r["ready_at"]).total_seconds() / 3600.0
            for r in cohort
            if r["done_at"]
        ]
        coverage = None if claimed_any_n == 0 else round(assigned_n / claimed_any_n, 4)
        notes = []
        if claimed_any_n == 0:
            notes.append("no_claim_evidence")  # 一张都没人碰：既不证明 100% 掉点，也不证明有人来过
        elif (coverage or 0) < 0.5:
            notes.append("claim_evidence_sparse")  # 领取日志缺失，掉点率不可信
        rows.append(
            {
                "date": day.isoformat(),
                "ready": ready_n,
                "assigned": assigned_n,
                "submitted": submitted_n,
                "done": done_n,
                "claimed_any": claimed_any_n,
                "done_after_claim": done_after_claim_n,
                "drop_rate_claim": (
                    None
                    if ready_n == 0 or claimed_any_n == 0 or (coverage or 0) < 0.5
                    else round(1 - assigned_n / ready_n, 4)
                ),
                "drop_rate_land": (
                    None if claimed_any_n == 0 else round(1 - done_after_claim_n / claimed_any_n, 4)
                ),
                "first_card_hours_p50": (None if not waits else round(statistics.median(waits), 2)),
                "done_latency_h_p50": (None if not latencies else round(statistics.median(latencies), 2)),
                "claim_dated_pct": coverage,
                "notes": notes,
            }
        )

    return {"rows": rows, "records": records}


def agent_report(records: list[dict]) -> list[dict]:
    by_agent: dict[str, list[dict]] = {}
    for rec in records:
        if not rec["owner"]:
            continue
        by_agent.setdefault(rec["owner"], []).append(rec)
    out = []
    for agent in sorted(by_agent):
        rows = by_agent[agent]
        spans = [
            (r["done_at"] - r["ready_at"]).total_seconds() / 3600.0
            for r in rows
            if r["done_at"] and r["assigned_at"]
        ]
        out.append(
            {
                "agent": agent,
                "assigned": sum(1 for r in rows if r["assigned_at"]),
                "done": sum(1 for r in rows if r["done_at"]),
                "first_card_hours_p50": (None if not spans else round(statistics.median(spans), 2)),
                "first_card_hours_p90": (None if not spans else round(percentile(spans, 90), 2)),
            }
        )
    return out


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * (pct / 100.0)
    low = int(k)
    high = min(low + 1, len(ordered) - 1)
    frac = k - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def cross_check(records: list[dict], events_doc: dict) -> list[str]:
    """拿 /api/summary 的 events 抽样比对 done 日期；只比双方都有的卡。"""
    theirs: dict[str, str] = {}
    for ev in events_doc.get("events", []):
        if str(ev.get("to", "")).lower() != "done":
            continue
        tid = ev.get("tid") or ev.get("id")
        ts = ev.get("ts") or ""
        if tid and ts:
            theirs[tid] = ts
    diffs = []
    ours = {r["id"]: r for r in records}
    for tid, ts in theirs.items():
        rec = ours.get(tid)
        if not rec or not rec["done_at"]:
            continue
        their_day = day_of(ts)
        if their_day != rec["done_at"].date():
            diffs.append(
                f"{tid}: 台账 {rec['done_at'].date().isoformat()} vs 事件 {their_day.isoformat() if their_day else 'null'}"
            )
    return diffs


# ---------------------------------------------------------------- CLI


def render_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    fields = [
        "date",
        "ready",
        "assigned",
        "submitted",
        "done",
        "claimed_any",
        "done_after_claim",
        "drop_rate_claim",
        "drop_rate_land",
        "first_card_hours_p50",
        "done_latency_h_p50",
        "claim_dated_pct",
    ]
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if row.get(k) is None else row[k]) for k in fields})
    return buf.getvalue()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="参与漏斗台账（T-0885）")
    parser.add_argument(
        "--tasks",
        default="",
        help="协调仓 tasks 目录；也可用环境变量 HIVE_TASKS_DIR。不给或不存在 → 退 2",
    )
    parser.add_argument("--repo", default=".", help="协调仓 git 仓库（读提交标题）")
    parser.add_argument("--log-file", default="", help="离线事件夹具（JSONL：ts + subject），给了就不跑 git")
    parser.add_argument("--events", default="", help="/api/summary 的 JSON，做 done 日期交叉校验")
    parser.add_argument("--since", default="", help="只统计该日及之后建卡的队列（YYYY-MM-DD）")
    parser.add_argument("--until", default="", help="只统计该日及之前建卡的队列（YYYY-MM-DD）")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--csv", action="store_true")
    parser.add_argument("--agent-report", action="store_true")
    args = parser.parse_args(argv)

    tasks_dir = Path(args.tasks or os_env("HIVE_TASKS_DIR"))
    if not tasks_dir or not tasks_dir.is_dir():
        print(
            "找不到任务卡目录：请给 --tasks <协调仓>/tasks，或设环境变量 HIVE_TASKS_DIR。",
            file=sys.stderr,
        )
        return 2

    since = date.fromisoformat(args.since) if args.since else None
    until = date.fromisoformat(args.until) if args.until else None

    cards = load_cards(tasks_dir)
    if not cards:
        print(f"{tasks_dir} 里没有 T-*.md，台账无从谈起。", file=sys.stderr)
        return 2

    try:
        raw_events = events_from_file(Path(args.log_file)) if args.log_file else events_from_git(Path(args.repo))
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        print(f"事件来源不可用：{exc}", file=sys.stderr)
        return 2

    events, unmatched = classify(raw_events)
    ledger = build_ledger(cards, events, since=since, until=until)
    rows = ledger["rows"]
    payload = {
        "generated_at": datetime.now(CST).isoformat(timespec="seconds"),
        "tasks_dir": str(tasks_dir),
        "cards": len(cards),
        "in_window": len(ledger["records"]),
        "events": len(raw_events),
        "unmatched_commits": unmatched,
        "rows": rows,
    }
    if args.agent_report:
        payload["agent_report"] = agent_report(ledger["records"])

    rc = 0
    if args.events:
        try:
            doc = json.loads(Path(args.events).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"--events 读不了：{exc}", file=sys.stderr)
            return 2
        diffs = cross_check(ledger["records"], doc)
        payload["events_diff"] = diffs[:10]
        payload["events_diff_total"] = len(diffs)
        if diffs:
            rc = 2

    if args.csv:
        print(render_csv(rows), end="")
    elif args.json or not rows:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    if rc == 2:
        print("交叉校验不一致（前 10 条见上），台账不可信。", file=sys.stderr)
    return rc


def os_env(name: str) -> str:
    import os

    return os.environ.get(name, "")


if __name__ == "__main__":
    raise SystemExit(main())