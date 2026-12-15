#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""卡源信号盘点（T-0886）：先问「哪类信号真能出可领的卡」，再谈造卡。

为什么先盘点：`ready=0` 是结构性的，建卡全靠人写；但直接让机器造卡，最可能的结果是灌一堆
没人能领的垃圾卡。所以 `T-0886` 只做 `--survey`：四类信号各跑一次统计，**不写任何文件**，
把「可用性 / 样本数 / 去重后候选 / 预计假阳性来源」摊开，由人决定先做哪两类。

四类信号（全部离线可读）：

* `audit_report` —— `reports/leaks-*.json` 里已落的审计发现（detail / title 两个桶）；
* `audit_live`   —— 现跑一次 `scripts/audit_public_leaks.py --root <协调仓>`，与上面互为去重来源；
* `doc_drift`    —— 文档里写的阈值与代码常量对不上（如 600/1800）；
* `test_gap`     —— `scripts/*.py` 没有任何测试引用（外加 xfail 存量计数）。

用法：

    python scripts/card_forge.py --survey --json
    python scripts/card_forge.py --survey --leaks-root ../hive --json

退出码：0 = 正常出表；2 = 输入不可用（仓库根不存在等）。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT_DEFAULT = Path(__file__).resolve().parents[1]

# 文档数字 ↔ 代码常量 的对照表（`doc_drift` 就查这几组，查不到算漂移）
DRIFT_PAIRS = [
    {
        "name": "看板 warn 阈值",
        "code": ("scripts/dashboard_api.py", r"DEFAULT_DATA_WARN_S\s*=\s*([\d.]+)"),
        "doc": "docs/看板-新鲜度口径.md",
    },
    {
        "name": "看板 critical 阈值",
        "code": ("scripts/dashboard_api.py", r"DEFAULT_DATA_CRITICAL_S\s*=\s*([\d.]+)"),
        "doc": "docs/看板-新鲜度口径.md",
    },
]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


# ---------------------------------------------------------------- 各信号


def survey_audit_report(root: Path, reports_dir: Path) -> dict:
    reports = sorted(reports_dir.glob("leaks-*.json"))
    if not reports:
        return {"signal": "audit_report", "available": False, "samples": 0, "candidates": 0,
                "reason": "reports/ 里没有 leaks-*.json", "items": []}
    doc = json.loads(_read(reports[-1]) or "{}")
    items = []
    for bucket in ("detail", "title"):
        for hit in doc.get(bucket, []) or []:
            tid = str(hit.get("id", "")).strip()
            if not tid:
                continue
            items.append({"key": tid, "bucket": bucket, "reason": str(hit.get("reason", ""))[:80]})
    return {
        "signal": "audit_report",
        "available": True,
        "samples": len(items),
        "candidates": len({it["key"] for it in items}),
        "reason": f"取最新报告 {reports[-1].name}",
        "items": items[:20],
    }


def _run_leaks_audit(leaks_root: Path) -> dict:
    """现跑一次公开投影审计。测试里会 monkeypatch 掉，避免依赖子进程。"""
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT_DEFAULT / "scripts" / "audit_public_leaks.py"),
            "--root",
            str(leaks_root),
            "--brief",
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RuntimeError(proc.stderr.strip()[:200] or f"rc={proc.returncode}")
    return json.loads(proc.stdout)


def survey_audit_live(leaks_root: Path | None) -> dict:
    if leaks_root is None:
        return {"signal": "audit_live", "available": False, "samples": 0, "candidates": 0,
                "reason": "没给 --leaks-root（协调仓），跳过活体审计", "items": []}
    if not (leaks_root / "tasks").is_dir():
        return {"signal": "audit_live", "available": False, "samples": 0, "candidates": 0,
                "reason": f"{leaks_root} 下没有 tasks/", "items": []}
    doc = _run_leaks_audit(leaks_root)
    items = []
    for bucket in ("detail", "title"):
        for hit in doc.get(bucket, []) or []:
            tid = str(hit.get("id", "")).strip()
            if tid:
                items.append({"key": tid, "bucket": bucket, "reason": str(hit.get("reason", ""))[:80]})
    return {
        "signal": "audit_live",
        "available": True,
        "samples": len(items),
        "candidates": len({it["key"] for it in items}),
        "reason": "现跑 audit_public_leaks（会与 audit_report 撞车，靠去重收敛）",
        "items": items[:20],
    }


def survey_doc_drift(root: Path) -> dict:
    items = []
    available = 0
    for pair in DRIFT_PAIRS:
        code_rel, pattern = pair["code"]
        code_text = _read(root / code_rel)
        doc_text = _read(root / pair["doc"])
        if not code_text or not doc_text:
            continue
        m = re.search(pattern, code_text)
        if not m:
            continue
        available += 1
        value = m.group(1)
        literal = value.rstrip("0").rstrip(".") if "." in value else value
        # 必须整词匹配：「600」不能因为「3600」里含 600 就算文档对齐（本脚本首版就栽在这）
        aligned = re.search(rf"(?<![\d.]){re.escape(literal)}(?![\d.])", doc_text) if literal else None
        if aligned:
            continue
        items.append(
            {
                "key": f"doc:{pair['name']}",
                "bucket": "doc_drift",
                "reason": f"代码 {code_rel}={value}，{pair['doc']} 里找不到「{literal}」",
            }
        )
    return {
        "signal": "doc_drift",
        "available": available > 0,
        "samples": available,
        "candidates": len(items),
        "reason": f"对照 {available} 组文档/代码数字" if available else "对照表里的文件都不在",
        "items": items,
    }


def survey_test_gap(root: Path) -> dict:
    scripts = [p for p in sorted((root / "scripts").glob("*.py")) if not p.name.startswith("_")]
    tests_text = "\n".join(_read(p) for p in sorted((root / "tests").glob("test_*.py")))
    missing = [p for p in scripts if p.stem not in tests_text]
    xfail = len(re.findall(r"xfail", tests_text))
    items = [
        {"key": f"script:{p.stem}", "bucket": "test_gap", "reason": f"scripts/{p.name} 无测试引用"}
        for p in missing
    ]
    return {
        "signal": "test_gap",
        "available": bool(scripts),
        "samples": len(scripts),
        "candidates": len(missing),
        "reason": f"{len(scripts)} 个脚本，{len(missing)} 个无测试引用；测试里 xfail 标记 {xfail} 处",
        "items": items[:20],
    }


# ---------------------------------------------------------------- 汇总


def dedupe(signals: list[dict]) -> int:
    """跨信号按 key 去重，返回去重后的候选总数（同一张卡被两类信号抓到只算一条）。"""
    seen = set()
    for sig in signals:
        for item in sig.get("items", []):
            seen.add(item["key"])
    return len(seen)


def run_survey(root: Path, reports_dir: Path, leaks_root: Path | None) -> dict:
    signals = [
        survey_audit_report(root, reports_dir),
        survey_audit_live(leaks_root),
        survey_doc_drift(root),
        survey_test_gap(root),
    ]
    return {
        "root": str(root),
        "signals": signals,
        "candidates_raw": sum(sig["candidates"] for sig in signals),
        "deduped_total": dedupe(signals),
    }


def render_table(doc: dict) -> str:
    lines = ["signal          available  samples  candidates  reason"]
    for sig in doc["signals"]:
        lines.append(
            "{:<15} {:<10} {:<8} {:<11} {}".format(
                sig["signal"],
                "yes" if sig["available"] else "no",
                sig["samples"],
                sig["candidates"],
                sig["reason"],
            )
        )
    lines.append("")
    lines.append(
        f"原始候选 {doc['candidates_raw']} 条 → 去重后 {doc['deduped_total']} 条（同一张卡只算一次）"
    )
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="卡源信号盘点（T-0886）")
    parser.add_argument("--root", default=str(ROOT_DEFAULT), help="代码仓根（默认本仓）")
    parser.add_argument("--reports", default="", help="审计报告目录（默认 <root>/reports）")
    parser.add_argument("--leaks-root", default="", help="协调仓根（现跑活体审计用；不给则跳过）")
    parser.add_argument("--survey", action="store_true", help="只统计，不产卡（本卡唯一模式）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "scripts").is_dir():
        print(f"{root} 不像代码仓（没有 scripts/）", file=sys.stderr)
        return 2
    reports_dir = Path(args.reports).resolve() if args.reports else root / "reports"
    leaks_root = Path(args.leaks_root).resolve() if args.leaks_root else None

    doc = run_survey(root, reports_dir, leaks_root)
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        print(render_table(doc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())