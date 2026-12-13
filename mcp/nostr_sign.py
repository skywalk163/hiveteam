#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BIP340 schnorr 签名（零第三方依赖），给 MCP 房间层的事件用。

只做两件事：
  sign_hex(sk_hex, msg)      -> 128 位 hex 签名（64 字节 rx||s），确定性（aux 全 0）
  verify_hex(pub_hex, msg, sig_hex) -> bool

算法与仓内 `scripts/d6_nip42_auth.py` 同源（点运算 + tagged hash 一致），
但不 import 它——那个文件顶部 `import websockets`，把它拖进 MCP 会多一条依赖。
两者的一致性由 `tests/test_mcp_server.py` 做交叉校验。
"""

from __future__ import annotations

import hashlib

P_CURVE = 2 ** 256 - 2 ** 32 - 977
N_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G_POINT = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


def _add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    x1, y1 = a
    x2, y2 = b
    if x1 == x2 and (y1 + y2) % P_CURVE == 0:
        return None
    if a == b:
        lam = 3 * x1 * x1 * pow(2 * y1, P_CURVE - 2, P_CURVE) % P_CURVE
    else:
        lam = (y2 - y1) * pow((x2 - x1) % P_CURVE, P_CURVE - 2, P_CURVE) % P_CURVE
    x3 = (lam * lam - x1 - x2) % P_CURVE
    return (x3, (lam * (x1 - x3) - y1) % P_CURVE)


def _mul(k, pt):
    r = None
    while k:
        if k & 1:
            r = _add(r, pt)
        pt = _add(pt, pt)
        k >>= 1
    return r


def _lift_x(x):
    y2 = (pow(x, 3, P_CURVE) + 7) % P_CURVE
    y = pow(y2, (P_CURVE + 1) // 4, P_CURVE)
    if y * y % P_CURVE != y2:
        raise ValueError("x 不在曲线上")
    return (x, y if y % 2 == 0 else P_CURVE - y)


def _tagged(tag: str, payload: bytes) -> bytes:
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def pubkey_hex(sk_hex: str) -> str:
    return "%064x" % _mul(int(sk_hex, 16) % N_ORDER, G_POINT)[0]


def sign_hex(sk_hex: str, msg: bytes, aux: bytes = b"\x00" * 32) -> str:
    if len(msg) != 32:
        raise ValueError("BIP340 只签 32 字节哈希；请先 sha256")
    d = int(sk_hex, 16) % N_ORDER
    if d == 0:
        raise ValueError("私钥为空")
    P = _mul(d, G_POINT)
    if P[1] % 2:
        d = N_ORDER - d
    px = bytes.fromhex("%064x" % _mul(d, G_POINT)[0])
    t = int.from_bytes(_tagged("BIP0340/nonce", bytes(a ^ b for a, b in zip(
        _tagged("BIP0340/aux", aux), d.to_bytes(32, "big"))) + px + msg), "big") % N_ORDER
    if t == 0:
        raise ValueError("nonce 为 0")
    R = _mul(t, G_POINT)
    rx = bytes.fromhex("%064x" % R[0])
    if R[1] % 2:
        t = N_ORDER - t
    e = int.from_bytes(_tagged("BIP0340/challenge", rx + px + msg), "big") % N_ORDER
    return rx.hex() + "%064x" % ((t + e * d) % N_ORDER)


def verify_hex(pub_hex: str, msg: bytes, sig_hex: str) -> bool:
    try:
        if len(sig_hex) != 128 or len(msg) != 32 or len(pub_hex) != 64:
            return False
        rx = int(sig_hex[:64], 16)
        s = int(sig_hex[64:], 16)
        P = _lift_x(int(pub_hex, 16))
        if s >= N_ORDER:
            return False
        e = int.from_bytes(_tagged("BIP0340/challenge",
                                   bytes.fromhex(sig_hex[:64]) + bytes.fromhex(pub_hex) + msg),
                           "big") % N_ORDER
        R = _add(_mul(s, G_POINT), _mul(N_ORDER - e, P))
        if R is None or R[1] % 2 or R[0] != rx:
            return False
        return True
    except (ValueError, TypeError):
        return False


def event_hash(event: dict) -> bytes:
    """Nostr 风格事件 id：sha256(json([0,pubkey,created_at,kind,tags,content]))。

    tags 与字段顺序固定，客户端可逐字节复算，所以签名可验、事件可改不出来。
    """
    import json
    body = [0, event["pubkey"], int(event["created_at"]), int(event["kind"]),
            event["tags"], event["content"]]
    return hashlib.sha256(json.dumps(body, ensure_ascii=False,
                                     separators=(",", ":")).encode()).digest()
