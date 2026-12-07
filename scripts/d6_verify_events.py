#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立验证：从公开 relay 读回三条 D7 证明事件，核对 kind/pubkey/签名。

relay 开启了 auth_required，读事件也要先 NIP-42，故这里先认证再 REQ。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from d6_nip42_auth import bip340_sign, canonical, pubkey_hex  # noqa: E402

import websockets  # noqa: E402

RELAY = os.environ.get("D6_RELAY_WS", "wss://hiveteam.quye.com")
RELAY_TAG = os.environ.get("D6_RELAY_TAG", RELAY)
KEY = os.path.expanduser("~/.hiveteam/keys/d6-human.key")

IDS = {
    "human": "2858055fe41b194e64baeeb8e842e0546a7256a2ccd759a6020e721af50452ad",
    "agent": "93e5f2167495c8dce8dc765092c0ac92b7a06a69ff648c62712c96ddb69f7853",
    "bridge": "b9dbcc0e0be5aaa0d23edca7fa77bca6f29ae5c81f60516947c7ce3855c74a48",
}
EXPECT_PK = {
    "human": "462edea9a6770d0819e04543e9e9b6ba7549f7269ca0b57dc502102a5ffd669f",
    "agent": "7d6475e220b92681e887ca4ed8be71eb6445ead9e998028fad61f561fec016de",
    "bridge": "e0f7857d03dff9be9619c41508d0537d84a32fa823569e1716a3d5201e8ba000",
}


async def main() -> int:
    sk = open(KEY, encoding="utf-8").read().strip().lower()
    pk = pubkey_hex(sk)

    async with websockets.connect(RELAY, open_timeout=20, close_timeout=5) as ws:
        # 1) AUTH
        challenge = ""
        try:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if isinstance(m, list) and m[0] == "AUTH":
                challenge = m[1]
        except Exception:
            pass
        if challenge:
            evt = {
                "kind": 22242,
                "created_at": int(time.time()),
                "tags": [["relay", RELAY_TAG], ["challenge", challenge]],
                "content": "",
                "pubkey": pk,
            }
            evt["id"] = hashlib.sha256(canonical(evt).encode()).hexdigest()
            evt["sig"] = bip340_sign(sk, bytes.fromhex(evt["id"]))
            await ws.send(json.dumps(["AUTH", evt]))
            for _ in range(10):
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if isinstance(m, list) and m[0] == "OK" and m[1] == evt["id"]:
                    if not m[2]:
                        print("  AUTH 失败:", m[3] if len(m) > 3 else "")
                        return 2
                    break

        # 2) REQ 三条事件
        sub = "verify-" + os.urandom(4).hex()
        await ws.send(json.dumps(["REQ", sub, {"ids": list(IDS.values())}]))
        found = {}
        try:
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                if m[0] == "EVENT" and m[1] == sub:
                    found[m[2]["id"]] = m[2]
                elif m[0] == "EOSE" and m[1] == sub:
                    break
                elif m[0] == "CLOSED" and m[1] == sub:
                    print("  订阅被关闭:", m[2] if len(m) > 2 else "")
                    break
        except asyncio.TimeoutError:
            pass
        await ws.send(json.dumps(["CLOSE", sub]))

    ok = 0
    for role, eid in IDS.items():
        ev = found.get(eid)
        if not ev:
            print(f"  {role:7s} ✗ 未从 relay 读到")
            continue
        pk_ok = ev["pubkey"] == EXPECT_PK[role]
        has_sig = bool(ev.get("sig"))
        kind_ok = ev["kind"] == 1
        mark = "✓" if (pk_ok and has_sig and kind_ok) else "✗"
        print(f"  {role:7s} {mark} kind={ev['kind']}({kind_ok}) pubkey匹配={pk_ok} 有签名={has_sig}")
        if pk_ok and has_sig and kind_ok:
            ok += 1

    print(f"\n  三条事件全部可读且签名者正确: {ok == 3}")
    return 0 if ok == 3 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))