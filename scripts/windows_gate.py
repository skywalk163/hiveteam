#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D1 门禁取样器：24 小时窗口的 `data_age_s` 最大值是否 ≤ 2×poll。

为什么不用「最后一条是 ok」：席 A（`docs/讨论/G4-A-方向取舍.md`）点过这个坑——
cron 停摆几小时后手工刷一次，最后一条照样是 ok。门禁必须看 **max**。

输入：JSONL 采样文件，每行 `{"ts":"<ISO>","data_age_s":<数>}`；允许空行与 `#` 注释。
输出：`{"rounds":N,"min":..,"max":..,"over_warn":..,"over_critical":..,"span_hours":..,"verdict":..}`
退出码：0 = 有界，1 = 超门禁，2 = 样本不足/输入不可用（**样本不够不许判 ok**）。
"""

import argparse
import json
import sys
from datetime import datetime, timezone


def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def parse_ts(text):
    if not text:
        return None
    s = str(text).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_samples(path):
    """返回 (样本 list[dict], 坏行数)。坏行不静默丢：计数后在 main 里判。"""
    rows, bad = [], 0
    with open(path, "rb") as f:
        for raw in f.read().decode("utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            try:
                item = json.loads(line)
                age = float(item["data_age_s"])
            except (ValueError, KeyError, TypeError):
                bad += 1
                continue
            rows.append({"ts": parse_ts(item.get("ts")), "data_age_s": age})
    return rows, bad


def summarize(rows, max_age, warn_age):
    ages = [r["data_age_s"] for r in rows]
    stamps = [r["ts"] for r in rows if r["ts"]]
    span_hours = 0.0
    if len(stamps) >= 2:
        span_hours = (max(stamps) - min(stamps)).total_seconds() / 3600.0
    result = {
        "rounds": len(rows),
        "min": min(ages) if ages else None,
        "max": max(ages) if ages else None,
        "mean": round(sum(ages) / len(ages), 1) if ages else None,
        "over_warn": sum(1 for a in ages if a > warn_age),
        "over_max": sum(1 for a in ages if a > max_age),
        "span_hours": round(span_hours, 2),
        "max_age_gate": max_age,
    }
    if not ages:
        result["verdict"] = "critical"
    elif result["max"] > max_age:
        result["verdict"] = "red"
    elif result["over_warn"]:
        result["verdict"] = "warn"
    else:
        result["verdict"] = "ok"
    return result


def main(argv=None):
    _safe_stdout()
    ap = argparse.ArgumentParser(description="24h 窗口新鲜度门禁取样器")
    ap.add_argument("--samples", required=True, help="JSONL 采样文件")
    ap.add_argument("--max-age", type=float, default=600.0, help="门禁上限（秒），默认 600 = 2×5 分钟 poll")
    ap.add_argument("--warn-age", type=float, default=300.0, help="单点告警线（秒），默认 300")
    ap.add_argument("--min-rounds", type=int, default=12, help="最少样本数，不够判 2")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    args = ap.parse_args(argv)

    try:
        rows, bad = load_samples(args.samples)
    except OSError as exc:
        print(json.dumps({"error": "读不了采样文件：%s" % exc}, ensure_ascii=False))
        return 2

    result = summarize(rows, args.max_age, args.warn_age)
    result["bad_lines"] = bad
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))

    if bad:
        return 2
    if result["rounds"] < args.min_rounds:
        return 2
    return 0 if result["verdict"] in ("ok", "warn") else 1


if __name__ == "__main__":
    sys.exit(main())
