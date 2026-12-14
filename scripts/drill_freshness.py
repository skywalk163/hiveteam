#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D1 演练器：把「停刷新 → 变红 → 恢复 → 回绿」跑成三段可回放的证据。

只对**快照副本**动手，绝不触碰线上 `status.json`：
  阶段 1  把副本的时间戳改老 ≥1 小时 → `scripts/healthcheck.py` 必须 critical（退出码 2）
  阶段 2  把副本改回「刚写的」        → 必须 ok（0）
  阶段 3  删掉副本                    → 必须 critical（文件缺失不许给 ok）

输出 `{"stage1":"critical","stage2":"ok","stage3":"critical","pass":true}`；三段全对退 0。
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import healthcheck as hc  # noqa: E402

LEVEL_BY_CODE = {0: "ok", 1: "warn", 2: "critical"}


def _now():
    return datetime.now(timezone.utc)


def age_copy(path, *, minutes_ago):
    """把副本改成「minutes_ago 分钟前生成」——dict 形态改 generated_at，list 形态改 mtime。"""
    with open(path, "rb") as f:
        data = json.loads(f.read().decode("utf-8-sig"))
    if isinstance(data, dict) and "generated_at" in data:
        data["generated_at"] = (_now() - timedelta(minutes=minutes_ago)).isoformat()
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    else:
        ts = (_now() - timedelta(minutes=minutes_ago)).timestamp()
        os.utime(path, (ts, ts))
    return path


def run_check(path):
    """跑一次 healthcheck，返回 (level, code)。stdout 吞掉，失败不抛。"""
    devnull = open(os.devnull, "w")
    old = sys.stdout
    try:
        sys.stdout = devnull
        code = hc.main(["--status-file", path, "--quiet"])
        sys.stdout = old
    finally:
        devnull.close()
    return LEVEL_BY_CODE.get(code, "critical"), code


def main(argv=None):
    ap = argparse.ArgumentParser(description="新鲜度断/恢复演练（只动副本）")
    ap.add_argument("--status-file", required=True, help="快照样本（会被复制，原件不改）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也输出 JSON）")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.status_file):
        print(json.dumps({"error": "样本不存在：%s" % args.status_file, "pass": False}, ensure_ascii=False))
        return 1

    tmpdir = tempfile.mkdtemp(prefix="drill-")
    copy = os.path.join(tmpdir, "status.json")
    out = {"stage1": "skipped", "stage2": "skipped", "stage3": "skipped", "pass": False}
    try:
        shutil.copyfile(args.status_file, copy)
        age_copy(copy, minutes_ago=120)
        out["stage1"], _ = run_check(copy)

        age_copy(copy, minutes_ago=0)
        out["stage2"], _ = run_check(copy)

        os.remove(copy)
        out["stage3"], _ = run_check(copy)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    out["pass"] = out["stage1"] == "critical" and out["stage2"] == "ok" and out["stage3"] == "critical"
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0 if out["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
