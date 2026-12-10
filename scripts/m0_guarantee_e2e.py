#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0750 端到端验证：本机 WS mock relay + 真签名事件（不连线上 relay）。

证明三件事：
  1) 人钥签的 kind:9000 能让外部钥从「读不到」变成「读得到 open 卡」；
  2) 人钥签的 kind:9001 能立刻把该钥踢回「读不到」；
  3) 外部钥自己签 9000 加人 → relay 以「非 owner」拒绝（担保不是自助注册）。

mock relay 只模拟两件事：NIP-42 挑战应答、频道成员表（9000/9001 由 owner 维护）。
它不是 relay 本体，不替代线上复验，只证明「我们的构造/签名/投递/撤销链路是对的」。

用法：python scripts/m0_guarantee_e2e.py [scripts 目录]
依赖：websockets（fb98 16.0 已验证；本机没有则跳过，见 scripts/m0_guarantee_check.sh）
"""
import asyncio
import json
import os
import secrets
import sys

sys.path.insert(0, sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__)))

import websockets  # noqa: E402

import m0_guarantee as g  # noqa: E402

PORT = int(os.environ.get("M0_E2E_PORT", "8799"))
RELAY = "ws://127.0.0.1:%d" % PORT
CHANNEL = "0b0b0b0b-1111-4222-8333-444455556666"
PASS = 0
FAIL = 0


def report(ok, label, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s%s" % (label, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (label, ("  " + detail) if detail else ""))


HUMAN_SK = "%064x" % (secrets.randbelow(g.N_ORDER - 1) + 1)
HUMAN_PK = g.pubkey_hex(HUMAN_SK)
OWNER = HUMAN_PK
MEMBERS = set()
EVENTS = [{"id": "seed-card", "kind": 1, "pubkey": HUMAN_PK, "content": "T-9001 open card", "tags": [], "created_at": 1, "sig": "00"}]


def valid(evt):
    try:
        return g.event_id(evt) == evt["id"] and g.bip340_verify(evt["pubkey"], bytes.fromhex(evt["id"]), evt["sig"])
    except Exception:  # noqa: BLE001
        return False


async def handler(ws):
    challenge = "c" + secrets.token_hex(8)
    await ws.send(json.dumps(["AUTH", challenge]))
    authed = None
    async for raw in ws:
        msg = json.loads(raw)
        if msg[0] == "AUTH":
            evt = msg[1]
            tags = {t[0]: t[1] for t in evt.get("tags", []) if len(t) > 1}
            ok = (
                evt.get("kind") == 22242
                and valid(evt)
                and tags.get("challenge") == challenge
                and tags.get("relay") == RELAY
            )
            if ok:
                authed = evt["pubkey"]
            await ws.send(json.dumps(["OK", evt["id"], ok, "" if ok else "auth-required: bad auth event"]))
        elif msg[0] == "EVENT":
            evt = msg[1]
            ok, reason = valid(evt), "invalid: bad id/sig"
            if ok and evt["kind"] in (9000, 9001):
                # 频道角色近似：只有 owner 能加人/踢人
                if authed != OWNER or evt["pubkey"] != OWNER:
                    ok, reason = False, "restricted: 只有 owner（人钥）能改频道成员"
                else:
                    tags = {t[0]: t for t in evt["tags"] if len(t) > 1}
                    h = tags.get("h")
                    if not h or h[1] != CHANNEL:
                        ok, reason = False, "invalid: h tag 缺失或频道不对"
                    else:
                        for t in [x for x in evt["tags"] if x[0] == "p" and len(x) > 1]:
                            if evt["kind"] == 9000:
                                MEMBERS.add(t[1])
                            else:
                                MEMBERS.discard(t[1])
            if ok:
                EVENTS.append(evt)
            await ws.send(json.dumps(["OK", evt["id"], ok, reason if not ok else ""]))
        elif msg[0] == "REQ":
            sub = msg[1]
            if authed is None:
                await ws.send(json.dumps(["CLOSED", sub, "auth-required: 先做 NIP-42"]))
                continue
            if authed not in MEMBERS:
                await ws.send(json.dumps(["CLOSED", sub, "restricted: 不在频道成员表"]))
                continue
            kinds = (msg[2] or {}).get("kinds") if len(msg) > 2 else None
            for evt in EVENTS:
                if kinds and evt.get("kind") not in kinds:
                    continue
                await ws.send(json.dumps(["EVENT", sub, evt], ensure_ascii=False))
            await ws.send(json.dumps(["EOSE", sub]))
        elif msg[0] == "CLOSE":
            pass


async def req_read(sk):
    """NIP-42 认证后 REQ，收集事件直到 EOSE / CLOSED。返回 (事件列表, 结束原因)。"""
    got = []
    async with websockets.connect(RELAY) as ws:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
        assert msg[0] == "AUTH"
        auth = g.sign_event(
            {"kind": 22242, "created_at": 1, "tags": [["relay", RELAY], ["challenge", msg[1]]], "content": "", "pubkey": "", "id": "", "sig": ""},
            sk,
        )
        await ws.send(json.dumps(["AUTH", auth]))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if m[0] == "OK":
                break
        await ws.send(json.dumps(["REQ", "r1", {"kinds": [1]}]))
        async with asyncio.timeout(10):
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                if m[0] == "EVENT":
                    got.append(m[2])
                elif m[0] == "EOSE":
                    return got, "EOSE"
                elif m[0] == "CLOSED":
                    return got, m[2]
    return got, "closed"


async def publish(sk, pubkey, revoke=False):
    evt = g.sign_event(
        g.build_member_event(CHANNEL, pubkey, kind=g.KIND_REMOVE_MEMBER if revoke else g.KIND_ADD_MEMBER),
        sk,
    )
    return await g._publish_with_auth(RELAY, evt, sk)


async def main():
    async with websockets.serve(handler, "127.0.0.1", PORT):
        ext_sk = "%064x" % (secrets.randbelow(g.N_ORDER - 1) + 1)
        ext_pk = g.pubkey_hex(ext_sk)

        got, why = await req_read(ext_sk)
        report(got == [] and "restricted" in why, "担保前：外部全新钥 REQ 被拒（restricted）", "%d 条 · %s" % (len(got), why))

        ok, reason = await publish(HUMAN_SK, ext_pk)
        report(ok, "人钥签的 kind:9000 被 relay 接受", reason)

        got, why = await req_read(ext_sk)
        report(len(got) == 1 and why == "EOSE", "担保后：该钥读到 open 卡", "%d 条 · %s" % (len(got), why))

        # 自助注册尝试：外部钥给自己签 9000
        evil_sk = "%064x" % (secrets.randbelow(g.N_ORDER - 1) + 1)
        evil_pk = g.pubkey_hex(evil_sk)
        ok, reason = await publish(evil_sk, evil_pk)
        report(not ok and "restricted" in reason, "外部钥自签 kind:9000 加自己 → 被拒（非 owner）", reason)
        got, why = await req_read(evil_sk)
        report(got == [], "该未担保钥仍然读不到", "%d 条 · %s" % (len(got), why))

        ok, reason = await publish(HUMAN_SK, ext_pk, revoke=True)
        report(ok, "人钥签的 kind:9001 被 relay 接受", reason)

        got, why = await req_read(ext_sk)
        report(got == [] and "restricted" in why, "撤销后：该钥立刻读不到", "%d 条 · %s" % (len(got), why))

    print("\n== 端到端（本机 mock relay）: PASS=%d FAIL=%d ==" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
