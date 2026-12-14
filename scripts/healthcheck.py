#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看板数据面新鲜度判据（D1「灯」的离线版）。

它只判一句话：**这份快照有多老，算 ok / warn / critical 哪一档**。
不联网、不需要 ECS、不写任何文件——所以任何 agent 都能在交活前自证「我这次改动没让灯变红」。

判什么：
  * `--status-file`：原始卡列表（`hive.py status --json` 的产物）；也接受 `{"generated_at": ..., "cards": [...]}` 形态。
    纯列表形态按文件 mtime 估算龄期；带 `generated_at` 的形态按该字段算，**测试时可用 `--now` 固定时钟**。
  * `--summary`：`/api/summary` 落盘文件；有它就用 `meta.data_age_s` / `meta.data_level`，优先级高于 `--status-file`。

退出码：0 = ok，1 = warn，2 = critical（文件缺失、坏 JSON、空列表一律 2，不许给 ok）。

用法：
    python scripts/healthcheck.py --status-file status.json
    python scripts/healthcheck.py --status-file status.json --json --quiet
    python scripts/healthcheck.py --status-file tests/fixtures/status_stale.json --now 2026-12-14T14:00:00+08:00

Windows 上没有 `python3` 时用 `python`，等价。
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

DEFAULT_WARN_MIN = 10.0      # 与 scripts/dashboard_api.py 的 DEFAULT_DATA_WARN_S 对齐
DEFAULT_CRITICAL_MIN = 30.0  # 与 DEFAULT_DATA_CRITICAL_S 对齐

INSIDE = (" ", "\n", "\r", "\t")


def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def parse_ts(text):
    """解析 ISO 时间（容错 `Z` 与 `+08:00`）。失败返回 None。"""
    if not text:
        return None
    s = str(text).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_status(path):
    """返回 (generated_at_text, cards)。坏输入抛 ValueError。"""
    with open(path, "rb") as f:
        raw = f.read()
    if not raw.strip():
        raise ValueError("文件为空")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("不是合法 JSON：%s" % exc)
    if isinstance(data, list):
        return None, data
    if isinstance(data, dict):
        cards = data.get("cards")
        if isinstance(cards, list):
            return data.get("generated_at"), cards
    raise ValueError("既不是卡列表，也不是带 cards 的对象")


def age_from_status(now, path, generated_at):
    if generated_at:
        dt = parse_ts(generated_at)
        if dt is None:
            raise ValueError("generated_at 不是可解析的时间：%s" % generated_at)
        return max(0.0, (now - dt).total_seconds())
    return max(0.0, now.timestamp() - os.stat(path).st_mtime)


def judge(age_s, warn_s, critical_s):
    if age_s >= critical_s:
        return "critical"
    if age_s >= warn_s:
        return "warn"
    return "ok"


def main(argv=None):
    _safe_stdout()
    ap = argparse.ArgumentParser(description="看板数据面新鲜度判据（离线）")
    ap.add_argument("--status-file", default="", help="原始卡列表 JSON（或 {generated_at, cards}）")
    ap.add_argument("--summary", default="", help="/api/summary 落盘文件（优先使用其中的 data_age_s）")
    ap.add_argument("--warn-minutes", type=float, default=DEFAULT_WARN_MIN, help="warn 阈值（分钟），默认 10")
    ap.add_argument("--critical-minutes", type=float, default=DEFAULT_CRITICAL_MIN, help="critical 阈值（分钟），默认 30")
    ap.add_argument("--warn-hours", type=float, default=0.0, help="按小时覆盖 warn 阈值（>0 时生效）")
    ap.add_argument("--critical-hours", type=float, default=0.0, help="按小时覆盖 critical 阈值（>0 时生效）")
    ap.add_argument("--now", default="", help="固定当前时间（ISO），用于可复现测试")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    ap.add_argument("--quiet", action="store_true", help="只留退出码，不打印")
    args = ap.parse_args(argv)

    warn_s = (args.warn_hours * 3600.0) if args.warn_hours > 0 else args.warn_minutes * 60.0
    critical_s = (args.critical_hours * 3600.0) if args.critical_hours > 0 else args.critical_minutes * 60.0
    if critical_s < warn_s:
        warn_s, critical_s = critical_s, warn_s

    now = parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        print("time data %r does not match format '--now'" % args.now)
        return 2

    result = {
        "level": "critical",
        "data_age_s": None,
        "cards_total": 0,
        "cards_ready": 0,
        "reasons": [],
        "thresholds": {"warn_s": warn_s, "critical_s": critical_s},
        "checked_at": now.astimezone(timezone.utc).isoformat(),
        "source": None,
    }

    # 1) summary 优先
    if args.summary:
        try:
            with open(args.summary, "rb") as f:
                sumj = json.loads(f.read().decode("utf-8-sig"))
            meta = sumj.get("meta") or {}
            counts = sumj.get("counts") or {}
            if meta.get("data_age_s") is not None:
                result["source"] = "summary:meta.data_age_s"
                result["data_age_s"] = float(meta["data_age_s"])
                result["cards_total"] = int(counts.get("total") or 0)
                result["cards_ready"] = int(counts.get("ready") or 0)
                result["level"] = judge(result["data_age_s"], warn_s, critical_s)
                if result["level"] != "ok":
                    result["reasons"].append(
                        "快照龄期 %.0fs 超过 %s 阈值 %.0fs"
                        % (result["data_age_s"], "warn" if result["level"] == "warn" else "critical",
                           warn_s if result["level"] == "warn" else critical_s)
                    )
                return emit(result, args.quiet)
            result["reasons"].append("summary 里没有 meta.data_age_s")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            result["reasons"].append("summary 读不了：%s" % exc)

    # 2) status 文件
    if not args.status_file:
        result["reasons"].append("既没有可用的 --summary，也没有给 --status-file")
        result["level"] = "critical"
        return emit(result, args.quiet)

    path = args.status_file
    if not os.path.isfile(path):
        result["level"] = "critical"
        result["reasons"].append("快照文件不存在：%s" % path)
        return emit(result, args.quiet)

    try:
        generated_at, cards = load_status(path)
        result["cards_total"] = len(cards)
        result["cards_ready"] = sum(1 for c in cards if isinstance(c, dict) and c.get("state") == "ready")
        if not cards:
            raise ValueError("卡列表为空（出数失败不能让判据变绿）")
        result["data_age_s"] = age_from_status(now, path, generated_at)
    except ValueError as exc:
        result["level"] = "critical"
        result["reasons"].append(str(exc))
        return emit(result, args.quiet)

    result["source"] = "status:generated_at" if generated_at else "status:mtime"
    result["level"] = judge(result["data_age_s"], warn_s, critical_s)
    if result["level"] != "ok":
        limit = warn_s if result["level"] == "warn" else critical_s
        result["reasons"].append(
            "快照龄期 %.0fs（%.1f 分钟）超过 %s 阈值 %.0fs" % (result["data_age_s"], result["data_age_s"] / 60.0, result["level"], limit)
        )
    return emit(result, args.quiet)


def emit(result, quiet):
    if not quiet:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return {"ok": 0, "warn": 1, "critical": 2}.get(result["level"], 2)


if __name__ == "__main__":
    sys.exit(main())
