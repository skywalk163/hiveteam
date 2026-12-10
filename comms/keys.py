# -*- coding: utf-8 -*-
"""comms.keys —— secp256k1 / BIP340 / bech32，零第三方依赖。

只做 L1 寻址需要的最小集合：
  * 私钥（hex / nsec1）→ x-only 公钥（hex）→ npub1
  * 事件签名（BIP340 schnorr）与验签

实现口径与 scripts/d6_nip42_auth.py 一致（同一套点运算与 tagged hash），
但这里不 import scripts/，保证 comms/ 可整体搬走。
"""

from __future__ import annotations

import hashlib
import os
import re

P_CURVE = 2 ** 256 - 2 ** 32 - 977
N_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G_POINT = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)

BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")


class KeyError_(ValueError):
    """私钥/公钥格式问题。名字带下划线，避免遮蔽内建 KeyError。"""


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


def tagged_hash(tag: str, payload: bytes) -> bytes:
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def _lift_x(x: int):
    if x >= P_CURVE:
        return None
    y2 = (pow(x, 3, P_CURVE) + 7) % P_CURVE
    y = pow(y2, (P_CURVE + 1) // 4, P_CURVE)
    if (y * y) % P_CURVE != y2:
        return None
    if y % 2:
        y = P_CURVE - y
    return (x, y)


def pubkey_from_secret(sk_hex: str) -> str:
    """64 位 hex 私钥 → 64 位 hex x-only 公钥。"""
    if not _HEX64.match(sk_hex or ""):
        raise KeyError_("私钥必须是 64 位 hex")
    sk = int(sk_hex, 16) % N_ORDER
    if sk == 0:
        raise KeyError_("私钥不能为 0")
    pt = point_mul(sk, G_POINT)
    return "%064x" % pt[0]


def is_hex64(value: str) -> bool:
    """是不是 64 位 hex（公钥 / 事件 id / thread 的通用形状校验）。"""
    return bool(_HEX64.match(value or ""))


def generate_secret() -> str:
    """生成一把合法私钥（仅用于测试/一次性身份，不要当长期身份）。"""
    while True:
        sk = int.from_bytes(os.urandom(32), "big") % N_ORDER
        if sk:
            return "%064x" % sk


def bip340_sign(sk_hex: str, msg: bytes) -> str:
    """BIP340 schnorr 签名，返回 128 位 hex（r||s）。"""
    sk = int(sk_hex, 16) % N_ORDER
    if sk == 0:
        raise KeyError_("私钥不能为 0")
    pt = point_mul(sk, G_POINT)
    if pt[1] % 2:
        sk = (N_ORDER - sk) % N_ORDER
    px = "%064x" % point_mul(sk, G_POINT)[0]
    P = _lift_x(int(px, 16))
    if P is None:
        raise KeyError_("公钥不在曲线上")
    px_bytes = bytes.fromhex(px)
    aux = b"\x00" * 32
    a = int.from_bytes(tagged_hash("BIP0340/aux", aux), "big") ^ sk
    a_bytes = a.to_bytes(32, "big")
    t = int.from_bytes(
        tagged_hash("BIP0340/nonce", a_bytes + px_bytes + msg), "big")
    if t == 0 or t >= N_ORDER:
        raise KeyError_("nonce 越界")
    R = point_mul(t, G_POINT)
    rx_bytes = R[0].to_bytes(32, "big")
    if R[1] % 2:
        t = (N_ORDER - t) % N_ORDER
    e = int.from_bytes(
        tagged_hash("BIP0340/challenge", rx_bytes + px_bytes + msg), "big") % N_ORDER
    sig = (t + e * sk) % N_ORDER
    return rx_bytes.hex() + ("%064x" % sig)


def bip340_verify(pubkey_hex: str, msg: bytes, sig_hex: str) -> bool:
    """BIP340 验签。格式不合法一律 False，不抛异常。"""
    try:
        if not _HEX64.match(pubkey_hex or "") or not re.fullmatch(r"[0-9a-f]{128}", sig_hex or ""):
            return False
        P = _lift_x(int(pubkey_hex, 16))
        if P is None:
            return False
        r = int(sig_hex[:64], 16)
        s = int(sig_hex[64:], 16)
        if r >= P_CURVE or s >= N_ORDER:
            return False
        e = int.from_bytes(
            tagged_hash("BIP0340/challenge",
                        bytes.fromhex(sig_hex[:64]) + bytes.fromhex(pubkey_hex) + msg),
            "big") % N_ORDER
        R = point_add(point_mul(s, G_POINT), point_mul((N_ORDER - e) % N_ORDER, P))
        if R is None or R[1] % 2:
            return False
        return R[0] == r
    except Exception:
        return False


def bech32_pubkey(pubkey_hex: str) -> str:
    """hex 公钥 → npub1…（NIP-19 的 bech32 形式，只做 npub）。"""
    data = bytes.fromhex(pubkey_hex)

    def convertbits(raw):
        vals, acc, bits = [], 0, 0
        for b in raw:
            acc = (acc << 8) | b
            bits += 8
            while bits >= 5:
                vals.append((acc >> (bits - 5)) & 31)
                bits -= 5
        if bits:
            vals.append((acc << (5 - bits)) & 31)
        return vals

    def polymod(values):
        chk = 1
        for v in values:
            top = chk >> 25
            chk = ((chk & 0x1FFFFFF) << 5) ^ v
            for i, g in enumerate([0x3B6A57B2, 0x26508E6D, 0x1EA119FA,
                                   0x3D4233DD, 0x2A1462B3]):
                if (top >> i) & 1:
                    chk ^= g
        return chk

    vals = convertbits(data)
    hrp = "npub"
    hrp_expand = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    checksum = polymod(hrp_expand + vals + [0] * 6) ^ 1
    cvals = [(checksum >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(BECH32_CHARSET[v] for v in vals + cvals)


def decode_secret(raw: str) -> str:
    """接受 64 位 hex 或 nsec1…，统一返回小写 hex。空值报错。"""
    s = (raw or "").strip()
    if not s:
        raise KeyError_("私钥为空")
    if s.lower().startswith("nsec1"):
        body = s.lower()[5:]
        vals = []
        for ch in body:
            if ch not in BECH32_CHARSET:
                raise KeyError_("nsec 含非法 bech32 字符")
            vals.append(BECH32_CHARSET.index(ch))
        vals = vals[:-6]  # 去掉 checksum，私钥长度由下面的 hex 校验兜底
        acc = bits = 0
        out = bytearray()
        for v in vals:
            acc = (acc << 5) | v
            bits += 5
            if bits >= 8:
                out.append((acc >> (bits - 8)) & 255)
                bits -= 8
        s = out.hex()
    if not _HEX64.match(s):
        raise KeyError_("私钥必须是 64 位 hex 或 nsec1")
    return s.lower()


def load_secret_file(path: str) -> str:
    """从文件读私钥（hex / nsec），返回 hex。只读，不回显内容。"""
    with open(path, "r", encoding="utf-8") as fh:
        return decode_secret(fh.read())
