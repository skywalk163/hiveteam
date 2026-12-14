#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D1 门禁采样器：把「这份快照有多老」每分钟落一行，喂给 `scripts/windows_gate.py`。

为什么单独一个脚本：判据（`windows_gate.py`）和演练（`drill_freshness.py`）都已经有了，
但没人按分钟取样，24h 窗口就永远是空的。本脚本就是那个取样的人。

口径与 `scripts/healthcheck.py` 一致（直接复用它的 `load_status` / `age_from_status` /
`judge`），保证「验收时看到的 age」和「采样落下的 age」是同一个数。

坏输入不许静默：文件缺失 / 坏 JSON / 空列表都写一行 `data_age_s=999999` 并标 `error`，
因为「读不出来」在门禁里等价于「数据面塌了」，不是「还没到点」。

退出码：0 = 本轮已落盘，1 = 落盘失败（写文件出错）。

用法：
    python scripts/sample_freshness.py --status-file status.json --samples freshness_samples.jsonl
    python scripts/sample_freshness.py --status-file status.json --samples out.jsonl --now 2026-12-14T14:00:00+08:00 --json
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import healthcheck  # noqa: E402  同目录复用口径，避免两套算法

BROKEN_AGE = 999999.0   # 读不出快照时的龄期：远高于任何阈值，门禁必红
DEFAULT_KEEP = 10080    # 7 天 × 每分钟


def _safe_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def sample(status_file, now, warn_s, critical_s):
    """返回一行采样 dict。坏输入不抛异常，返回带 error 的崩坏行。"""
    row = {"ts": now.isoformat(), "data_age_s": BROKEN_AGE, "level": "critical", "source": None}
    if not status_file or not os.path.isfile(status_file):
        row["error"] = "快照文件不存在：%s" % status_file
        return row
    try:
        generated_at, cards = healthcheck.load_status(status_file)
        if not cards:
            raise ValueError("卡列表为空（出数失败不能让采样变绿）")
        row["data_age_s"] = round(max(0.0, healthcheck.age_from_status(now, status_file, generated_at)), 1)
        row["source"] = "generated_at" if generated_at else "mtime"
        row["level"] = healthcheck.judge(row["data_age_s"], warn_s, critical_s)
    except (ValueError, OSError) as exc:
        row["error"] = str(exc)
    return row


def append_row(path, row, keep):
    """追加一行；超过 keep 行则只保留最后 keep//2 行（自截断，不靠 logrotate）。"""
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    if keep <= 0:
        return 0
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    if len(lines) <= keep:
        return len(lines)
    tail = lines[-(keep // 2):]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(tail)
    os.replace(tmp, path)
    return len(tail)


def main(argv=None):
    _safe_stdout()
    ap = argparse.ArgumentParser(description="D1 新鲜度采样（每分钟一行，喂 windows_gate.py）")
    ap.add_argument("--status-file", default="status.json")
    ap.add_argument("--samples", default="freshness_samples.jsonl")
    ap.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="保留多少行，超过则留最后一半；0 = 不截断")
    ap.add_argument("--warn-minutes", type=float, default=healthcheck.DEFAULT_WARN_MIN)
    ap.add_argument("--critical-minutes", type=float, default=healthcheck.DEFAULT_CRITICAL_MIN)
    ap.add_argument("--now", default="", help="固定当前时间（ISO），用于可复现测试")
    ap.add_argument("--json", action="store_true", help="把这一行打到 stdout")
    args = ap.parse_args(argv)

    now = healthcheck.parse_ts(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        print("time data %r does not match format '--now'" % args.now)
        return 1
    now = now.astimezone(timezone.utc)

    row = sample(args.status_file, now, args.warn_minutes * 60.0, args.critical_minutes * 60.0)
    try:
        rows = append_row(args.samples, row, args.keep)
    except OSError as exc:
        print("采样落盘失败：%s" % exc)
        return 1

    if args.json:
        out = dict(row)
        out["kept_rows"] = rows
        print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())