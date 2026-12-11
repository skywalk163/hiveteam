#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""入场协议线上实测（T-0784）：把 request / endorse 真发到 relay，再查回来。

为什么要真发：本地单测只能证明「自己写的对」。真正要确认的是 relay 的立场：
  Q1  `kind:78` 事件能不能写？（relay 的写入白名单只测过 30078 / 9000）
  Q2  写完之后 `#t` 过滤能不能查回来？（NIP-50 只索引频道内容，不能靠 search）
  Q3  别人的申请/背书能不能被同一 `#t` 过滤读到（审批方视角）？

用法（令牌只从文件读，不上命令行）：

  python scripts/join_e2e.py --relay https://hiveteam.quye.com \\
      --member-key-file <在场成员的私钥文件>

  # 想连真实建频道也测一遍（会改 relay 状态：建 join-<agent> 私有频道 + 加人）
  python scripts/join_e2e.py ... --channel --buzz-bin buzz

默认：申请/背书真发、判定真跑、准入 dry-run、台账写临时目录（不脏仓）。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from comms import events, join, keys                      # noqa: E402
from comms.client import PublishRejected, QueryClosed, RelayClient, RelayError  # noqa: E402


def say(tag: str, text: str) -> None:
    print("[%s] %s" % (tag, text), flush=True)


def _ws_url(url: str) -> str:
    """https:// → wss://，http:// → ws://（RelayClient 只吃 websocket 协议）。"""
    u = str(url or "").strip().rstrip("/")
    if u.startswith("https://"):
        return "wss://" + u[len("https://"):]
    if u.startswith("http://"):
        return "ws://" + u[len("http://"):]
    return u


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="入场协议线上实测（不引链上资产）")
    ap.add_argument("--relay", default="https://hiveteam.quye.com")
    ap.add_argument("--member-key-file", default="",
                    help="已在场成员的私钥文件；不给则退化为「外部身份视角」的边界实测")
    ap.add_argument("--channel", action="store_true", help="真建频道并加人（改 relay 状态，需成员钥）")
    ap.add_argument("--buzz-bin", default="buzz")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（含申请/背书事件）")
    args = ap.parse_args(argv)
    args.relay = _ws_url(args.relay)

    member_secret = ""
    if args.member_key_file:
        member_secret = keys.load_secret_file(args.member_key_file)
    elif args.channel:
        raise SystemExit("--channel 需要 --member-key-file（建频道要人钥）")
    member_pk = keys.pubkey_from_secret(member_secret) if member_secret else ""
    reader_secret = member_secret or keys.generate_secret()      # 无成员钥时用外来钥读
    say("role", "读回身份：%s" % ("在场成员" if member_secret else "外部一次性钥（边界实测）"))

    workdir = Path(tempfile.mkdtemp(prefix="join-e2e-"))
    ledger_path = workdir / "join-ledger.jsonl"
    guarantees_path = workdir / "guarantees.jsonl"
    say("run", "临时目录 %s" % workdir)

    applicant = keys.generate_secret()
    guarantor = keys.generate_secret()
    say("key", "applicant=%s…" % keys.pubkey_from_secret(applicant)[:12])

    request = join.parse_request(join.build_request(
        applicant, agent_id="e2e-probe-%d" % int(time.time()),
        capabilities=["code"], note="T-0784 入场实测（一次性探针，可 revoke）"))
    endorse = join.build_endorse(guarantor, request, note="e2e probe")
    say("req", "申请 id=%s 背书 id=%s" % (request.id[:16], endorse["id"][:16]))

    # ---- Q1：两个 kind:78 能不能写 -------------------------------------
    published = {}
    for name, evt, secret in (("request", request.event, applicant),
                              ("endorse", endorse, guarantor)):
        try:
            with RelayClient(args.relay, secret=secret) as cli:
                cli.connect()
                cli.publish(evt)
            published[name] = "accepted"
            say("Q1", "%s kind:%d -> relay accepted" % (name, join.KIND_JOIN))
        except PublishRejected as exc:
            published[name] = "rejected: %s" % exc
            say("Q1", "%s kind:%d -> REJECTED: %s" % (name, join.KIND_JOIN, exc))
        except (RelayError, Exception) as exc:      # noqa: BLE001 - 实测要把原因如实带出
            published[name] = "error: %s" % exc
            say("Q1", "%s kind:%d -> ERROR: %s" % (name, join.KIND_JOIN, exc))

    # ---- Q2/Q3：用读回身份 + #t/#d 过滤查回来 ----------------------------
    found = {"request": 0, "endorse": 0}
    try:
        with RelayClient(args.relay, secret=reader_secret) as cli:
            cli.connect()
            for name, tag, dtag, author, want in (
                    ("request", join.TAG_REQUEST, join.D_TAG_REQUEST, request.pubkey, request.id),
                    ("endorse", join.TAG_ENDORSE, join.D_TAG_ENDORSE, endorse["pubkey"],
                     endorse["id"])):
                for label, flt in (("#t", {"kinds": [join.KIND_JOIN], "#t": [tag]}),
                                   ("#d", {"kinds": [join.KIND_JOIN], "#d": [dtag],
                                           "authors": [author]})):
                    try:
                        hits = cli.query([dict(flt, limit=20)])
                        ids = [h.get("id") for h in hits if isinstance(h, dict)]
                        hit = want in ids
                        found[name] = 1 if (found[name] or hit) else 0
                        say("Q2", "%s %s 过滤查到 %d 条；含本条=%s" % (name, label, len(ids), hit))
                    except QueryClosed as exc:
                        say("Q2", "%s %s 查询被拒：%s" % (name, label, exc))
    except Exception as exc:                        # noqa: BLE001
        say("Q2", "读回失败（不影响判定结论）：%s" % exc)

    # ---- 判定 + 准入 ----------------------------------------------------
    ledger = join.AdmissionLedger(ledger_path)
    admitter = None
    op_secret = ""
    if args.channel:
        admitter = join.BuzzCliAdmitter(buzz_bin=args.buzz_bin, relay_url=args.relay)
        op_secret = member_secret
    else:
        admitter = join.DryRunAdmitter()
    out = join.approve(request, [endorse], ledger=ledger, guarantees_path=guarantees_path,
                       admitter=admitter, policy=_policy(), operator="join-e2e",
                       operator_secret=op_secret)
    say("verdict", json.dumps(out["decision"], ensure_ascii=False))
    say("admit", json.dumps(out.get("admission") or {}, ensure_ascii=False))

    ok, problems = ledger.verify_chain()
    say("ledger", "链校验 %s%s" % ("OK" if ok else "FAILED",
                                   "；".join(problems) if problems else ""))

    report = {
        "relay": args.relay,
        "member_pubkey": keys.bech32_pubkey(member_pk) if member_pk else "",
        "request_id": request.id,
        "endorse_id": endorse["id"],
        "publish": published,
        "readback": found,
        "decision": out["decision"],
        "admission": out.get("admission"),
        "ledger_ok": ok,
        "temp_dir": str(workdir) if args.keep else "",
    }
    say("report", json.dumps(report, ensure_ascii=False, indent=2))

    if not args.keep:
        for p in (ledger_path, guarantees_path):
            try:
                p.unlink()
            except OSError:
                pass
        try:
            workdir.rmdir()
        except OSError:
            pass

    q1 = all(v == "accepted" for v in published.values())
    return 0 if (q1 and out["allowed"] and ok) else 1


def _policy():
    """实测用默认（未配置席位）策略：走 bootstrap 分支，不假装有董事会。"""
    from governance import policy as gov_policy
    return gov_policy.Policy(json.loads(json.dumps(gov_policy.DEFAULT_POLICY)))


if __name__ == "__main__":
    raise SystemExit(main())
