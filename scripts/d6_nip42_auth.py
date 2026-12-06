#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D6 NIP-42 认证验证器：用给定 nsec/hex 私钥对 relay 做 WS AUTH 握手。

零第三方依赖（websockets 库除外，fb98 已装 16.0）：
  - BIP340 schnorr 签名（与 validate_contract.py 同一套 secp256k1 点运算）
  - bech32 npub 派生
  - NIP-42：连 WS -> 收 AUTH challenge -> 签 kind:22242 -> 发 AUTH -> 收 OK

用法：
  D6_RELAY_WS=wss://quye.com python3 d6_nip42_auth.py <key-file> <role> <challenge-tag-json>
或由 d6-身份体系.sh 调用，challenge 从 relay 的 AUTH 消息动态取。

输出 JSON 到 stdout（不含任何私钥），失败退出非 0。
"""
import asyncio
import hashlib
import json
import os
import re
import sys

import websockets

P_CURVE = 2 ** 256 - 2 ** 32 - 977
N_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G_POINT = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


def point_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    x1, y1 = a
    x2, y2 = b
    if x1 == x2 and (y1 + y2) % P_CURVE == 0:
        return None
    if a == b:
        lam = (3 * x1 * x1) * pow(2 * y1, P_CURVE - 2, P_CURVE) % P_CURVE
    else:
        lam = (y2 - y1) * pow((x2 - x1) % P_CURVE, P_CURVE - 2, P_CURVE) % P_CURVE
    x3 = (lam * lam - x1 - x2) % P_CURVE
    y3 = (lam * (x1 - x3) - y1) % P_CURVE
    return (x3, y3)


def point_mul(k, pt):
    r = None
    while k:
        if k & 1:
            r = point_add(r, pt)
        pt = point_add(pt, pt)
        k >>= 1
    return r


def pubkey_hex(sk_hex):
    sk = int(sk_hex, 16) % N_ORDER
    pt = point_mul(sk, G_POINT)
    return "%064x" % pt[0]


def tagged_hash(tag, payload):
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def bip340_sign(sk_hex, msg_bytes):
    sk = int(sk_hex, 16) % N_ORDER
    # BIP340: x-only pubkey has even y. If sk*G has odd y, negate sk so
    # that (N-sk)*G = -P has even y; the x coordinate is unchanged.
    _pt = point_mul(sk, G_POINT)
    if _pt[1] % 2:
        sk = (N_ORDER - sk) % N_ORDER
    px = "%064x" % point_mul(sk, G_POINT)[0]
    P = (int(px, 16), 0)  # lift_x: even y (BIP340 pubkey has even y)
    # recover y from x
    x = P[0]
    y2 = (pow(x, 3, P_CURVE) + 7) % P_CURVE
    y = pow(y2, (P_CURVE + 1) // 4, P_CURVE)
    if (y * y) % P_CURVE != y2:
        raise ValueError("x not on curve")
    if y % 2:
        y = P_CURVE - y
    P = (x, y)
    px_bytes = bytes.fromhex(px)
    aux = b"\x00" * 32
    a = int.from_bytes(tagged_hash("BIP0340/aux", aux), "big") ^ sk
    a_bytes = a.to_bytes(32, "big")
    t = int.from_bytes(tagged_hash("BIP0340/nonce", a_bytes + px_bytes + msg_bytes), "big")
    if t == 0 or t >= N_ORDER:
        raise ValueError("nonce out of range")
    R = point_mul(t, G_POINT)
    rx = R[0]
    rx_bytes = rx.to_bytes(32, "big")
    # BIP340: if R.y odd, negate nonce t
    if R[1] % 2:
        t = (N_ORDER - t) % N_ORDER
    e = int.from_bytes(tagged_hash("BIP0340/challenge", rx_bytes + px_bytes + msg_bytes), "big") % N_ORDER
    sig = (t + e * sk) % N_ORDER
    return rx_bytes.hex() + ("%064x" % sig)


def bech32_pubkey(pubhex):
    data = bytes.fromhex(pubhex)
    charset = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    conv = [0, 1, 2, 3, 4, 5, 6, 7]
    vals = []
    acc = 0
    bits = 0
    for b in data:
        acc = (acc << 8) | b
        bits += 8
        while bits >= 5:
            vals.append((acc >> (bits - 5)) & 31)
            bits -= 5
    if bits:
        vals.append((acc << (5 - bits)) & 31)

    def polymod(values):
        chk = 1
        for v in values:
            top = chk >> 25
            chk = ((chk & 0x1FFFFFF) << 5) ^ v
            for i, g in enumerate([0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]):
                if (top >> i) & 1:
                    chk ^= g
        return chk

    hrp = "npub"
    hrp_expand = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    checksum = polymod(hrp_expand + vals + [0] * 6) ^ 1
    cvals = [(checksum >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(charset[v] for v in vals + cvals)


def canonical(event):
    return json.dumps([0, event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]],
                      separators=(",", ":"), ensure_ascii=False)


async def main_async():
    key_file = sys.argv[1]
    role = sys.argv[2]
    relay_ws = os.environ.get("D6_RELAY_WS", "wss://quye.com")
    raw = ""
    if os.path.exists(key_file):
        raw = open(key_file, encoding="utf-8").read().strip()
    if not raw and os.environ.get("D6_KEY_HEX"):
        raw = os.environ["D6_KEY_HEX"].strip()
    if raw.lower().startswith("nsec1"):
        # minimal nsec decode
        charset = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
        s = raw[5:]
        vals = [charset.index(c) for c in s if c in charset][:-6]
        acc = bits = 0
        out = bytearray()
        for v in vals:
            acc = (acc << 5) | v
            bits += 5
            if bits >= 8:
                out.append((acc >> (bits - 8)) & 255)
                bits -= 8
        raw = out.hex()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise ValueError("private key must be 64 hex or nsec1")
    sk = raw.lower()
    pk = pubkey_hex(sk)
    npub = bech32_pubkey(pk)

    challenge = ""
    async with websockets.connect(relay_ws, open_timeout=20, close_timeout=5) as ws:
        # wait for AUTH challenge
        try:
            first = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        except Exception:
            first = None
        if isinstance(first, list) and first[0] == "AUTH" and len(first) >= 2:
            challenge = first[1]
        # send REQ to force auth challenge if not sent
        if not challenge:
            await ws.send(json.dumps(["REQ", "d6-auth", {"kinds": [1], "limit": 1}]))
            for _ in range(5):
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                except Exception:
                    break
                if isinstance(m, list) and m[0] == "AUTH" and len(m) >= 2:
                    challenge = m[1]
                    break
        if not challenge:
            raise RuntimeError("relay did not send AUTH challenge")
        # NIP-42 relay tag MUST equal the relay's own configured URL
        # (ws://<tenant.host()>), i.e. the Host the server sees — not the
        # local proxy address the client dials. Override with D6_RELAY_TAG.
        relay_tag = os.environ.get("D6_RELAY_TAG", "ws://192.168.0.88:8443")
        evt = {
            "kind": 22242,
            "created_at": int(__import__("time").time()),
            "tags": [["relay", relay_tag], ["challenge", challenge]],
            "content": "",
            "pubkey": pk,
        }
        evt["id"] = hashlib.sha256(canonical(evt).encode()).hexdigest()
        evt["sig"] = bip340_sign(sk, bytes.fromhex(evt["id"]))
        await ws.send(json.dumps(["AUTH", evt]))
        # read OK for auth
        ok = False
        detail = ""
        for _ in range(8):
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            except Exception:
                break
            if isinstance(m, list) and m[0] == "OK" and len(m) >= 4 and m[1] == evt["id"]:
                ok = bool(m[2])
                detail = m[3]
                break
    print(json.dumps({"role": role, "pubkey": pk, "npub": npub, "relay": relay_ws,
                      "nip42_ok": ok, "detail": detail}, ensure_ascii=False))
    return 0 if ok else 2


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main_async()))
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        sys.exit(1)
