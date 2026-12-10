"""反刷检测（P9-K）：担保链 / 互刷闭环 / 秒交 / 举报接线。

只做「标灰 + 给理由 + 熔断记账」，**不自动扣分、不自动封禁**：
- 相互担保 + 相互领取构成闭环、且闭环交付占比超阈值 → 该闭环内 agent 标 `suspicious`；
- `difficulty=low` 且耗时 < 5 分钟的交付标 `fast`，同一 agent 连续 3 张 → 标 `suspicious`；
- NIP-56（kind 1984）举报经校验后计入 `bridge/auto_land.py::BreakerStore`，
  达阈值即降级为「只读 + 人工审」，恢复必须人钥（`--by-human`）。

用法：
    python scripts/anti_gaming.py report --landings a.jsonl --guarantees g.jsonl --json
    python scripts/anti_gaming.py reports --reports r.jsonl --members m.json --breaker b.json --json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CYCLE_RATIO = 0.6
DEFAULT_CYCLE_SAMPLE = 5
DEFAULT_FAST_SECONDS = 5 * 60
DEFAULT_FAST_STREAK = 3
KIND_REPORT = 1984
SCHEMA = "hiveteam.anti-gaming/v1"


# --------------------------------------------------------------------------- #
# 读入
# --------------------------------------------------------------------------- #
def load_jsonl(path) -> list[dict]:
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return rows
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _card_of(row: dict) -> dict:
    for key in ("card", "snapshot"):
        value = row.get(key)
        if isinstance(value, dict):
            if key == "snapshot" and isinstance(value.get("card"), dict):
                return value["card"]
            if key == "card":
                return value
    return {}


def _agent_of(row: dict) -> str:
    for key in ("agent", "author", "by", "deliverer"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _requester_of(row: dict) -> str:
    for key in ("requester", "proposer", "requested_by"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    card = _card_of(row)
    for key in ("proposer", "requester", "owner", "agent"):
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _at_of(row: dict) -> float:
    for key in ("at", "landed_at"):
        value = row.get(key)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str) and value:
            for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
                try:
                    parsed = datetime.strptime(value, fmt)
                except ValueError:
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return parsed.timestamp()
    return 0.0


def _duration_of(row: dict) -> float | None:
    for key in ("duration_sec", "duration_s", "duration"):
        value = row.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    card = _card_of(row)
    for key in ("duration_sec", "duration_s"):
        value = card.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _difficulty_of(row: dict) -> str:
    for key in ("difficulty", "complexity"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    card = _card_of(row)
    for key in ("difficulty", "complexity"):
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def normalize_landings(rows) -> list[dict]:
    out = []
    for row in rows or []:
        agent = _agent_of(row)
        if not agent:
            continue
        out.append({
            "task": str(row.get("task") or row.get("id") or ""),
            "agent": agent,
            "requester": _requester_of(row),
            "difficulty": _difficulty_of(row),
            "duration_s": _duration_of(row),
            "at": _at_of(row),
            "reverted": bool(row.get("reverted")) or str(row.get("action") or "") == "revert",
        })
    out.sort(key=lambda item: (item["at"], item["task"]))
    return out


def load_guarantees(rows) -> list[dict]:
    edges = []
    for row in rows or []:
        guarantor = str(row.get("guarantor") or row.get("from") or row.get("sponsor") or "").strip()
        member = str(row.get("member") or row.get("to") or row.get("sponsored") or "").strip()
        if not guarantor or not member or guarantor == member:
            continue
        edges.append({"from": guarantor, "to": member, "at": _at_of(row)})
    return edges


# --------------------------------------------------------------------------- #
# 互刷闭环
# --------------------------------------------------------------------------- #
def closed_pairs(edges) -> dict:
    """A→B 与 B→A 同时存在 → 这一对算闭环担保。"""
    has = {(edge["from"], edge["to"]) for edge in edges}
    pairs = {}
    for a, b in has:
        if (b, a) in has:
            key = tuple(sorted((a, b)))
            pairs[key] = True
    return pairs


def cycle_stats(landings, pairs) -> dict:
    """每个闭环对里「互相领取」的交付量与占比。"""
    stats = {}
    for (a, b) in pairs:
        both = [item for item in landings if item["agent"] in (a, b)]
        if not both:
            continue
        mutual = [item for item in both
                  if item["agent"] == a and item["requester"] == b
                  or item["agent"] == b and item["requester"] == a]
        stats[(a, b)] = {"sample": len(both), "mutual": len(mutual),
                         "ratio": (len(mutual) / len(both)) if both else 0.0}
    return stats


# --------------------------------------------------------------------------- #
# 秒交
# --------------------------------------------------------------------------- #
def fast_streaks(landings, *, fast_seconds=DEFAULT_FAST_SECONDS) -> dict:
    """按时间序给每张 low 交付判 fast，再找同一 agent 的连续 fast 段。"""
    by_agent: dict[str, list[dict]] = {}
    for item in landings:
        item = dict(item)
        item["fast"] = (item["difficulty"] in ("low", "l", "easy")
                        and item["duration_s"] is not None
                        and item["duration_s"] < fast_seconds)
        by_agent.setdefault(item["agent"], []).append(item)
    out = {}
    for agent, items in by_agent.items():
        items.sort(key=lambda entry: (entry["at"], entry["task"]))
        best, run, run_tasks = 0, 0, []
        for entry in items:
            if entry["fast"]:
                run += 1
                run_tasks.append(entry["task"])
            else:
                run, run_tasks = 0, []
            if run > best:
                best, best_tasks = run, list(run_tasks)
        out[agent] = {"fast_total": sum(1 for entry in items if entry["fast"]),
                      "fast_streak": best,
                      "fast_tasks": best_tasks if best else []}
    return out


# --------------------------------------------------------------------------- #
# 汇总判定
# --------------------------------------------------------------------------- #
def classify(landings, guarantees, *, ratio=DEFAULT_CYCLE_RATIO,
             sample=DEFAULT_CYCLE_SAMPLE, fast_seconds=DEFAULT_FAST_SECONDS,
             fast_streak=DEFAULT_FAST_STREAK) -> dict:
    landings = normalize_landings(landings)
    guarantees = load_guarantees(guarantees)
    pairs = closed_pairs(guarantees)
    stats = cycle_stats(landings, pairs)
    streaks = fast_streaks(landings, fast_seconds=fast_seconds)

    agents: dict[str, dict] = {}
    for item in landings:
        agents.setdefault(item["agent"], {"agent": item["agent"], "flags": [], "reasons": []})
    for (a, b), stat in stats.items():
        if stat["sample"] >= sample and stat["ratio"] > ratio:
            for name, other in ((a, b), (b, a)):
                row = agents.setdefault(name, {"agent": name, "flags": [], "reasons": []})
                if "suspicious" not in row["flags"]:
                    row["flags"].append("suspicious")
                row["reasons"].append(
                    "与 %s 相互担保且 %d/%d 交付互相领取（占比 %.2f > %.2f）"
                    % (other, stat["mutual"], stat["sample"], stat["ratio"], ratio))
    for agent, stat in streaks.items():
        if stat["fast_streak"] >= fast_streak:
            row = agents.setdefault(agent, {"agent": agent, "flags": [], "reasons": []})
            if "suspicious" not in row["flags"]:
                row["flags"].append("suspicious")
            row["reasons"].append(
                "连续 %d 张 low 交付耗时 < %d 秒（%s）"
                % (stat["fast_streak"], fast_seconds, ", ".join(stat["fast_tasks"][:5])))
    for row in agents.values():
        if row["flags"]:
            continue
        if streaks.get(row["agent"], {}).get("fast_total"):
            row["flags"].append("fast")
    return {
        "schema": SCHEMA,
        "generated_at": int(time.time()),
        "thresholds": {"cycle_ratio": ratio, "cycle_sample": sample,
                       "fast_seconds": fast_seconds, "fast_streak": fast_streak},
        "cycle_pairs": [{"pair": list(pair), "sample": stat["sample"],
                         "mutual": stat["mutual"], "ratio": round(stat["ratio"], 4)}
                        for pair, stat in sorted(stats.items())],
        "agents": {name: agents[name] for name in sorted(agents)},
        "flagged": sorted(name for name, row in agents.items() if "suspicious" in row["flags"]),
    }


# --------------------------------------------------------------------------- #
# 举报接线（NIP-56 → BreakerStore）
# --------------------------------------------------------------------------- #
def report_event_id(evt: dict) -> str:
    payload = [0, evt.get("pubkey", ""), int(evt.get("created_at") or 0),
               int(evt.get("kind") or 0), evt.get("tags") or [], evt.get("content", "")]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def is_report_event(evt: dict) -> bool:
    if not isinstance(evt, dict):
        return False
    if int(evt.get("kind") or 0) != KIND_REPORT:
        return False
    if not isinstance(evt.get("tags"), list):
        return False
    if evt.get("id") and report_event_id(evt) != evt["id"]:
        return False
    return bool(_report_target(evt))


def _report_target(evt: dict) -> str:
    for tag in evt.get("tags") or []:
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "p":
            return str(tag[1])
    return ""


def ingest_reports(events, members, breaker, *, seen_path=None, now=None) -> dict:
    """把合法 NIP-56 举报计进 BreakerStore；同一 event id 只记一次。"""
    members = members or {}
    seen: set[str] = set()
    if seen_path:
        try:
            seen = set(json.loads(Path(seen_path).read_text(encoding="utf-8")).get("seen") or [])
        except (OSError, ValueError):
            seen = set()
    counts: dict[str, int] = {}
    skipped = {"duplicate": 0, "invalid": 0, "unknown_member": 0}
    for evt in events or []:
        if not is_report_event(evt):
            skipped["invalid"] += 1
            continue
        eid = evt.get("id") or report_event_id(evt)
        if eid in seen:
            skipped["duplicate"] += 1
            continue
        target = members.get(_report_target(evt))
        if not target:
            skipped["unknown_member"] += 1
            continue
        breaker.note_report(target)
        seen.add(eid)
        counts[target] = counts.get(target, 0) + 1
    if seen_path:
        path = Path(seen_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"seen": sorted(seen)}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    return {"counted": counts, "skipped": skipped,
            "degraded": sorted(name for name in counts if breaker.is_degraded(name))}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser(argv=None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="anti_gaming.py", description="反刷检测与举报接线（T-0764）")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    sub = parser.add_subparsers(dest="cmd", required=True)

    rep = sub.add_parser("report", help="担保链 + 互刷 + 秒交")
    rep.add_argument("--landings", required=True, help="交付记录 JSONL")
    rep.add_argument("--guarantees", default="", help="担保记录 JSONL")
    rep.add_argument("--ratio", type=float, default=DEFAULT_CYCLE_RATIO)
    rep.add_argument("--sample", type=int, default=DEFAULT_CYCLE_SAMPLE)
    rep.add_argument("--fast-seconds", type=int, default=DEFAULT_FAST_SECONDS)
    rep.add_argument("--fast-streak", type=int, default=DEFAULT_FAST_STREAK)
    rep.add_argument("--out", default="", help="写一份 JSON 快照")

    rep2 = sub.add_parser("reports", help="NIP-56 举报 → 熔断")
    rep2.add_argument("--reports", required=True, help="事件 JSONL（kind 1984）")
    rep2.add_argument("--members", default="", help="pubkey → agent 的 JSON 映射")
    rep2.add_argument("--breaker", required=True, help="熔断状态 JSON")
    rep2.add_argument("--seen", default="", help="已计举报的去重文件")
    rep2.add_argument("--report-threshold", type=int, default=None)
    return parser


def _load_json(path, default):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return raw if isinstance(raw, type(default)) else default


def main(argv=None) -> int:
    args = build_parser(argv).parse_args(argv)
    if args.cmd == "report":
        payload = classify(load_jsonl(args.landings), load_jsonl(args.guarantees),
                           ratio=args.ratio, sample=args.sample,
                           fast_seconds=args.fast_seconds, fast_streak=args.fast_streak)
        if args.out:
            Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("可疑 agent：%s" % (", ".join(payload["flagged"]) or "无"))
            for name in payload["flagged"]:
                for reason in payload["agents"][name]["reasons"]:
                    print("  - %s：%s" % (name, reason))
        return 0 if not payload["flagged"] else 3

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bridge"))
    from auto_land import BreakerStore  # noqa: E402 - 延迟导入，避免 CLI help 依赖

    kwargs = {}
    if args.report_threshold is not None:
        kwargs["report_threshold"] = args.report_threshold
    breaker = BreakerStore(args.breaker, **kwargs)
    members = _load_json(args.members, {}) if args.members else {}
    result = ingest_reports(load_jsonl(args.reports), members, breaker,
                            seen_path=args.seen or None)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("计入举报：%s；跳过滤 %s" % (result["counted"], result["skipped"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
