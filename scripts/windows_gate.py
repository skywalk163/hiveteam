#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D1 门禁取样器：24 小时窗口的 `data_age_s` 最大值是否 ≤ 2×poll。

为什么不用「最后一条是 ok」：席 A（`docs/讨论/G4-A-方向取舍.md`）点过这个坑——
cron 停摆几小时后手工刷一次，最后一条照样是 ok。门禁必须看 **max**。

输入：JSONL 采样文件，每行 `{"ts":"<ISO>","data_age_s":<数>}`；允许空行与 `#` 注释。
输出：`{"rounds":N,"min":..,"max":..,"over_warn":..,"over_critical":..,"span_hours":..,"verdict":..}`
退出码：0 = 有界，1 = 超门禁，2 = 样本不足/输入不可用/采样器停摆（**样本不够不许判 ok**）。

窗口语义（`T-0874` 补）：`--window-hours 24` 只取最近 24h 的样本，否则「7 天文件里的 max」
会让昨天一次三分钟抖动把今天永远判红；`--max-sample-gap 180` 则在采样器停摆时退 2 —
样本再漂亮，采样停了，「24h 窗口」也是假的。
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
    """返回 (样本 list[dict], 坏行数)。坏行不静默丢：计数后在 main 里判。

    `ts` 缺失或解析不出来也算坏行（T-0879 第三方审计绕过的口子）：
    早先只取 `data_age_s`，于是「15 行全绿、全部省略 ts」能一路走到 `verdict=ok`——
    没有时间戳就没有窗口、没有相位、也没有 avg_gap，判据等于自己放弃了一半检查。
    """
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
            ts = parse_ts(item.get("ts"))
            if ts is None:
                bad += 1
                continue
            rows.append({"ts": ts, "data_age_s": age})
    return rows, bad


def window(rows, hours, now=None):
    """只保留最近 `hours` 小时内的样本（`hours<=0` 表示不过滤）。

    为什么必须有窗口：采样文件默认留 7 天（`--keep 10080`），不筛窗口的话
    「24h 内 max」会退化成「7 天内 max」——昨天一次三分钟的抖动能让今天永远红。
    """
    if hours <= 0:
        return rows
    stamps = [r["ts"] for r in rows if r["ts"]]
    if not stamps:
        return rows
    ref = now or max(stamps)
    cutoff = ref.timestamp() - hours * 3600.0
    return [r for r in rows if not r["ts"] or r["ts"].timestamp() >= cutoff]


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
    ap.add_argument("--window-hours", type=float, default=0.0, help="只看最近 N 小时（默认 0 = 不过滤；ECS 取证用 24）")
    ap.add_argument("--max-sample-gap", type=float, default=0.0,
                    help="采样器停摆判定：最后一条样本距现在超过 N 秒即退 2（默认 0 = 不检查；ECS 用 180）")
    ap.add_argument("--min-avg-gap", type=float, default=30.0,
                    help="样本平均间隔下限（秒，默认 30）：低于它就说明 ts 被伪造或挤成一坨，退 2")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    args = ap.parse_args(argv)

    try:
        all_rows, bad = load_samples(args.samples)
    except OSError as exc:
        print(json.dumps({"error": "读不了采样文件：%s" % exc}, ensure_ascii=False))
        return 2

    rows = window(all_rows, args.window_hours)
    result = summarize(rows, args.max_age, args.warn_age)
    result["bad_lines"] = bad
    result["rows_total"] = len(all_rows)
    result["window_hours"] = args.window_hours

    # 采样器自己的心跳：样本再漂亮，只要采样停了，这个「24h 窗口」就是假的
    if args.max_sample_gap > 0:
        stamps = [r["ts"] for r in all_rows if r["ts"]]
        if not stamps:
            result["sample_gap_s"] = None
            result["verdict"] = "stalled"
        else:
            gap = (datetime.now(timezone.utc) - max(stamps)).total_seconds()
            result["sample_gap_s"] = round(gap, 1)
            if gap > args.max_sample_gap:
                result["verdict"] = "stalled"

    # 阈值可被调宽是这类判据的固有软肋（审计第 G 类攻击：同一份红样本，--max-age 调大就绿）。
    # 挡不住，但至少让"换过阈值"这件事在输出里留痕：默认 600 就是卡面值，非默认必须写进卡面。
    if abs(args.max_age - 600.0) > 1e-9:
        result["note"] = "非默认门禁 %gs（卡面值 600）；改阈值必须写进卡面，不许临时调" % args.max_age

    # 坏行时 verdict 不许说 ok/warn：退出码虽然是 2，但人只看 verdict 会以为"只是告警"
    if bad:
        result["verdict"] = "bad-input"

    # 时间戳自洽性（T-0879 审计逼出来的）：把 20 行全塞进同一分钟，span=0 也被判绿。
    # 判据本身没法证明 ts 是真的，但可以要求「样本之间的间隔与采样周期同量级」——
    # 一坨时间戳挤在一起，本身就是采样文件被伪造/被拼接的迹象。
    if args.min_avg_gap > 0:
        stamps = [r["ts"] for r in rows if r["ts"]]
        if len(stamps) >= 3:
            span_s = (max(stamps) - min(stamps)).total_seconds()
            avg_gap = span_s / (len(stamps) - 1)
            result["avg_gap_s"] = round(avg_gap, 1)
            if avg_gap < args.min_avg_gap:
                result["verdict"] = "bad-timing"

    print(json.dumps(result, ensure_ascii=False, sort_keys=True))

    if bad:
        return 2
    if result["rounds"] < args.min_rounds:
        return 2
    if result["verdict"] == "stalled":
        return 2
    if result["verdict"] == "bad-timing":
        return 2
    return 0 if result["verdict"] in ("ok", "warn") else 1


if __name__ == "__main__":
    sys.exit(main())
