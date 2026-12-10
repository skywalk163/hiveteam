#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""声誉复算（T-0763）：第三个⼈拿同样的输入，能不能算出同一个分。

输入：
  * `<hive>/.hive/auto-land-audit.jsonl`（主控侧独占写，agent 不能自报）
  * `results/<task_ref>/audit.json`（T-0762 的审计结论，可选）

输出：
  * 默认与 `python scripts/reputation.py build` **逐字段一致**（同一 `--now`）；
  * `--details-out` 另存明细：每个 ref 的 score + 每条交付的 task/commit/reverted + 缺审计的卡。

公式只有一份：全部走 `bridge/reputation.py` 的 `recompute()`，本脚本不做算术。

    python scripts/rep_replay.py --hive-dir ../hive --json
    python scripts/rep_replay.py --audit <jsonl> --results-dir results --details-out /tmp/d.json

退出码：0 正常；1 无审计行；2 参数/环境错。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parent.parent
if str(ROOT / "bridge") not in sys.path:
    sys.path.insert(0, str(ROOT / "bridge"))

import reputation as rep  # noqa: E402


def _default_hive_dir() -> Path:
    env = os.environ.get("HIVE_DIR", "")
    if env:
        return Path(env)
    for cand in (ROOT.parent / "hive", ROOT / "hive"):
        if (cand / "hive.py").is_file():
            return cand
    return ROOT.parent / "hive"


def load_audit_verdicts(results_dir: Path) -> dict:
    """`results/<task_ref>/audit.json` → {task_ref: verdict}。只读，坏文件跳过。"""
    out = {}
    if not results_dir or not results_dir.is_dir():
        return out
    for case in sorted(results_dir.iterdir()):
        path = case / "audit.json"
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        verdict = str(payload.get("verdict") or "")
        if verdict:
            out[case.name] = verdict
    return out


def missing_evidence(details: dict, verdicts: dict) -> list:
    """哪些交付还没有审计结论（不代表扣分，只是「证据缺口」）。"""
    gaps = []
    for ref, entry in details.items():
        for row in entry.get("rows") or []:
            task = str(row.get("task") or "")
            if task and task not in verdicts:
                gaps.append({"ref": ref, "task": task, "commit": (row.get("commit") or "")[:12]})
    return gaps


def replay(audit_path: Path, results_dir: Path, *, now=None) -> tuple:
    rows = rep.load_audit(audit_path)
    payload, detail = rep.recompute(rows, now=now)
    verdicts = load_audit_verdicts(results_dir)
    for entry in detail.values():
        for row in entry.get("rows") or []:
            row["audit"] = verdicts.get(str(row.get("task") or ""), "")
    return payload, detail, missing_evidence(detail, verdicts), verdicts


def main(argv=None):
    ap = argparse.ArgumentParser(description="声誉复算（T-0763）")
    ap.add_argument("--hive-dir", default=str(_default_hive_dir()))
    ap.add_argument("--audit", default="", help="审计 JSONL（默认 <hive>/.hive/auto-land-audit.jsonl）")
    ap.add_argument("--results-dir", default="", help="T-0762 的 results/（可选）")
    ap.add_argument("--now", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--details-out", default="")
    args = ap.parse_args(argv)

    audit_path = Path(args.audit) if args.audit else rep.default_audit_path(Path(args.hive_dir))
    if not audit_path.is_file():
        print("缺审计文件：%s（没走过 auto-land 就没有声誉，这是设计）" % audit_path, file=sys.stderr)
        return 1
    now = args.now or None
    payload, detail, gaps, verdicts = replay(audit_path, Path(args.results_dir) if args.results_dir else None,
                                             now=now)

    if args.details_out:
        out = Path(args.details_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"agents": detail, "missing_audit": gaps,
                                   "audit_verdicts": verdicts}, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("审计行：%d 入账 / %d 忽略；agent：%d 个"
              % (payload["rows"], payload["skipped"], len(payload["agents"])))
        for ref, entry in detail.items():
            print("  %-28s score=%4d 交付=%d 干净=%d 撤回=%d"
                  % (ref, entry["score"], entry["deliveries"], entry["clean"], entry["reverted"]))
        if gaps:
            print("证据缺口 %d 条（不影响分数）：%s" % (
                len(gaps), ", ".join("%s/%s" % (g["task"], g["commit"]) for g in gaps[:8])))
    return 0 if payload["rows"] else 1


if __name__ == "__main__":
    sys.exit(main())
