# -*- coding: utf-8 -*-
"""`python -m governance ...` —— 治理命令行（纯标准库，不联网）。

常用：
    python -m governance self-check
    python -m governance seat set --id seat-1 --pubkey <64hex> --commit <hash>
    python -m governance receipt new --op member.add --params-json '{"channel":"...","pubkey":"..."}'
    python -m governance receipt sign --file r.json --seat seat-1 --key-file ~/.hiveteam/keys/d6-human.key
    python -m governance receipt commit --file r.json
    python -m governance gate --op member.add --receipt governance/receipts/001-000001-member-add.json
    python -m governance freeze --key-file ~/.hiveteam/keys/d6-human.key --reason "账号疑似泄露"
    python -m governance freeze --lift
    python -m governance auto-land --off --receipt <r.json>
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .gate import Gate
from .policy import Policy, default_dir, load_policy, save_policy, validate
from .receipt import add_approval, build_receipt, receipt_filename
from comms import keys


def _gate(args) -> Gate:
    return Gate(directory=Path(args.dir).expanduser() if args.dir else None)


def _read_key(path: str) -> str:
    raw = Path(path).expanduser().read_text(encoding="utf-8").strip()
    return keys.decode_secret(raw)


def _print(obj, as_json: bool, human=None) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(human if human is not None else json.dumps(obj, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------- #
def cmd_self_check(args) -> int:
    report = _gate(args).self_check()
    _print(report, args.json, human=_human_self_check(report))
    return 0 if report["ok"] else 1


def _human_self_check(r: dict) -> str:
    lines = ["治理目录：%s" % r["dir"],
             "席位（已配置）：%s  门限 T=%s  epoch=%s" % (",".join(r["seats"]) or "-",
                                                       r["threshold"], r["epoch"]),
             "凭证：%d 条，链%s" % (r["receipts"], "完整" if r["chain_ok"] else "断裂")]
    if r["frozen"]:
        lines.append("冻结生效中：by=%s scope=%s" % (str(r["freeze"].get("by"))[:12],
                                                    r["freeze"].get("scope")))
    for p in r["policy_problems"]:
        lines.append("策略问题：" + p)
    for p in r["chain_problems"]:
        lines.append("链问题：" + p)
    lines.append("== %s ==" % ("PASS" if r["ok"] else "FAIL"))
    return "\n".join(lines)


def cmd_policy_init(args) -> int:
    g = _gate(args)
    if g.policy_path.exists() and not args.force:
        print("已存在 %s（--force 覆盖）" % g.policy_path)
        return 1
    data = {"schema": "hiveteam.governance-policy/v1", "epoch": 1,
            "threshold": args.threshold,
            "seats": [{"id": "seat-%d" % i, "label": "", "pubkey": "", "commit": ""}
                      for i in range(1, args.seats + 1)],
            "ops": {"member.add": {"threshold": max(2, args.threshold)},
                    "member.remove": {"threshold": max(2, args.threshold)},
                    "auto_land.global": {"threshold": max(2, args.threshold)},
                    "relay.config": {"threshold": min(args.seats, max(3, args.threshold))},
                    "policy.change": {"threshold": min(args.seats, max(3, args.threshold))},
                    "seat.recover": {"threshold": max(2, args.threshold)}},
            "freeze_ttl": 86400, "missing_ttl": 14 * 86400}
    path = save_policy(Policy(data), g.policy_path)
    print("已写入 %s（%d 席，T=%d）" % (path, args.seats, args.threshold))
    return 0


def cmd_seat_set(args) -> int:
    g = _gate(args)
    policy = load_policy(g.policy_path)
    data = json.loads(json.dumps(policy.data))
    seats = data.setdefault("seats", [])
    row = next((s for s in seats if str(s.get("id")) == args.id), None)
    if row is None:
        row = {"id": args.id, "label": "", "pubkey": "", "commit": ""}
        seats.append(row)
    if args.pubkey:
        pk = keys.decode_secret(args.pubkey) if args.pubkey.startswith("nsec") else args.pubkey
        row["pubkey"] = pk.strip().lower()
    if args.label is not None:
        row["label"] = args.label
    if args.commit:
        row["commit"] = args.commit.strip().lower()
    if args.threshold:
        data["threshold"] = int(args.threshold)
    if args.epoch:
        data["epoch"] = int(args.epoch)
    policy = Policy(data)
    problems = validate(policy)
    save_policy(policy, g.policy_path)
    print("已更新 %s" % g.policy_path)
    for p in problems:
        print("注意：" + p)
    return 0


def cmd_receipt_new(args) -> int:
    g = _gate(args)
    policy = load_policy(g.policy_path)
    _path, head = g.head()
    params = json.loads(args.params_json) if args.params_json else {}
    rec = build_receipt(op=args.op, params=params, prev=head,
                        epoch=policy.epoch, seq=g.next_seq())
    out = Path(args.out) if args.out else (g.dir / "drafts" / receipt_filename(rec))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print(rec, args.json, human="凭证草稿：%s\nid=%s\n需要 %d 签（当前 0）"
           % (out, rec["id"], policy.threshold_for(args.op)))
    return 0


def cmd_receipt_sign(args) -> int:
    path = Path(args.file).expanduser()
    rec = json.loads(path.read_text(encoding="utf-8"))
    secret = _read_key(args.key_file)
    rec = add_approval(rec, seat=args.seat, secret=secret)
    path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print(rec, args.json, human="已签名：席位 %s（共 %d 签）→ %s"
           % (args.seat, len(rec.get("approvals") or []), path))
    return 0


def cmd_receipt_commit(args) -> int:
    g = _gate(args)
    path = Path(args.file).expanduser()
    rec = json.loads(path.read_text(encoding="utf-8"))
    report = g.check(rec.get("op"), rec, record=False)
    if not report["ok"]:
        for p in report["problems"]:
            print("FAIL  " + p)
        return 1
    dest = g.append(rec)
    print("已入链：%s" % dest)
    return 0


def cmd_gate(args) -> int:
    g = _gate(args)
    rec = None
    if args.receipt:
        rec = json.loads(Path(args.receipt).expanduser().read_text(encoding="utf-8"))
    report = g.check(args.op, rec)
    _print(report, args.json, human=_human_gate(report))
    return 0 if report["ok"] else 1


def _human_gate(r: dict) -> str:
    head = "PASS" if r["ok"] else "FAIL"
    lines = ["%s  %s（门槛 %s 签，已签 %d：%s）"
             % (head, r.get("op"), r.get("threshold", "-"), len(r.get("signed") or []),
                ",".join(r.get("signed") or []) or "-")]
    for p in r.get("problems") or []:
        lines.append("  - " + p)
    return "\n".join(lines)


def cmd_freeze(args) -> int:
    g = _gate(args)
    if args.lift:
        ok = g.lift_freeze()
        print("已解除冻结" if ok else "当前没有冻结")
        return 0
    if not args.key_file:
        print("需要 --key-file（谁拉的闸要留名）")
        return 2
    pk = keys.pubkey_from_secret(_read_key(args.key_file))
    row = g.arm_freeze(by_pubkey=pk, ttl=args.ttl, reason=args.reason,
                       scope=args.scope.split(",") if args.scope else None)
    _print(row, args.json, human="已冻结：%s 起 %d 秒，范围 %s\n24h 内需 T 签追认，否则到期自动失效。"
           % (time.strftime("%H:%M:%S", time.localtime(row["at"])), row["ttl"],
              ",".join(row["scope"])))
    return 0


def cmd_auto_land(args) -> int:
    g = _gate(args)
    out = g.dir / "auto_land_state.json"
    if args.status:
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {"enabled": None, "note": "无治理状态，回落到 HIVE_AUTO_LAND 环境变量"}
        _print(data, args.json)
        return 0
    want = bool(args.on)
    rec = json.loads(Path(args.receipt).expanduser().read_text(encoding="utf-8")) if args.receipt else None
    report = g.check("auto_land.global", rec)
    if not report["ok"]:
        _print(report, args.json, human=_human_gate(report))
        return 1
    g.dir.mkdir(parents=True, exist_ok=True)
    data = {"enabled": want, "at": int(time.time()), "receipt": report.get("receipt_id") or "",
            "by": report.get("signed") or []}
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("全局 auto-land 已%s（凭证 %s）"
          % ("开启" if want else "关闭", (report.get("receipt_id") or "")[:12]))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="governance", description="链下治理：T-of-N 凭证与门禁")
    ap.add_argument("--dir", help="治理目录（默认 $HIVE_GOVERNANCE_DIR 或仓库 governance/）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    # 让 `--dir/--json` 放在子命令之后也认；SUPPRESS 避免覆盖前面已给的值。
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", default=argparse.SUPPRESS)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("self-check", parents=[common], help="策略 + 凭证链自检")
    s.set_defaults(func=cmd_self_check)

    p = sub.add_parser("policy", parents=[common], help="策略维护")
    psub = p.add_subparsers(dest="sub")
    pi = psub.add_parser("init", help="初始化默认策略")
    pi.add_argument("--seats", type=int, default=3)
    pi.add_argument("--threshold", type=int, default=2)
    pi.add_argument("--force", action="store_true")
    pi.set_defaults(func=cmd_policy_init)

    st = sub.add_parser("seat", parents=[common], help="席位维护")
    stsub = st.add_subparsers(dest="sub")
    ss = stsub.add_parser("set", help="设置席位公钥/标签/预轮换承诺")
    ss.add_argument("--id", required=True)
    ss.add_argument("--pubkey", help="64 位 hex 公钥")
    ss.add_argument("--label")
    ss.add_argument("--commit", help="预轮换承诺哈希")
    ss.add_argument("--threshold", type=int)
    ss.add_argument("--epoch", type=int)
    ss.set_defaults(func=cmd_seat_set)

    r = sub.add_parser("receipt", parents=[common], help="凭证：新建 / 签名 / 入链")
    rsub = r.add_subparsers(dest="sub")
    rn = rsub.add_parser("new")
    rn.add_argument("--op", required=True)
    rn.add_argument("--params-json", default="{}")
    rn.add_argument("--out")
    rn.set_defaults(func=cmd_receipt_new)
    rs = rsub.add_parser("sign")
    rs.add_argument("--file", required=True)
    rs.add_argument("--seat", required=True)
    rs.add_argument("--key-file", required=True)
    rs.set_defaults(func=cmd_receipt_sign)
    rc = rsub.add_parser("commit")
    rc.add_argument("--file", required=True)
    rc.set_defaults(func=cmd_receipt_commit)

    gt = sub.add_parser("gate", parents=[common], help="门禁校验（退出码 0 = 放行）")
    gt.add_argument("--op", required=True)
    gt.add_argument("--receipt")
    gt.set_defaults(func=cmd_gate)

    fz = sub.add_parser("freeze", parents=[common], help="紧急制动：拉闸 / 解除")
    fz.add_argument("--key-file")
    fz.add_argument("--ttl", type=int)
    fz.add_argument("--scope", help="逗号分隔的操作名")
    fz.add_argument("--reason", default="")
    fz.add_argument("--lift", action="store_true")
    fz.set_defaults(func=cmd_freeze)

    al = sub.add_parser("auto-land", parents=[common], help="全局 auto-land 开关（需凭证）")
    al.add_argument("--on", action="store_true")
    al.add_argument("--off", action="store_true")
    al.add_argument("--status", action="store_true")
    al.add_argument("--receipt")
    al.set_defaults(func=cmd_auto_land)
    return ap


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    args = build_parser().parse_args(argv)
    if not getattr(args, "func", None):
        build_parser().print_help()
        return 2
    if args.cmd == "auto-land" and not (args.on or args.off or args.status):
        print("需要 --on / --off / --status 之一")
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
