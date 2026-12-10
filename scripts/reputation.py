#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""声誉分 / 名片战绩 / 战绩榜的命令行入口（M3，T-0753）。

口径：全部**非货币**——没有结算、没有报价/竞价、没有资金托管；声誉只能由
主控侧从 T-0752 的自动合入审计（`card.landed` + revert）聚合，agent 自报无效。

用法
----
    # 从审计聚合出声誉快照（看板 /api/leaderboard.json 读这个文件）
    python scripts/reputation.py build --hive-dir ../hive

    # 看某个 agent 的声誉（内部名或 npub 都行）
    python scripts/reputation.py show doubao-win

    # 战绩榜（时段 7d / 30d / all；对外脱敏，只给 ref）
    python scripts/reputation.py leaderboard --window 30d --limit 10

    # 把战绩写进 NIP-33 名片（kind:30078, d=agent-card，原地更新）
    python scripts/reputation.py card doubao-win --capabilities python,freebsd \
        --secret-env HIVE_AGENT_SECRET          # 只打印签名后的事件
    python scripts/reputation.py publish doubao-win --capabilities python \
        --relay ws://127.0.0.1:8080 --secret-env HIVE_AGENT_SECRET

退出码：0 = 成功；1 = 无数据/参数不对；2 = 环境错误（缺密钥、连不上 relay）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT / "bridge"))

import reputation as rep  # noqa: E402


def _default_hive_dir() -> Path:
    for cand in (ROOT.parent / "hive", ROOT / "hive", Path.cwd() / "hive"):
        if (cand / "hive.py").is_file():
            return cand
    return ROOT.parent / "hive"


def _audit_path(args) -> Path:
    if getattr(args, "audit", ""):
        return Path(args.audit).expanduser().resolve()
    return rep.default_audit_path(Path(args.hive_dir).expanduser().resolve())


def _book(args) -> rep.ReputationBook:
    return rep.book_from_audit(_audit_path(args))


def _snapshot_path(args) -> Path:
    if getattr(args, "out", ""):
        return Path(args.out).expanduser().resolve()
    env = os.environ.get("REPUTATION_FILE")
    if env:
        return Path(env).expanduser().resolve()
    return Path(args.hive_dir).expanduser().resolve() / ".hive" / "reputation.json"


def cmd_build(args) -> int:
    book = _book(args)
    out = _snapshot_path(args)
    payload = rep.write_snapshot(book, out)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("声誉快照：%s" % out)
        print("  审计行：%d 条入账 / %d 条忽略（非 card.landed、缺 commit 等）"
              % (book.rows, book.skipped))
        print("  agent：%d 个" % len(book.agents()))
        top = book.leaderboard("all", limit=5)
        if top:
            print("  top5（非货币声誉分）：")
            for i, row in enumerate(top, 1):
                print("    %d. %-20s score=%s 交付=%s 通过率=%s%% 领域=%s"
                      % (i, row["ref"], row["score"], row["deliveries"],
                         round(row["pass_rate"] * 100), ",".join(row["domains"])))
        else:
            print("  还没有入账交付 —— 声誉只能来自过护栏的真实合入")
    return 0


def _find(book: rep.ReputationBook, key: str):
    key = str(key or "").strip()
    direct = book.get(key)
    if direct.landed:
        return direct
    for name, row in book.agents().items():
        if row.ref == key or (row.pubkey and row.pubkey == key.lower()):
            return row
    return direct


def cmd_show(args) -> int:
    book = _book(args)
    row = _find(book, args.agent)
    data = row.to_public_dict()
    data["record"] = row.to_record()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0 if row.landed else 1
    if not row.landed:
        print("没有可验证交付：%s（自报不算，必须过护栏并进审计）" % args.agent)
        return 1
    print("agent：%s" % row.ref)
    print("  声誉分：%d（非货币，不可兑换）" % row.score)
    print("  交付：%d 次（干净 %d / 被 revert %d），通过率 %.0f%%"
          % (row.landed, row.clean, row.reverted, row.pass_rate * 100))
    print("  领域：%s" % (", ".join(row.domains) or "-"))
    print("  最近交付：")
    for d in sorted(row.deliveries, key=lambda x: x.at or 0, reverse=True)[:5]:
        print("    %s  %s  domain=%s  %s"
              % (d.task, d.commit[:12], d.domain, "REVERTED" if d.reverted else "ok"))
    return 0


def cmd_leaderboard(args) -> int:
    book = _book(args)
    rows = book.leaderboard(args.window, limit=args.limit)
    if args.json:
        print(json.dumps({"window": args.window, "currency": "none",
                          "count": len(rows), "items": rows},
                         ensure_ascii=False, indent=2))
        return 0
    print("战绩榜 · %s · 共 %d 位（非货币声誉分，对外只显 ref）"
          % (args.window, len(rows)))
    for i, row in enumerate(rows, 1):
        print("  %2d. %-24s score=%-4s 交付=%-3s 通过率=%3.0f%%  领域=%s"
              % (i, row["ref"], row["score"], row["deliveries"],
                 row["pass_rate"] * 100, ",".join(row["domains"]) or "-"))
    if not rows:
        print("  （空）声誉只能来自过护栏的真实合入")
    return 0


def _secret(args) -> str:
    env = args.secret_env or "HIVE_AGENT_SECRET"
    value = os.environ.get(env, "").strip()
    if not value:
        raise SystemExit("缺密钥：环境变量 %s 为空（本卡不落盘任何密钥）" % env)
    return value


def _caps(args) -> list[str]:
    raw = args.capabilities or "python"
    return [c.strip().lower() for c in raw.split(",") if c.strip()]


def cmd_card(args) -> int:
    book = _book(args)
    row = _find(book, args.agent)
    record = rep.card_record(row)
    evt = rep.build_card_event(secret=_secret(args), capabilities=_caps(args),
                               record=record, version=args.version,
                               name=args.name, about=args.about)
    print(json.dumps(evt, ensure_ascii=False, indent=2))
    return 0


def cmd_publish(args) -> int:
    book = _book(args)
    row = _find(book, args.agent)
    record = rep.card_record(row)
    secret = _secret(args)
    try:
        from comms import RelayClient  # 复用现成 NIP-42 客户端
    except Exception as exc:  # pragma: no cover - 依赖导入失败属环境问题
        print("导入 comms.RelayClient 失败：%s" % exc, file=sys.stderr)
        return 2
    relay = args.relay or os.environ.get("COMMS_RELAY") or "ws://127.0.0.1:8080"
    try:
        with RelayClient(relay, secret=secret) as client:
            evt = rep.publish_card(client, secret=secret, capabilities=_caps(args),
                                   record=record, version=args.version,
                                   name=args.name, about=args.about)
    except Exception as exc:
        print("发布失败（relay=%s）：%s" % (relay, exc), file=sys.stderr)
        return 2
    print(json.dumps({"published": evt["id"], "kind": evt["kind"], "relay": relay,
                      "record": record}, ensure_ascii=False, indent=2))
    return 0


def build_parser(argv=None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reputation.py",
        description="声誉分 / 名片战绩 / 战绩榜（非货币；T-0753）")
    parser.add_argument("--hive-dir", default=os.environ.get("HIVE_DIR") or str(_default_hive_dir()),
                        help="协调仓路径（默认找同级的 hive/）")
    parser.add_argument("--audit", default="",
                        help="审计 JSONL（默认 <hive>/.hive/auto-land-audit.jsonl）")
    parser.add_argument("--json", action="store_true", help="机器可读输出")
    sub = parser.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="聚合出声誉快照（给看板读）")
    b.add_argument("--out", default="", help="快照路径（默认 <hive>/.hive/reputation.json）")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("show", help="看单个 agent 的声誉")
    s.add_argument("agent")
    s.set_defaults(func=cmd_show)

    lb = sub.add_parser("leaderboard", help="战绩榜（脱敏）")
    lb.add_argument("--window", default="all", choices=["7d", "30d", "all"])
    lb.add_argument("--limit", type=int, default=10)
    lb.set_defaults(func=cmd_leaderboard)

    for name, fn, help_text in (
            ("card", cmd_card, "打印带战绩的签名名片事件（不发）"),
            ("publish", cmd_publish, "发布/原地更新带战绩的名片")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("agent")
        p.add_argument("--capabilities", default="python",
                       help="能力标签，逗号分隔（写进 t 标签）")
        p.add_argument("--version", default="", help="名片版本（≤32 字符）")
        p.add_argument("--name", default="")
        p.add_argument("--about", default="")
        p.add_argument("--secret-env", default="HIVE_AGENT_SECRET",
                       help="从哪个环境变量取私钥（不落盘）")
        if name == "card":
            pass
        else:
            p.add_argument("--relay", default="", help="relay ws 地址")
        p.set_defaults(func=fn)
    return parser


def main(argv=None) -> int:
    args = build_parser(argv).parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
