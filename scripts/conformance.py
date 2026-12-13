#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G3-T05 互操作一致性套件（Conformance Kit）。

    python3 scripts/conformance.py --target mcp --report /tmp/conf-mcp.json
    python3 scripts/conformance.py --target cli
    python3 scripts/conformance.py --selftest          # 只验证套件本身（含反例自检）

报告字段固定五个：`case / expected / actual / evidence / hint`，直接可贴进卡面证据、可被 CI 读。
失败点名到用例，退出码 1；套件自身坏了（用例表缺项、反例没被判失败）退出 2。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "conformance"))
sys.path.insert(0, str(ROOT / "examples" / "mcp"))

SCHEMA = "hiveteam.conformance.v1"


def load_cases():
    import cases as cases_mod
    return cases_mod


def run_target(target: str, keep: bool = False, only: list[str] | None = None) -> dict:
    cases_mod = load_cases()
    if target not in ("mcp", "cli"):
        raise SystemExit("未知 target：%s（只认 mcp / cli）" % target)
    tmp = Path(tempfile.mkdtemp(prefix="conformance-%s-" % target))
    started = time.time()
    rows = []
    try:
        env = cases_mod.Env(tmp)
        for name, expected, hint in cases_mod.CASES[target]:
            if only and name not in only:
                continue
            runner = cases_mod.RUNNERS[target][name]
            t0 = time.time()
            try:
                actual, evidence, ok = runner(env)
            except Exception as exc:  # noqa: BLE001 —— 用例自己崩了也算失败，但要说清在哪
                actual = "用例执行异常：%s: %s" % (type(exc).__name__, exc)
                evidence = "见 --report 的 case=%s；单独复现：python3 -m pytest -q tests/test_conformance.py -k %s" % (name, name)
                ok = False
            rows.append({
                "case": name,
                "expected": expected,
                "actual": str(actual),
                "evidence": str(evidence)[:400],
                "hint": hint,
                "ok": bool(ok),
                "seconds": round(time.time() - t0, 2),
            })
    finally:
        if keep:
            print("临时目录保留在 %s" % tmp, file=sys.stderr)
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(1 for r in rows if r["ok"])
    report = {
        "schema": SCHEMA,
        "target": target,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "seconds": round(time.time() - started, 2),
        "cases": rows,
        "summary": {"total": len(rows), "passed": passed,
                    "failed": len(rows) - passed, "ok": passed == len(rows)},
        "notes": [
            "全程离线：临时目录 + 确定性演示密钥，不连生产、不读生产密钥。",
            "只做兼容基线，不承诺零适配；厂商特有用例应放 adapters/。",
        ],
    }
    return report


def print_summary(report: dict) -> None:
    print("== conformance：target=%s，%s" % (report["target"],
                                            "PASS" if report["summary"]["ok"] else "FAIL"))
    for row in report["cases"]:
        print("  %s  %-20s %s" % ("PASS" if row["ok"] else "FAIL", row["case"], row["actual"]))
        if not row["ok"]:
            print("        期望：%s" % row["expected"])
            print("        hint：%s" % row["hint"])
    print("== 合计 %d/%d 通过，用时 %.1fs"
          % (report["summary"]["passed"], report["summary"]["total"], report["seconds"]))


def selftest() -> int:
    """套件自检：表结构 + 反例自检（故意不幂等的假客户端必须被判失败）。"""
    checks = []

    def check(name, cond, detail=""):
        checks.append((name, bool(cond), detail))
        print("%s %s%s" % ("PASS" if cond else "FAIL", name,
                           ("  —— " + detail) if detail and not cond else ""))

    cases_mod = load_cases()
    for target in ("mcp", "cli"):
        names = [c[0] for c in cases_mod.CASES[target]]
        check("%s 用例表 10 条且不重复" % target,
              len(names) == 10 and len(set(names)) == 10, str(names))
        check("%s 每条都有 expected 与 hint" % target,
              all(c[1].strip() and c[2].strip() for c in cases_mod.CASES[target]))
        check("%s 用例都能找到 runner" % target,
              all(n in cases_mod.RUNNERS[target] for n in names))

    # 反例自检：假 server 允许重复提交，套件判定必须是 FAIL
    import jsonrpc_min
    tmp = Path(tempfile.mkdtemp(prefix="conformance-selftest-"))
    try:
        events = tmp / "events.jsonl"
        fake = [sys.executable, str(ROOT / "tests" / "conformance" / "fake_nonidempotent.py"),
                str(events)]
        with jsonrpc_min.StdioClient(fake, cwd=str(ROOT)) as client:
            client.initialize()
            client.call("card_create", {"room": "hiveteam", "title": "反例"})
            lease = client.call("card_claim", {"room": "hiveteam", "tid": "T-9001"})["lease_id"]
            payload = {"room": "hiveteam", "tid": "T-9001", "lease_id": lease,
                       "summary": "反例第一次"}
            client.call("card_submit", payload)
            second = client.call("card_submit", payload)
        rows = [json.loads(x) for x in events.read_text(encoding="utf-8").splitlines() if x.strip()]
        detected = not (second.get("idempotent") is True and len(rows) == 1)
        check("故意不幂等的假客户端被判失败（%d 条重复事件）" % len(rows), detected,
              "idempotent=%s events=%d" % (second.get("idempotent"), len(rows)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [n for n, ok, _ in checks if not ok]
    print("\nconformance selftest：%d/%d 通过" % (len(checks) - len(failed), len(checks)))
    if failed:
        print("失败项：" + "；".join(failed))
        return 2
    print("conformance selftest OK")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="conformance.py", description="HiveTeam 互操作一致性套件")
    ap.add_argument("--selftest", action="store_true", help="只验证套件本身（含反例自检）")
    ap.add_argument("--target", default="mcp", choices=["mcp", "cli", "all"])
    ap.add_argument("--report", default="", help="机器报告的落盘路径（JSON）")
    ap.add_argument("--keep", action="store_true", help="保留临时目录便于复盘")
    ap.add_argument("--only", default="", help="只跑这几条（逗号分隔，排查用；报告结构不变）")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    targets = ["mcp", "cli"] if args.target == "all" else [args.target]
    only = [x.strip() for x in args.only.split(",") if x.strip()]
    reports = []
    for target in targets:
        report = run_target(target, keep=args.keep, only=only)
        print_summary(report)
        reports.append(report)
    payload = reports[0] if len(reports) == 1 else {
        "schema": SCHEMA, "target": "all", "reports": reports,
        "summary": {"total": sum(r["summary"]["total"] for r in reports),
                    "passed": sum(r["summary"]["passed"] for r in reports),
                    "failed": sum(r["summary"]["failed"] for r in reports),
                    "ok": all(r["summary"]["ok"] for r in reports)}}
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
        print("报告：%s" % args.report)
    return 0 if payload["summary"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
