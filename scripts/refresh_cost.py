#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""刷新成本取数（T-0872）：从 `refresh.log` 里读出「跑了几轮、多久一轮、失败几轮、写了多大」。

为什么要有这个脚本：席 C（`docs/讨论/G4-C-工程成本.md`）指出「2.9 秒」是空载数字，
真实 P95 取决于 `git fetch`；而失败轮被 `[warn]` 吃掉、从不进统计——「只统计成功轮，
P95 自然好看」。本脚本把失败轮也算进分母。

日志行约定（由 `deploy/refresh_snapshot.sh` 产生）：
  `[ok] <ISO> 快照已更新 <N> bytes`      成功落盘
  `[skip] <ISO> 内容未变（sha256 …）`      内容未变，不落盘（算一轮）
  `[skip-fetch] <ISO> 距上次抓取不足 …`     跳过抓取（不算独立一轮）
  `[warn] <ISO> git fetch 失败，…`         抓取失败但继续出数（算「部分失败」，不算独立一轮）
  `[warn] <ISO> status 生成失败` / `JSON 校验失败`  整轮失败（算失败轮）

退出码：0 = 达标，1 = 触门禁（间隔中位超 `--max-gap` 或失败比超 `--max-ratio`），2 = 输入不可用。
"""

import argparse
import json
import re
import statistics
import sys
from datetime import datetime, timezone

TS_RE = re.compile(r"^\[(?P<tag>[a-z-]+)\]\s+(?P<ts>[^ ]+)\s+(?P<msg>.*)$")
BYTES_RE = re.compile(r"(\d+)\s+bytes")
FATAL_HINTS = ("status 生成失败", "JSON 校验失败", "status 生成", "快照生成失败")


def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def parse_ts(text):
    s = str(text or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_log(path):
    rows = {"ok": [], "skip": [], "warn": [], "skip-fetch": [], "other": []}
    with open(path, "rb") as f:
        for raw in f.read().decode("utf-8-sig", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            m = TS_RE.match(line)
            if not m:
                rows["other"].append({"line": line})
                continue
            tag = m.group("tag").lower()
            item = {"ts": parse_ts(m.group("ts")), "msg": m.group("msg"), "raw": line}
            if tag in rows:
                rows[tag].append(item)
            else:
                rows["other"].append(item)
    return rows


def analyze(rows):
    ok, skip, warns = rows["ok"], rows["skip"], rows["warn"]
    fatal = [w for w in warns if any(h in w["msg"] for h in FATAL_HINTS)]
    partial = [w for w in warns if w not in fatal]
    rounds = ok + skip + fatal

    bytes_list = []
    for item in ok:
        m = BYTES_RE.search(item["msg"])
        if m:
            bytes_list.append(int(m.group(1)))

    stamps = [r["ts"] for r in rounds if r["ts"]]
    stamps.sort()
    gaps = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])]

    def _p(values, q):
        if not values:
            return None
        ordered = sorted(values)
        idx = max(0, min(len(ordered) - 1, int(round(q * (len(ordered) - 1)))))
        return round(ordered[idx], 1)

    total = len(rounds)
    return {
        "rounds": total,
        "ok": len(ok),
        "skip": len(skip),
        "warn_fatal": len(fatal),
        "warn_partial": len(partial),
        "skip_fetch": len(rows["skip-fetch"]),
        "fail_ratio": round(len(fatal) / total, 4) if total else None,
        "median_gap_s": round(statistics.median(gaps), 1) if gaps else None,
        "p95_gap_s": _p(gaps, 0.95),
        "gap_max_s": round(max(gaps), 1) if gaps else None,
        "bytes_max": max(bytes_list) if bytes_list else None,
        "bytes_avg": int(sum(bytes_list) / len(bytes_list)) if bytes_list else None,
        "span_hours": round((stamps[-1] - stamps[0]).total_seconds() / 3600.0, 2) if len(stamps) >= 2 else 0.0,
    }


def main(argv=None):
    _safe_stdout()
    ap = argparse.ArgumentParser(description="refresh.log 成本取数")
    ap.add_argument("--log", required=True)
    ap.add_argument("--max-gap", type=float, default=300.0, help="轮次中位间隔上限（秒），默认 300")
    ap.add_argument("--max-ratio", type=float, default=0.1, help="失败轮占比上限，默认 0.1")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    args = ap.parse_args(argv)

    try:
        rows = parse_log(args.log)
    except OSError as exc:
        print(json.dumps({"error": "读不了日志：%s" % exc}, ensure_ascii=False))
        return 2

    info = analyze(rows)
    verdict = "ok"
    reasons = []
    if info["rounds"] == 0:
        verdict = "unusable"
        reasons.append("日志里没有任何完成轮（[ok]/[skip]/致命 [warn]）")
    else:
        if info["median_gap_s"] is not None and info["median_gap_s"] > args.max_gap:
            verdict = "red"
            reasons.append("中位间隔 %.0fs 超过门禁 %.0fs" % (info["median_gap_s"], args.max_gap))
        if info["fail_ratio"] is not None and info["fail_ratio"] > args.max_ratio:
            verdict = "red"
            reasons.append("失败轮占比 %.2f%% 超过门禁 %.0f%%" % (info["fail_ratio"] * 100, args.max_ratio * 100))

    info["verdict"] = verdict
    info["reasons"] = reasons
    info["gates"] = {"max_gap_s": args.max_gap, "max_ratio": args.max_ratio}
    print(json.dumps(info, ensure_ascii=False, sort_keys=True))

    if verdict == "unusable":
        return 2
    return 0 if verdict == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
