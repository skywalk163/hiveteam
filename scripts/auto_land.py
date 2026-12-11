#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""受限自动合入 bot 的命令行入口（M2，T-0752）。

核心：**七条护栏全过才让主控代跑 `hive land`**；任一不过就退回人工。
外部 agent 永远不碰 `main`——它只送 `task/<tid>` 分支，主控侧跑这一条命令。

用法
----
    # 只看决定，不合入（建议先跑这个）
    python scripts/auto_land.py plan T-0752 --hive-dir ../hive --repo ../hiveteam

    # 过护栏后代跑 hive land --apply，并写 card.landed 审计
    python scripts/auto_land.py apply T-0752 --hive-dir ../hive --repo ../hiveteam

    # 熔断/审计
    python scripts/auto_land.py breaker
    python scripts/auto_land.py audit --limit 10
    python scripts/auto_land.py report <agent>            # 记一条 NIP-56 举报
    python scripts/auto_land.py revert-record T-0752 --agent <agent> --commit <sha>
    python scripts/auto_land.py recover <agent> --by-human  # 人钥重新担保后才恢复

退出码：0 = 允许/已合入；1 = 退回人工；2 = 环境/参数错误。

开关（三层回滚里的第一层）：`HIVE_AUTO_LAND=0` 全局关闭，任何卡都退回人工。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT / "bridge"))

from auto_land import (  # noqa: E402
    AutoLander,
    AuditLog,
    BreakerStore,
    DEFAULT_REPORT_THRESHOLD,
    DEFAULT_REVERT_STREAK,
    Decision,
)


def _state_dir(hive_dir: Path) -> Path:
    return Path(os.environ.get("AUTO_LAND_STATE_DIR") or (hive_dir / ".hive"))


def _stores(args):
    hive_dir = Path(args.hive_dir).expanduser().resolve()
    state = _state_dir(hive_dir)
    breaker = BreakerStore(
        state / "auto-land-breaker.json",
        revert_streak=args.revert_streak,
        report_threshold=args.report_threshold,
    )
    audit = AuditLog(state / "auto-land-audit.jsonl")
    lander = AutoLander(
        hive_dir=hive_dir,
        repo=Path(args.repo).expanduser().resolve(),
        breaker=breaker,
        audit=audit,
        python=args.python,
    )
    return lander, breaker, audit


def _gov_auto_land_block():
    """董事会全局开关（`governance/auto_land_state.json`）。

    规则（T-0774）：
      * 文件不存在 → 返回 None，**完全回落到原有 `HIVE_AUTO_LAND` 环境变量行为**；
      * `enabled=false` → 返回原因，`plan/apply` 一律退回人工；
      * `enabled=true`  → 返回 None（不覆盖单卡护栏）。
    回滚：删掉该文件即回到 env 单层开关，无需改代码。
    """
    base = os.environ.get("HIVE_GOVERNANCE_DIR") or str(Path(__file__).resolve().parents[1] / "governance")
    path = Path(base) / "auto_land_state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if data.get("enabled") is False:
        return "governance/auto_land_state.json: enabled=false（凭证 %s，by %s）" % (
            str(data.get("receipt") or "-")[:12], ",".join(data.get("by") or []) or "-")
    return None


def _emit(obj, as_json):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(obj.summary() if isinstance(obj, Decision) else json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_plan(args) -> int:
    blocked = _gov_auto_land_block()
    if blocked:
        print("全局 auto-land 已被董事会关闭 -> 退回人工。%s" % blocked)
        return 1
    lander, _breaker, _audit = _stores(args)
    decision = lander.evaluate(args.task)
    if args.json:
        print(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(decision.summary())
        if decision.allow:
            print("\n结论：七条护栏全过 —— 可以 `auto_land.py apply` 让主控代跑 hive land。")
        else:
            print("\n结论：退回人工（缺一条都不放行）。")
    return 0 if decision.allow else 1


def cmd_apply(args) -> int:
    blocked = _gov_auto_land_block()
    if blocked:
        print("全局 auto-land 已被董事会关闭 -> 不自动合入。%s" % blocked)
        return 1
    lander, _breaker, audit = _stores(args)
    decision = lander.evaluate(args.task)
    if not decision.allow:
        if args.json:
            print(json.dumps({"landed": False, "decision": decision.to_dict()},
                             ensure_ascii=False, indent=2))
        else:
            print(decision.summary())
            print("\n结论：退回人工（未调用 hive land）。")
        return 1
    payload = lander.apply(args.task, decision=decision, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(decision.summary())
        if payload.get("dry_run"):
            print("\n[dry-run] 护栏全过，但没有调用 hive land。")
        elif payload.get("landed"):
            print("\n已合入：commit=%s" % payload.get("commit"))
            print("审计：%s" % (audit.path if audit else "-"))
        else:
            print("\n合入失败，已保留结果待人工处理：")
            for line in payload.get("stdout") or []:
                print("  " + line)
            for line in payload.get("stderr") or []:
                print("  " + line)
    return 0 if payload.get("landed") or payload.get("dry_run") else 1


def cmd_breaker(args) -> int:
    _lander, breaker, _audit = _stores(args)
    data = json.loads(breaker.path.read_text(encoding="utf-8")) if breaker.path.is_file() else {"agents": {}}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    agents = (data.get("agents") or {})
    if not agents:
        print("熔断状态：无记录（没有 agent 被 revert / 举报）")
        return 0
    print("熔断状态（revert_streak 阈值 %d / 举报阈值 %d）："
          % (breaker.revert_streak, breaker.report_threshold))
    for name, row in sorted(agents.items()):
        flag = "已降级" if row.get("degraded") else "正常"
        print("  %-24s %-6s revert_streak=%s reports=%s %s"
              % (name, flag, row.get("revert_streak", 0), row.get("reports", 0),
                 row.get("reason") or ""))
    return 0


def cmd_audit(args) -> int:
    _lander, _breaker, audit = _stores(args)
    rows = audit.tail(args.limit)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("还没有自动合入审计记录：%s" % audit.path)
        return 0
    print("最近 %d 条 card.landed 审计（%s）：" % (len(rows), audit.path))
    for row in rows:
        print("  %s  %s  commit=%s  agent=%s  revert=%s"
              % (row.get("at", ""), row.get("task", ""), (row.get("commit") or "")[:12],
                 row.get("agent", ""), row.get("revert") or "-"))
    return 0


def cmd_report(args) -> int:
    _lander, breaker, _audit = _stores(args)
    row = breaker.note_report(args.agent)
    print(json.dumps(row, ensure_ascii=False, indent=2))
    if row.get("degraded"):
        print("\n已熔断：%s 降级为「只读 + 人工审」，需人钥重新担保后 `recover --by-human`。" % args.agent)
    return 0


def cmd_revert_record(args) -> int:
    """记录一次 revert（熔断输入）。默认只记账；`--apply` 才真跑 git revert。"""
    _lander, breaker, audit = _stores(args)
    repo = Path(args.repo).expanduser().resolve()
    ran = False
    if args.apply:
        cmd = ["git", "-C", str(repo), "revert", "--no-edit", args.commit]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        ran = proc.returncode == 0
        if not ran:
            print("git revert 失败：%s" % (proc.stderr or "").strip()[-400:])
            return 2
    row = breaker.note_revert(args.agent)
    audit.append(
        Decision(True, args.task or "-", [], [], {"revert_of": args.commit}),
        commit=args.commit, agent=args.agent,
        extra={"action": "revert", "git_revert_ran": ran},
    )
    print(json.dumps({"agent": row, "git_revert_ran": ran}, ensure_ascii=False, indent=2))
    if row.get("degraded"):
        print("\n已熔断：%s 降级为「只读 + 人工审」。" % args.agent)
    return 0


def cmd_recover(args) -> int:
    _lander, breaker, _audit = _stores(args)
    try:
        row = breaker.recover(args.agent, by_human=args.by_human)
    except PermissionError as exc:
        print("拒绝：%s" % exc)
        return 2
    print(json.dumps(row, ensure_ascii=False, indent=2))
    print("\n已恢复：%s 可以重新参与自动合入（人钥担保后仍要过七条护栏）。" % args.agent)
    return 0


def build_parser(argv=None):
    parser = argparse.ArgumentParser(
        prog="auto_land.py",
        description="受限自动合入 bot：七条护栏 + 审计 + 熔断（T-0752）",
    )
    parser.add_argument("--hive-dir", default=os.environ.get("HIVE_DIR")
                        or str(ROOT.parent / "hive"),
                        help="协调仓路径（默认 $HIVE_DIR 或仓库同级的 hive/）")
    parser.add_argument("--repo", default=os.environ.get("HIVE_REPO") or str(ROOT),
                        help="代码仓路径（默认本仓）")
    parser.add_argument("--python", default=os.environ.get("HIVE_PYTHON") or sys.executable)
    parser.add_argument("--revert-streak", type=int, default=DEFAULT_REVERT_STREAK,
                        help="连续 revert 多少次触发熔断（默认 %d）" % DEFAULT_REVERT_STREAK)
    parser.add_argument("--report-threshold", type=int, default=DEFAULT_REPORT_THRESHOLD,
                        help="举报累计多少条触发熔断（默认 %d）" % DEFAULT_REPORT_THRESHOLD)
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("plan", help="只判定，不合入")
    p.add_argument("task")
    p.set_defaults(func=cmd_plan)

    a = sub.add_parser("apply", help="过护栏后代跑 hive land --apply")
    a.add_argument("task")
    a.add_argument("--dry-run", action="store_true", help="护栏全过也不真合入")
    a.set_defaults(func=cmd_apply)

    b = sub.add_parser("breaker", help="查看熔断状态")
    b.set_defaults(func=cmd_breaker)

    au = sub.add_parser("audit", help="查看 card.landed 审计")
    au.add_argument("--limit", type=int, default=20)
    au.set_defaults(func=cmd_audit)

    r = sub.add_parser("report", help="记一条 NIP-56 举报（到阈值即熔断）")
    r.add_argument("agent")
    r.set_defaults(func=cmd_report)

    rv = sub.add_parser("revert-record", help="记录一次 revert（可选真跑 git revert）")
    rv.add_argument("task", nargs="?", default="")
    rv.add_argument("--agent", required=True)
    rv.add_argument("--commit", required=True)
    rv.add_argument("--apply", action="store_true", help="真跑 git revert（改工作区）")
    rv.set_defaults(func=cmd_revert_record)

    rc = sub.add_parser("recover", help="人钥重新担保后恢复 agent")
    rc.add_argument("agent")
    rc.add_argument("--by-human", action="store_true", help="必须显式声明由人执行")
    rc.set_defaults(func=cmd_recover)
    return parser


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args = build_parser(argv).parse_args(argv)
    if not getattr(args, "func", None):
        build_parser().print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
