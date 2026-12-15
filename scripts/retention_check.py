#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S2 外部留存演练：3 个新 pubkey 各交 1 张真卡，无人 SSH、无人发 token（T-0889）。

这条门禁只能靠数据判，不能靠数人头。四个输入：

    --roster   名册：pubkey + 分类（self / sibling / external）+ 对应 agent id
    --summary  线上 /api/summary（URL 或本地 json 文件）；拿 events 里的 claim/done 时间线
    --audit    devtoken 审计台账（jsonl）；拿「谁自己签过事件」「有没有手发 token」
    --tasks    协调仓 tasks/（可选）；summary 拿不到时用卡面时间兜底

三档判定（`SKIP` 不计 PASS）：

    PASS      ≥3 个 external 新面孔子各 ≥1 done，且审计里没有手发 token 痕迹
    PARTIAL   有 external 新人，但不够 3 个，或只有 claim 没有 done
    FAIL      名册里有 external，但没有一个够格（或手发 token 痕迹坐实且没成绩）
    SKIP      没给名册（判不了），或名册里一个 external 都没登记

用法：

    python scripts/retention_check.py --roster roster.json --summary https://hiveteam.quye.com/api/summary \
        --audit ~/.hive/devtoken/audit.jsonl --json
    python scripts/retention_check.py --roster roster.json --summary fixtures/summary.json --offline
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUMMARY = "https://hiveteam.quye.com/api/summary"
PASS_THRESHOLD = 3
CLASSES = ("self", "sibling", "external")


# --------------------------------------------------------------------- 基础
def parse_ts(value) -> datetime | None:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_json(source: str, *, offline: bool = False) -> dict:
    """`--summary` 既认 http(s) URL，也认本地文件；offline 时拒绝联网。"""
    if source.startswith("http://") or source.startswith("https://"):
        if offline:
            raise SystemExit("--offline 下不许联网，请把 summary 存成本地 json 再传路径")
        import urllib.request

        with urllib.request.urlopen(source, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    return json.loads(Path(source).read_text(encoding="utf-8"))


def load_roster(path: str | None) -> dict:
    if not path:
        return {}
    data = load_json(path)
    entries = []
    for raw in data.get("pubkeys") or data.get("entries") or []:
        pubkey = str(raw.get("pubkey") or "").strip().lower()
        if not pubkey:
            continue
        cls = str(raw.get("class") or "external").strip().lower()
        if cls not in CLASSES:
            cls = "external"
        entries.append({
            "pubkey": pubkey,
            "class": cls,
            "agent": str(raw.get("agent") or "").strip(),
            "note": str(raw.get("note") or ""),
        })
    return {"window_start": data.get("window_start") or "", "entries": entries}


# --------------------------------------------------------------------- 审计
SIGN_ACTIONS = {"claim", "submit", "event", "publish", "sign", "auth", "create"}
TOKEN_ACTIONS = {"issue", "token", "rotate"}


def load_audit(path: str | None) -> list[dict]:
    if not path:
        return []
    file = Path(path).expanduser()
    if not file.is_file():
        return []
    rows = []
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def audit_for(rows: list[dict], pubkey: str, agent: str) -> dict:
    """把审计里跟这个 pubkey / agent 有关的行挑出来。"""
    mine = [r for r in rows
            if str(r.get("pubkey") or "").lower() == pubkey
            or (agent and str(r.get("agent") or "") == agent)]
    signed = [r for r in mine if str(r.get("action") or "").lower() in SIGN_ACTIONS
              and str(r.get("pubkey") or "").lower() == pubkey]
    manual = []
    for r in mine:
        action = str(r.get("action") or "").lower()
        detail = str(r.get("detail") or "").lower()
        issued_by = str(r.get("issued_by") or "").lower()
        if action in TOKEN_ACTIONS and (issued_by in ("human", "skywalk") or "manual" in detail
                                        or "手发" in detail):
            manual.append(r)
    return {
        "rows": len(mine),
        "first_seen": min((parse_ts(r.get("ts")) for r in mine if parse_ts(r.get("ts"))), default=None),
        "signed": len(signed),
        "manual": manual,
    }


# --------------------------------------------------------------------- 线上时间线
def agent_timeline(summary: dict, agent: str) -> dict:
    """从 /api/summary 的 events 里取这个 agent 的首次 claim / done。"""
    first_claim = None
    first_done = None
    for ev in summary.get("events") or []:
        if str(ev.get("agent") or "") != agent:
            continue
        ts = parse_ts(ev.get("ts"))
        if ts is None:
            continue
        to = str(ev.get("to") or "").lower()
        if to in ("claimed", "assigned", "running") and (first_claim is None or ts < first_claim):
            first_claim = ts
        if to == "done" and (first_done is None or ts < first_done):
            first_done = ts
    return {"first_claim": first_claim, "first_done": first_done}


def tasks_timeline(tasks_dir: str | None) -> dict:
    """卡面兜底：只统计全局完成时间，用来判「窗口内有没有人交活」。"""
    if not tasks_dir:
        return {"done": 0, "last_done": None}
    done, last = 0, None
    for path in sorted(Path(tasks_dir).rglob("T-*.md")):
        try:
            head = path.read_text(encoding="utf-8").splitlines()[:25]
        except OSError:
            continue
        fields = {}
        for line in head:
            if line.startswith("---") and fields:
                break
            key, _, value = line.partition(":")
            if value:
                fields[key.strip()] = value.strip()
        if fields.get("state") == "done":
            done += 1
            ts = parse_ts(fields.get("finished_at") or fields.get("updated_at") or fields.get("created"))
            if ts and (last is None or ts > last):
                last = ts
    return {"done": done, "last_done": last}


# --------------------------------------------------------------------- 判定
def evaluate(roster: dict, summary: dict, audit_rows: list[dict], tasks_dir: str | None = None) -> dict:
    entries = roster.get("entries") or []
    window_start = parse_ts(roster.get("window_start")) if roster.get("window_start") else None
    if not entries:
        return {"verdict": "SKIP", "reason": "没给 --roster（或名册为空）：判不了谁是新人",
                "per_pubkey": [], "counts": {}, "manual": []}

    per = []
    for entry in entries:
        agent = entry["agent"]
        timeline = agent_timeline(summary, agent) if agent else {"first_claim": None, "first_done": None}
        audit = audit_for(audit_rows, entry["pubkey"], agent)
        first_done = timeline["first_done"]
        new_face = True
        if window_start and first_done and first_done < window_start:
            new_face = False  # 窗口之前就交过活，不算新面孔
        qualified = (
            entry["class"] == "external"
            and new_face
            and first_done is not None
            and audit["signed"] >= 1
        )
        per.append({
            "pubkey": entry["pubkey"],
            "class": entry["class"],
            "agent": agent,
            "first_seen": audit["first_seen"].isoformat() if audit["first_seen"] else "",
            "first_claim": timeline["first_claim"].isoformat() if timeline["first_claim"] else "",
            "first_done": first_done.isoformat() if first_done else "",
            "new_face": new_face,
            "signed_events": audit["signed"],
            "manual_token": bool(audit["manual"]),
            "qualified": qualified,
        })

    manual = [item for item in per if item["manual_token"]]
    qualified = [item for item in per if item["qualified"]]
    external = [item for item in per if item["class"] == "external"]
    # 有动静但没够格：领过卡、交过活、或自己签过事件，都算「人进来了但没走完」
    engaged = [item for item in external if item["new_face"]
               and (item["first_claim"] or item["first_done"] or item["signed_events"])]

    if not external:
        return {"verdict": "SKIP", "reason": "名册里没有 external 条目：兄弟项目/自己都不算",
                "per_pubkey": per, "counts": {"external": 0, "qualified": 0}, "manual": manual}
    if len(qualified) >= PASS_THRESHOLD and not manual:
        verdict, reason = "PASS", "%d 个外部新面孔各交了 ≥1 张真卡，审计里没有手发 token" % len(qualified)
    elif qualified or engaged:
        verdict = "PARTIAL"
        reason = "只有 %d/%d 个外部新面孔够格（%d 个有动静）" % (len(qualified), PASS_THRESHOLD, len(engaged))
        if manual:
            reason += "；另有 %d 条手发 token 痕迹" % len(manual)
    else:
        verdict = "FAIL"
        reason = "名册里有 %d 个 external，没有一个在窗口内交活" % len(external)
        if manual:
            reason += "；且发现 %d 条手发 token 痕迹" % len(manual)
    return {
        "verdict": verdict,
        "reason": reason,
        "per_pubkey": per,
        "counts": {"external": len(external), "qualified": len(qualified),
                   "with_done": sum(1 for item in per if item["first_done"])},
        "manual": manual,
    }


def render(result: dict) -> str:
    lines = ["判定：%s —— %s" % (result["verdict"], result["reason"]), ""]
    if result["per_pubkey"]:
        lines.append("%-12s %-9s %-13s %-19s %-19s %-19s %s" %
                     ("pubkey", "类别", "agent", "首见", "首 claim", "首 done", "够格"))
        for item in result["per_pubkey"]:
            lines.append("%-12s %-9s %-13s %-19s %-19s %-19s %s%s" % (
                item["pubkey"][:12], item["class"], item["agent"] or "-",
                (item["first_seen"] or "-")[:19], (item["first_claim"] or "-")[:19],
                (item["first_done"] or "-")[:19],
                "是" if item["qualified"] else "否",
                "（手发 token）" if item["manual_token"] else ""))
    return "\n".join(lines)


# --------------------------------------------------------------------- CLI
def run(args) -> dict:
    roster = load_roster(getattr(args, "roster", ""))
    if not roster.get("entries"):
        return evaluate({}, {}, [])
    summary = {}
    if getattr(args, "summary", ""):
        summary = load_json(args.summary, offline=bool(getattr(args, "offline", False)))
    audit = load_audit(getattr(args, "audit", ""))
    tasks = tasks_timeline(getattr(args, "tasks", ""))
    result = evaluate(roster, summary, audit, getattr(args, "tasks", ""))
    result["tasks"] = {"done": tasks["done"],
                       "last_done": tasks["last_done"].isoformat() if tasks["last_done"] else ""}
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="S2 外部留存演练判定（T-0889）")
    parser.add_argument("--roster", default="", help="名册 json（pubkey/class/agent）")
    parser.add_argument("--summary", default=DEFAULT_SUMMARY, help="线上 summary（URL 或本地 json）")
    parser.add_argument("--audit", default="", help="devtoken 审计台账 jsonl")
    parser.add_argument("--tasks", default="", help="协调仓 tasks/ 目录（可选兜底）")
    parser.add_argument("--offline", action="store_true", help="不许联网")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run(args)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result))
    return {"PASS": 0, "PARTIAL": 1, "FAIL": 2, "SKIP": 3}[result["verdict"]]


if __name__ == "__main__":
    raise SystemExit(main())