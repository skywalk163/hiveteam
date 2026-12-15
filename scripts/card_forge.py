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
        "verify": "python -m pytest -q tests/test_dashboard_api.py",
    },
    {
        "name": "看板 critical 阈值",
        "code": ("scripts/dashboard_api.py", r"DEFAULT_DATA_CRITICAL_S\s*=\s*([\d.]+)"),
        "doc": "docs/看板-新鲜度口径.md",
        "verify": "python -m pytest -q tests/test_dashboard_api.py",
    },
]

DRAFT_TEMPLATE = """---
id: T-0000
title: {title}
repo: {repo}
base: main
state: draft
owner: null
priority: {priority}
needs:
{needs}
paths:
{paths}
verify:
{verify}
depends_on: []
---

## 背景

{background}

## 要做什么

{action}

## 不要做什么

- 不要顺手改与本题无关的文件；不要为了过判据放宽阈值或删断言。
- 不要把「文档改了」当「代码改了」：能改代码常量就别改文档数字。

## 完成标准

1. `{verify_line}` 全绿。
2. {done_extra}

## 判据

```sh
{verify_line}
```

## 证据落点

卡面 paths 里的文件 + 判据输出。
"""


def _env(name: str) -> str:
    import os

    return os.environ.get(name, "")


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


# ---------------------------------------------------------------- 造草稿（T-0887）

TITLE_SIM = 0.8  # 与现有卡标题相似度阈值，超了就算重复

# 这些脚本天生没法用 pytest 验收：手工演练、端到端、压测、以及本身就是测试脚本。
# 硬给它们出「补单测」卡，只会逼人写一条假用例，所以直接当线索留在盘点表里。
MANUAL_TOKENS = ("e2e", "loadtest", "accept", "smoke", "manual")


def _manual_script(stem: str) -> bool:
    return stem.startswith("test_") or any(tok in stem for tok in MANUAL_TOKENS)


def build_candidates(root: Path, signals: list[dict], *, allow_weak: bool = False) -> tuple[list[dict], list[dict]]:
    """把信号条目翻成草稿候选；返回 (可出草的候选, 被拦下的条目+原因)。

    出草必须过 `hive draft lint` 的三道硬规则：repo 有 agent 登记、verify 有强验收、needs 有人认领。
    所以这里先自检，过不了的直接拦下并说清为什么——不产「看起来像卡、拿到手干不了」的东西。
    """
    ok: list[dict] = []
    blocked: list[dict] = []
    by_name = {sig["signal"]: sig for sig in signals}

    for item in by_name.get("doc_drift", {}).get("items", []):
        pair = next((p for p in DRIFT_PAIRS if item["key"].endswith(p["name"])), None)
        if not pair:
            blocked.append({"key": item["key"], "reason": "对照表里找不到这一组"})
            continue
        ok.append(
            {
                "key": item["key"],
                "signal": "doc_drift",
                "repo": "hiveteam",
                "priority": "P2",
                "title": f"文档数字对齐：{pair['name']}（{item['reason'][:40]}）",
                "needs": ["python", "pytest"],
                "paths": [pair["doc"]],
                "verify": [pair["verify"]],
                "background": f"盘点脚本发现一处文档/代码不一致：{item['reason']}。",
                "done_extra": "文档里的数字/说法与代码一致了，且改动只落在 paths 列出的文件。",
                "action": f"把 `{pair['doc']}` 里的数字改成与代码一致（或在文档里写明偏差理由），只动这一处。",
            }
        )

    for item in by_name.get("test_gap", {}).get("items", []):
        stem = item["key"].split(":", 1)[1]
        if _manual_script(stem):
            blocked.append({"key": item["key"], "reason": f"{stem} 是手工/e2e 脚本，单元测试无从下手，留作线索"})
            continue
        ok.append(
            {
                "key": item["key"],
                "signal": "test_gap",
                "repo": "hiveteam",
                "priority": "P2",
                "title": f"补测试：scripts/{stem}.py",
                "needs": ["python", "pytest"],
                "paths": [f"scripts/{stem}.py", f"tests/test_{stem}.py"],
                "verify": [f"python -m pytest -q tests/test_{stem}.py"],
                "background": f"盘点发现在 `tests/` 里没有任何用例引用 `scripts/{stem}.py`，改它属于盲改。",
                "done_extra": "新用例真的能抓 bug：临时把被测逻辑改坏（或 git stash 掉实现）时，它必须失败。",
                "action": (
                    f"给 `scripts/{stem}.py` 补最小可用测试：覆盖一条主路径 + 一条出错路径，"
                    f"用例放 `tests/test_{stem}.py`，不许为了好测去改原脚本的行为。"
                ),
            }
        )

    for name in ("audit_report", "audit_live"):
        for item in by_name.get(name, {}).get("items", []):
            reason = (
                "审计类条目只能靠 `audit_public_leaks` 复验，而 draft lint 要求 verify 含 pytest 等强验收；"
                "本轮没有对应的强验收测试，转正会被拦"
            )
            if allow_weak:
                blocked.append({"key": item["key"], "reason": reason + "（--allow-weak 也不出草：假强验收比没卡更糟）"})
            else:
                blocked.append({"key": item["key"], "reason": reason})
    return ok, blocked


def load_existing_titles(tasks_dir: Path | None) -> list[str]:
    titles = []
    if not tasks_dir or not tasks_dir.is_dir():
        return titles
    for path in tasks_dir.rglob("T-*.md"):
        for line in _read(path).splitlines()[:12]:
            if line.startswith("title:"):
                titles.append(line.split(":", 1)[1].strip())
                break
    return titles


def similar(a: str, b: str) -> float:
    from difflib import SequenceMatcher

    return SequenceMatcher(None, a, b).ratio()


def render_draft(cand: dict) -> str:
    def block(items: list[str]) -> str:
        return "\n".join(f"  - {i}" for i in items)

    return DRAFT_TEMPLATE.format(
        title=cand["title"],
        repo=cand["repo"],
        priority=cand["priority"],
        needs=block(cand["needs"]),
        paths=block(cand["paths"]),
        verify=block(cand["verify"]),
        background=cand["background"],
        action=cand["action"],
        done_extra=cand["done_extra"],
        verify_line=cand["verify"][0],
    )


def emit(candidates: list[dict], drafts_dir: Path, existing_titles: list[str], *, limit: int, dry_run: bool) -> dict:
    import hashlib
    import time

    state_path = drafts_dir / ".forge-state.json"
    state = {}
    if state_path.is_file():
        try:
            state = json.loads(_read(state_path) or "{}")
        except json.JSONDecodeError:
            state = {}

    existing_drafts = {p.name: _read(p) for p in drafts_dir.glob("*.md")} if drafts_dir.is_dir() else {}
    written, skipped = [], []
    now = time.time()

    for cand in candidates:
        if len(written) >= limit:
            skipped.append({"key": cand["key"], "reason": f"超过单次上限 {limit}"})
            continue
        if any(similar(cand["title"], title) >= TITLE_SIM for title in existing_titles):
            skipped.append({"key": cand["key"], "reason": "与现有卡标题过于相似"})
            continue
        if any(cand["title"] in text for text in existing_drafts.values()):
            skipped.append({"key": cand["key"], "reason": "drafts/ 里已有同名草稿"})
            continue
        stamp = state.get(cand["signal"], {}).get(cand["key"])
        if stamp and now - float(stamp) < 24 * 3600:
            skipped.append({"key": cand["key"], "reason": "同一信号 24 小时内已出过草稿"})
            continue

        digest = hashlib.sha1(cand["key"].encode("utf-8")).hexdigest()[:8]
        name = f"forge-{digest}.md"
        written.append({"key": cand["key"], "title": cand["title"], "draft": name})
        if not dry_run:
            drafts_dir.mkdir(parents=True, exist_ok=True)
            (drafts_dir / name).write_text(render_draft(cand), encoding="utf-8")
            state.setdefault(cand["signal"], {})[cand["key"]] = now

    if not dry_run and written:
        (drafts_dir / ".forge-state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    return {"mode": "dry-run" if dry_run else "emit", "written": written, "skipped": skipped}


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
    parser = argparse.ArgumentParser(description="卡源盘点 / 造草稿（T-0886 / T-0887）")
    parser.add_argument("--root", default=str(ROOT_DEFAULT), help="代码仓根（默认本仓）")
    parser.add_argument("--reports", default="", help="审计报告目录（默认 <root>/reports）")
    parser.add_argument("--leaks-root", default="", help="协调仓根（现跑活体审计用；不给则跳过）")
    parser.add_argument("--survey", action="store_true", help="只统计，不产卡（T-0886）")
    parser.add_argument("--emit", action="store_true", help="把候选写成 drafts/ 草稿（T-0887，需 --emit 才落盘）")
    parser.add_argument("--drafts-dir", default="", help="草稿目录；也可用环境变量 HIVE_DRAFTS_DIR")
    parser.add_argument("--tasks-dir", default="", help="现有任务卡目录（去重用）；也可用 HIVE_TASKS_DIR")
    parser.add_argument("--limit", type=int, default=5, help="单次最多出几张草稿（默认 5）")
    parser.add_argument("--dry-run", action="store_true", help="只打印候选，不落盘（默认行为）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "scripts").is_dir():
        print(f"{root} 不像代码仓（没有 scripts/）", file=sys.stderr)
        return 2
    reports_dir = Path(args.reports).resolve() if args.reports else root / "reports"
    leaks_root = Path(args.leaks_root).resolve() if args.leaks_root else None

    doc = run_survey(root, reports_dir, leaks_root)
    if args.survey or (not args.emit and not args.dry_run):
        if args.json:
            print(json.dumps(doc, ensure_ascii=False, indent=2))
        else:
            print(render_table(doc))
        return 0

    drafts_dir_text = args.drafts_dir or _env("HIVE_DRAFTS_DIR")
    if not drafts_dir_text:
        print(
            "没有草稿目录：给 --drafts-dir <协调仓>/drafts，或设环境变量 HIVE_DRAFTS_DIR。\n"
            "本脚本不猜路径——写错地方比不写更糟。",
            file=sys.stderr,
        )
        return 2
    drafts_dir = Path(drafts_dir_text).resolve()

    tasks_dir_text = args.tasks_dir or _env("HIVE_TASKS_DIR")
    tasks_dir = Path(tasks_dir_text).resolve() if tasks_dir_text else None
    if tasks_dir is None:
        guess = drafts_dir.parent / "tasks"
        tasks_dir = guess if guess.is_dir() else None

    candidates, blocked = build_candidates(root, doc["signals"])
    existing = load_existing_titles(tasks_dir)
    result = emit(candidates, drafts_dir, existing, limit=max(0, args.limit), dry_run=bool(args.dry_run) or not args.emit)
    result.update(
        {
            "drafts_dir": str(drafts_dir),
            "tasks_dir": str(tasks_dir) if tasks_dir else None,
            "candidates": len(candidates),
            "blocked": blocked,
        }
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"候选 {len(candidates)} 条，写出 {len(result['written'])} 份，跳过 {len(result['skipped'])} 条，拦下 {len(blocked)} 条")
        for item in result["written"]:
            print(f"  + {item['draft']}  {item['title']}")
        for item in result["skipped"]:
            print(f"  - {item['key']}：{item['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())