# -*- coding: utf-8 -*-
"""governance.frost —— T-of-N 门限签名（secp256k1，产出**标准 BIP340 单签**）。

为什么值得做：FROST 签名在密码学上就是普通 schnorr 签名，
所以 `comms.keys.bip340_verify(PK_board, msg, sig)` 原样能验，
relay 侧也不需要认识任何新东西——治理凭证换成组公钥签，验签口一行不改。

实现取舍（如实说明，不吹）：
  * 这里实现的是**离线仪式/测试形态**：DKG 用 dealer 生成多项式份额，
    签名时所有份额在本进程里参与。生产形态应是「席位各持一份 share + 两轮交互」，
    本模块的 `FrostGroup` 只是把数学跑对，**不提供**网络分发与份额保管。
  * 已知难点是 nonce 的 y 奇偶：BIP340 要求 R 的 y 为偶。这里用
    「nonce 计数器重试」（同一 (席位, 消息) 换 counter 重新派生）来保证 R 偶，
    避开完整 FROST 的 binding factor 两轮绑定；代价是偶尔多算一两轮。
    **counter 绝不复用**，因此不引入 nonce 复用风险。

数学（t 个份额参与）：
    f(x) = a0 + a1·x + … + a_{t-1}·x^{t-1}      PK = a0·G（取偶 y）
    s_i  = f(i)                                  λ_i = Π_{j≠i} j/(j-i)
    z_i  = r_i + c·λ_i·s_i                       z = Σ z_i
    ⇒ z·G = R + c·PK                             （即一条合法 BIP340 签名）
"""

from __future__ import annotations

import os

from comms import keys

N = keys.N_ORDER
G = keys.G_POINT


def _h(tag: str, payload: bytes) -> int:
    return int.from_bytes(keys.tagged_hash(tag, payload), "big") % N


def _lagrange(indices: list[int], i: int) -> int:
    num, den = 1, 1
    for j in indices:
        if j == i:
            continue
        num = (num * j) % N
        den = (den * (j - i)) % N
    return (num * pow(den, N - 2, N)) % N


class FrostGroup:
    """一个 T-of-N 门限组（dealer 形态）。"""

    def __init__(self, n: int, t: int, coeffs: list[int]):
        if not (1 <= t <= n):
            raise ValueError("要求 1 <= t <= n")
        self.n, self.t = int(n), int(t)
        self._coeffs = [int(c) % N for c in coeffs]

    # -- 生成 -------------------------------------------------------------
    @classmethod
    def dealer(cls, n: int, t: int, *, seed: bytes | None = None) -> "FrostGroup":
        """dealer 生成多项式；`seed` 只给测试用，生产必须走 `os.urandom`。"""
        seed = seed if seed is not None else os.urandom(32)
        coeffs = []
        for i in range(t):
            coeffs.append(_h("hiveteam/frost/dkg/v1", seed + i.to_bytes(4, "big")))
        if coeffs[0] % N == 0:
            coeffs[0] = 1
        grp = cls(n, t, coeffs)
        # 组公钥必须是偶 y：否则 BIP340 验签会自行取 -PK，导致 z 的符号对不上。
        if keys.point_mul(grp._coeffs[0], G)[1] % 2:
            grp._coeffs = [(-c) % N for c in grp._coeffs]
        return grp

    # -- 公钥 / 份额 ------------------------------------------------------
    @property
    def pubkey(self) -> str:
        return "%064x" % keys.point_mul(self._coeffs[0], G)[0]

    def share(self, index: int) -> str:
        if not (1 <= index <= self.n):
            raise ValueError("席位下标必须在 1..n")
        acc = 0
        x = index % N
        power = 1
        for c in self._coeffs:
            acc = (acc + c * power) % N
            power = (power * x) % N
        return "%064x" % acc

    def shares(self) -> dict:
        return {i: self.share(i) for i in range(1, self.n + 1)}

    # -- 签名 -------------------------------------------------------------
    def sign(self, msg: bytes, indices, *, max_rounds: int = 16) -> str:
        """用给定席位子集签一条消息，返回 128 位 hex 的 BIP340 签名。"""
        idx = sorted({int(i) for i in indices})
        if len(idx) < self.t:
            raise ValueError("参与席位 %d 个，少于门限 %d" % (len(idx), self.t))
        if any(i < 1 or i > self.n for i in idx):
            raise ValueError("席位下标越界")
        lam = {i: _lagrange(idx, i) for i in idx}
        shares = {i: int(self.share(i), 16) for i in idx}
        px = bytes.fromhex(self.pubkey)

        for counter in range(max_rounds):
            rs, big_r = {}, None
            for i in idx:
                r = _h("hiveteam/frost/nonce/v1",
                       bytes([i]) + counter.to_bytes(4, "big") + msg)
                if r == 0:
                    big_r = None
                    break
                rs[i] = r
                big_r = keys.point_add(big_r, keys.point_mul(r, G))
            if big_r is None or big_r[1] % 2:
                continue                     # R 的 y 为奇 → 换 counter 重来（不复用）
            rx = big_r[0].to_bytes(32, "big")
            c = _h("BIP0340/challenge", rx + px + msg)
            z = 0
            for i in idx:
                z = (z + rs[i] + c * lam[i] % N * shares[i]) % N
            sig = (rx + z.to_bytes(32, "big")).hex()
            if self.verify(msg, sig):
                return sig
        raise RuntimeError("门限签名重试 %d 轮仍未得到偶 y 的 R" % max_rounds)

    def verify(self, msg: bytes, sig: str) -> bool:
        return keys.bip340_verify(self.pubkey, msg, sig)


def verify_group_sig(pubkey_hex: str, msg: bytes, sig: str) -> bool:
    """组公钥验签 —— 与普通 schnorr 验签完全同一个入口。"""
    return keys.bip340_verify(pubkey_hex, msg, sig)
