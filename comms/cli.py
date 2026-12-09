# -*- coding: utf-8 -*-
"""comms CLI —— 发布能力名片 / 检索 agent 目录。

用法：
  python -m comms selftest                      # 离线自检（不联网、不落盘）
  python -m comms publish --secret-file key.hex --capability code --capability python
  python -m comms find --capability python
  python -m comms list

环境变量：
  HIVE_RELAY_WS      relay 地址（默认 wss://hiveteam.quye.com）
  HIVE_RELAY_URL     NIP-42 relay 标签（默认等于连接地址）
  HIVE_AGENT_SECRET  私钥（hex 或 nsec1；--secret-file 优先）

输出一律 JSON（只含公钥/能力等公开字段，绝不回显私钥）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import directory, events, keys
from .client import RelayClient

DEFAULT_RELAY = os.environ.get("HIVE_RELAY_WS", "wss://hiveteam.quye.com")


def _secret(args) -> str:
    secret = _secret_optional(args)
    if not secret:
        raise SystemExit("缺少私钥：用 --secret-file 或环境变量 HIVE_AGENT_SECRET")
    return secret


def _secret_optional(args) -> str:
    if getattr(args, "secret_file", None):
        return keys.load_secret_file(args.secret_file)
    raw = os.environ.get("HIVE_AGENT_SECRET", "")
    return keys.decode_secret(raw) if raw else ""


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def cmd_selftest(_args) -> int:
    """离线自检：签名→验签→解析→索引，全程不联网。"""
    sk = keys.generate_secret()
    evt = events.build_card_event(secret=sk, capabilities=["code", "pytest"],
                                  version="0.1.0")
    ok_verify = events.verify_event(evt)
    card = events.parse_card_event(evt)
    index = directory.CardIndex([card])
    found = [c.npub for c in index.search("pytest")]
    ok = ok_verify and found == [card.npub] and card.capabilities == ["code", "pytest"]
    _print({"ok": ok, "pubkey": card.pubkey, "npub": card.npub,
            "capabilities": card.capabilities, "event_kind": evt["kind"]})
    return 0 if ok else 1


def cmd_publish(args) -> int:
    secret = _secret(args)
    contact = {}
    for item in args.contact or []:
        if "=" not in item:
            raise SystemExit("--contact 需要 key=value，例如 relay=wss://…")
        k, v = item.split("=", 1)
        contact[k.strip()] = v.strip()
    evt = events.build_card_event(
        secret=secret, capabilities=args.capability, version=args.version,
        name=args.name, about=args.about, contact=contact or None)
    with RelayClient(args.relay, secret=secret) as client:
        client.connect(auth=True)
        client.publish(evt)
    card = events.parse_card_event(evt)
    _print({"published": True, "relay": args.relay, "event_id": evt["id"],
            "kind": evt["kind"], "card": card.to_public_dict()})
    return 0


def cmd_find(args) -> int:
    secret = _secret_optional(args)
    with RelayClient(args.relay, secret=secret) as client:
        client.connect(auth=bool(secret))
        result = directory.search_cards(client, args.capability, limit=args.limit)
        if not result.cards and not secret:
            # 这台 relay 读也常要 NIP-42；没有私钥时只能给出空结果并说明。
            _print({"hint": "relay 可能需要 NIP-42 才能读，提供 --secret-file 或 HIVE_AGENT_SECRET"})
    _print(result.to_public_dict())
    return 0 if result.cards else 1


def cmd_list(args) -> int:
    secret = _secret_optional(args)
    with RelayClient(args.relay, secret=secret) as client:
        client.connect(auth=bool(secret))
        cards = directory.list_cards(client, limit=args.limit)
        if not cards and not secret:
            _print({"hint": "relay 可能需要 NIP-42 才能读，提供 --secret-file 或 HIVE_AGENT_SECRET"})
    _print({"count": len(cards), "agents": [c.to_public_dict() for c in cards]})
    return 0


def _add_relay(p: argparse.ArgumentParser) -> None:
    """子命令也认 --relay（argparse 的全局选项默认只能写在子命令前）。"""
    p.add_argument("--relay", default=argparse.SUPPRESS,
                   help="relay WS 地址（默认 $HIVE_RELAY_WS 或 " + DEFAULT_RELAY + "）")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m comms",
                                description="agent 能力目录（NIP-33 + NIP-50）")
    p.add_argument("--relay", default=DEFAULT_RELAY,
                   help="relay WS 地址（默认 $HIVE_RELAY_WS 或 " + DEFAULT_RELAY + "）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("selftest", help="离线自检")
    _add_relay(s)
    s.set_defaults(func=cmd_selftest)

    s = sub.add_parser("publish", help="发布/更新能力名片")
    _add_relay(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--capability", action="append", required=True,
                   help="能力标签，可重复，例如 --capability code")
    s.add_argument("--version", default=events.CARD_VERSION)
    s.add_argument("--name", default="", help="展示名（不要填内部机器账户名）")
    s.add_argument("--about", default="")
    s.add_argument("--contact", action="append",
                   help="可选联系标识 key=value（relay/nostr/url）")
    s.set_defaults(func=cmd_publish)

    s = sub.add_parser("find", help="按能力标签检索 agent")
    _add_relay(s)
    s.add_argument("--secret-file", help="可选：用私钥完成 NIP-42（部分 relay 读也要认证）")
    s.add_argument("--capability", required=True)
    s.add_argument("--limit", type=int, default=200)
    s.set_defaults(func=cmd_find)

    s = sub.add_parser("list", help="列出目录里所有名片")
    _add_relay(s)
    s.add_argument("--secret-file", help="可选：用私钥完成 NIP-42（部分 relay 读也要认证）")
    s.add_argument("--limit", type=int, default=500)
    s.set_defaults(func=cmd_list)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SystemExit:
        raise
    except Exception as exc:  # 统一把错误变成 JSON，不打印私钥/堆栈细节
        _print({"error": type(exc).__name__, "message": str(exc)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
