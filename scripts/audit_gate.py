#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁的外部审计预演：拿真实采样数据造坏输入，看判据到底有没有牙。

为什么要专门写这个：定稿 G4 给 D1 的门禁配了一条防水条款——
「每条门禁要由一个不是作者的人，用作者没写过的输入把它跑红一次」。
真实理由是作者自己造 fixture 会不自觉地只覆盖自己代码里的分支（席 B 的原话：
「fixture 改一下时间就能全绿」）。

    ⚠ 本脚本自己也**不能**满足那条条款：跑它的人仍然是作者 doubao-win。
      它只能算「预演」：产物里必须标 `simulated-external`，在真第三方跑过之前，
      不得声称防水条款已满足。它唯一比"自己改 fixture"强的地方是输入取自线上真样本。

七类攻击（前六类应当命中；第七类**故意打不中**，用来记住判据的固有限度）：
    A 基线：真样本原样跑，必须绿（否则后面的红都没意义）
    B 事故注入：真实一条龄期改成 7200s，必须红
    C 洗白：尖刺后补 30 条绿样本，仍必须红（max 语义）
    D 停摆：整段平移 3 天，必须退 2（stalled）
    E 坏行：截断一条 JSON，必须退 2（bad-input）
    F 样本不足：只给 3 条，必须退 2
    G 阈值绕过：同一份红样本把 --max-age 调到 100000 —— 判据挡不住，
      只能靠「阈值写进卡面 + 输出里留痕（note）」

用法：
    python scripts/audit_gate.py --real /path/to/freshness_samples.jsonl
    python scripts/audit_gate.py --real tests/fixtures/gate_samples_ok.jsonl   # 无线上样本时
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(HERE, "windows_gate.py")


def load(path):
    rows = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                rows.append(json.loads(line))
    return rows


def from_iso(s):
    s = s[:-1] + "+00:00" if str(s).endswith("Z") else str(s)
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def dump(path, rows):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


def run_gate(path, extra=()):
    cmd = [sys.executable, GATE, "--samples", path, "--json"] + list(extra)
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    try:
        payload = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        payload = {"raw": p.stdout.strip(), "err": p.stderr.strip()}
    return p.returncode, payload


def audit(real_path):
    rows = load(real_path)
    if len(rows) < 12:
        raise ValueError("真实样本不足 12 条（%d），先让 cron 多跑一会儿再来审计" % len(rows))
    tmp = tempfile.mkdtemp(prefix="gate-audit-")
    cases = []

    def case(name, expect, path, extra=()):
        code, payload = run_gate(path, extra)
        cases.append({
            "attack": name,
            "expect_exit": list(expect),
            "got_exit": code,
            "verdict": payload.get("verdict"),
            "rounds": payload.get("rounds"),
            "max": payload.get("max"),
            "sample_gap_s": payload.get("sample_gap_s"),
            "hit": code in expect,
        })
        return code, payload

    base = os.path.join(tmp, "base.jsonl")
    dump(base, rows)
    case("A 基线（真样本原样）", (0,), base, ("--window-hours", "24", "--min-rounds", "12"))

    spike = [dict(r) for r in rows]
    spike[len(spike) // 2]["data_age_s"] = 7200.0
    p_spike = os.path.join(tmp, "spike.jsonl")
    dump(p_spike, spike)
    case("B 真样本中注入一次 7200s 冻结", (1,), p_spike, ("--window-hours", "24", "--min-rounds", "12"))

    washed = [dict(spike[len(spike) // 2])] + [dict(r) for r in rows] + [dict(rows[-1]) for _ in range(30)]
    p_wash = os.path.join(tmp, "washed.jsonl")
    dump(p_wash, washed)
    case("C 尖刺后补 30 条绿样本（洗白）", (1,), p_wash, ("--window-hours", "24", "--min-rounds", "12"))

    stale = []
    for r in rows:
        r = dict(r)
        r["ts"] = (from_iso(r["ts"]) - timedelta(days=3)).isoformat()
        stale.append(r)
    p_stale = os.path.join(tmp, "stale.jsonl")
    dump(p_stale, stale)
    case("D 采样器停摆 3 天", (2,), p_stale, ("--window-hours", "24", "--max-sample-gap", "180"))

    p_trunc = os.path.join(tmp, "truncated.jsonl")
    with open(p_trunc, "w", encoding="utf-8", newline="\n") as f:
        for i, r in enumerate(rows):
            line = json.dumps(r, ensure_ascii=False)
            f.write((line[: len(line) // 2] if i == 3 else line) + "\n")
    case("E 半行 JSON（写入中断）", (2,), p_trunc, ("--window-hours", "24"))

    p_short = os.path.join(tmp, "short.jsonl")
    dump(p_short, rows[:3])
    case("F 只有 3 条样本", (2,), p_short, ("--window-hours", "24", "--min-rounds", "12"))

    # H（T-0879 作者自领时发现的绕过点，这里固化成常态攻击）：
    # 20 行全绿 + 时间戳全塞同一分钟 —— 第一版判据判绿，因为 span=0 没人管。
    p_faked = os.path.join(tmp, "faked_ts.jsonl")
    dump(p_faked, [{"ts": rows[0]["ts"], "data_age_s": 30.0} for _ in range(20)])
    case("H 时间戳全塞同一分钟（伪造 ts）", (2,), p_faked, ("--window-hours", "24", "--min-rounds", "12"))

    code, payload = run_gate(p_spike, ("--max-age", "100000", "--json"))
    cases.append({
        "attack": "G 调宽 --max-age 到 100000（阈值绕过）",
        "expect_exit": [],
        "got_exit": code,
        "verdict": payload.get("verdict"),
        "max": payload.get("max"),
        "max_age_gate": payload.get("max_age_gate"),
        "note": payload.get("note"),
        "hit": None,
        "known_limit": "判据挡不住调参；对策是阈值写进卡面 + 输出留痕",
    })

    shutil.rmtree(tmp, ignore_errors=True)
    hits = sum(1 for c in cases if c["hit"] is True)
    checked = sum(1 for c in cases if c["hit"] is not None)
    return {
        "real_samples": real_path,
        "rows_in": len(rows),
        "cases": cases,
        "hit": hits,
        "checked": checked,
        "independent": False,
        "mode": "simulated-external",
        "note": "同一 agent 模拟：证明判据对真实坏输入有牙，不证明独立性；真第三方未跑前防水条款不算满足",
    }


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="门禁外部审计预演（真实样本造坏输入）")
    ap.add_argument("--real", required=True, help="真实采样 JSONL（ECS 上 freshness_samples.jsonl）")
    ap.add_argument("--json", action="store_true", help="输出 JSON（默认也是）")
    args = ap.parse_args(argv)

    try:
        report = audit(args.real)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["hit"] == report["checked"] else 1


if __name__ == "__main__":
    sys.exit(main())