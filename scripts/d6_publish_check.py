#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D6/D7 公开 relay 复验：三类身份完成 NIP-42 后各发一条 kind:1 签名事件。

为什么单独写这个：scripts/d6_nip42_auth.py 只做 AUTH、不发事件；
scripts/d6-identity.sh 的发布段硬编码了 fb98 的 buzz-cli 与本地代理，
在公开 relay 场景下不可用。本脚本复用 d6_nip42_auth.py 的 BIP340 实现，
只补「AUTH 后发事件」这一段。

用法：
  D6_RELAY_WS=wss://hiveteam.quye.com D6_RELAY_TAG=wss://hiveteam.quye.com \
    python3 scripts/d6_publish_check.py <keyfile> <role> [--tag hive.identity.<role>]

输出（JSON）：
  {role, pubkey, npub, relay, nip42_ok, event_id, accepted, detail}
不含任何私钥。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from d6_nip42_auth import (  # noqa: E402
    bech32_pubkey,
    bip340_sign,
    canonical,
    pubkey_hex,
)

import websockets  # noqa: E402


def build_auth_event(sk: str, pk: str, relay_tag: str, challenge: str) -> dict:
    evt = {
        "kind": 22242,
        "created_at": int(time.time()),
        "tags": [["relay", relay_tag], ["challenge", challenge]],
        "content": "",
        "pubkey": pk,
    }
    evt["id"] = hashlib.sha256(canonical(evt).encode()).hexdigest()
    evt["sig"] = bip340_sign(sk, bytes.fromhex(evt["id"]))
    return evt


def build_note(sk: str, pk: str, content: str, extra_tags: list) -> dict:
    """kind:1 普通文本事件（relay 白名单内，见契约 §1）。"""
    evt = {
        "kind": 1,
        "created_at": int(time.time()),
        "tags": extra_tags,
        "content": content,
        "pubkey": pk,
    }
    evt["id"] = hashlib.sha256(canonical(evt).encode()).hexdigest()
    evt["sig"] = bip340_sign(sk, bytes.fromhex(evt["id"]))
    return evt


async def recv_until(ws, pred, tries=10, timeout=10):
    for _ in range(tries):
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
        except Exception:
            return None
        if pred(m):
            return m
    return None


async def main_async() -> int:
    if len(sys.argv) < 3:
        print(json.dumps({"error": "usage: <keyfile> <role> [--tag T]"}))
        return 64
    key_file, role = sys.argv[1], sys.argv[2]
    tag = ""
    if "--tag" in sys.argv:
        tag = sys.argv[sys.argv.index("--tag") + 1]

    relay_ws = os.environ.get("D6_RELAY_WS", "wss://hiveteam.quye.com")
    relay_tag = os.environ.get("D6_RELAY_TAG", relay_ws)

    raw = ""
    if os.path.exists(key_file):
        raw = open(key_file, encoding="utf-8").read().strip()
    if not raw:
        print(json.dumps({"error": "key file empty or missing"}))
        return 66
    sk = raw.lower()
    pk = pubkey_hex(sk)
    npub = bech32_pubkey(pk)

    out = {
        "role": role,
        "pubkey": pk,
        "npub": npub,
        "relay": relay_ws,
        "nip42_ok": False,
        "event_id": "",
        "accepted": False,
        "detail": "",
    }

    async with websockets.connect(relay_ws, open_timeout=20, close_timeout=5) as ws:
        # 1) 等 AUTH challenge
        challenge = ""
        first = await recv_until(
            ws, lambda m: isinstance(m, list) and m[0] == "AUTH" and len(m) > 1)
        if first:
            challenge = first[1]
        if not challenge:
            out["detail"] = "no AUTH challenge from relay"
            print(json.dumps(out, ensure_ascii=False))
            return 2

        # 2) AUTH
        auth_evt = build_auth_event(sk, pk, relay_tag, challenge)
        await ws.send(json.dumps(["AUTH", auth_evt]))
        ok = await recv_until(
            ws,
            lambda m: isinstance(m, list) and m[0] == "OK" and m[1] == auth_evt["id"])
        if not ok or not ok[2]:
            out["detail"] = (ok[3] if ok and len(ok) > 3 else "auth rejected")
            print(json.dumps(out, ensure_ascii=False))
            return 2
        out["nip42_ok"] = True

        # 3) 发 kind:1 签名事件
        content = f"hiveteam D7 public relay proof: {role} @ {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}"
        tags = [["t", tag]] if tag else []
        note = build_note(sk, pk, content, tags)
        await ws.send(json.dumps(["EVENT", note]))
        res = await recv_until(
            ws,
            lambda m: isinstance(m, list) and m[0] == "OK" and m[1] == note["id"])
        out["event_id"] = note["id"]
        if res and res[2]:
            out["accepted"] = True
            out["detail"] = (res[3] if len(res) > 3 else "")
        else:
            out["detail"] = (res[3] if res and len(res) > 3 else "publish rejected")

    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["accepted"] else 3


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async()))