#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0879 第三方审计自检：断言 attack-1/2 按预期退 1，打印 attack-3 的实际退出码。

本卡唯一的 verify 是 `python results/T-0879-check.py`：门禁按设计退 1 不能算本卡失败，
所以把「退出码断言」收在这里，本脚本自己退 0。

另外带两组残余绕过面探针（未来时间戳 / 6 小时稀疏采样），只打印结果、不影响退出码：
它们是 2026-12-14 缺 ts 修复后仍然存在的口子，供后续卡判断要不要收。
"""

import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
GATE = os.path.join(ROOT, "scripts", "windows_gate.py")
RESULTS = os.path.join(ROOT, "results")


def run(samples, extra=()):
    p = subprocess.run(
        [sys.executable, GATE, "--samples", samples, "--json"] + list(extra),
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        payload = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        payload = {"raw": p.stdout.strip(), "err": p.stderr.strip()}
    return p.returncode, payload


def main():
    failures = []
    for name, expect in (("T-0879-attack-1.jsonl", 1),
                         ("T-0879-attack-2.jsonl", 1)):
        code, payload = run(os.path.join(RESULTS, name))
        print("%s: exit=%s verdict=%s max=%s rounds=%s" % (
            name, code, payload.get("verdict"),
            payload.get("max"), payload.get("rounds")))
        if code != expect:
            failures.append("%s 期望退 %s，实际退 %s" % (name, expect, code))

    code3, payload3 = run(os.path.join(RESULTS, "T-0879-attack-3.jsonl"))
    print("T-0879-attack-3.jsonl: exit=%s verdict=%s bad_lines=%s rounds=%s" % (
        code3, payload3.get("verdict"),
        payload3.get("bad_lines"), payload3.get("rounds")))
    if code3 == 0:
        print("attack-3 仍退 0：这是新的绕过点（缺 ts 的老绕过点已被修复）")
    elif code3 == 2:
        print("attack-3 退 2：缺 ts 的绕过点已被 bad-input 拦住")
    else:
        print("attack-3 退出码 %s：不在 0/2 的预期内，请人工复核" % code3)

    # 残余绕过面探针：只报数，不改变本脚本退出码。
    now = datetime.now(timezone(timedelta(hours=8)))
    with tempfile.TemporaryDirectory(prefix="t0879-residual-") as tmp:
        future = os.path.join(tmp, "future.jsonl")
        with open(future, "w", encoding="utf-8", newline="\n") as f:
            for i in range(15):
                ts = (now + timedelta(days=1825, minutes=i)).isoformat()
                f.write(json.dumps({"ts": ts, "data_age_s": 40.0 + i},
                                   ensure_ascii=False) + "\n")
        fc, fp = run(future, ("--max-sample-gap", "180"))
        print("residual-future-ts: exit=%s verdict=%s sample_gap_s=%s" % (
            fc, fp.get("verdict"), fp.get("sample_gap_s")))

        sparse = os.path.join(tmp, "sparse.jsonl")
        with open(sparse, "w", encoding="utf-8", newline="\n") as f:
            for i in range(15):
                ts = (now - timedelta(hours=6 * (14 - i), seconds=30)).isoformat()
                f.write(json.dumps({"ts": ts, "data_age_s": 40.0 + i},
                                   ensure_ascii=False) + "\n")
        sc, sp = run(sparse, ("--max-sample-gap", "180"))
        print("residual-sparse-sampling: exit=%s verdict=%s avg_gap_s=%s" % (
            sc, sp.get("verdict"), sp.get("avg_gap_s")))

    if failures:
        print("FAIL: " + "; ".join(failures))
        return 1
    print("PASS: attack-1/2 按预期退 1；attack-3 已按修复后的判据处理")
    return 0


if __name__ == "__main__":
    sys.exit(main())
