# -*- coding: utf-8 -*-
"""FROST 门限签名测试（T-0778）：产出必须是**标准 BIP340 单签**。

关键断言不是「自己验自己」，而是：
  1. 组公钥 = 各份额的拉格朗日插值（份额确实属于同一个多项式）；
  2. 签名能被 `comms.keys.bip340_verify` 原样验过（与普通 schnorr 同一入口）；
  3. 少于门限的份额**签不出**；
  4. 换子集签同一消息，验签都通过，但签名不同（nonce 不复用）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from comms import keys                                      # noqa: E402
from governance.frost import FrostGroup, verify_group_sig   # noqa: E402

N = keys.N_ORDER
G = keys.G_POINT


def _lagrange(indices, i):
    num, den = 1, 1
    for j in indices:
        if j == i:
            continue
        num = (num * j) % N
        den = (den * (j - i)) % N
    return (num * pow(den, N - 2, N)) % N


def test_group_pubkey_is_lagrange_combination_of_shares():
    grp = FrostGroup.dealer(3, 2, seed=b"share-check")
    idx = [1, 2, 3]
    point = None
    for i in idx:
        point = keys.point_add(point, keys.point_mul(
            _lagrange(idx, i) * int(grp.share(i), 16) % N, G))
    assert "%064x" % point[0] == grp.pubkey


def test_two_of_three_produces_standard_bip340_signature():
    grp = FrostGroup.dealer(3, 2, seed=b"t-2of3")
    msg = b"member.add:" + b"a" * 64
    sig = grp.sign(msg, [1, 2])
    assert len(sig) == 128 and all(c in "0123456789abcdef" for c in sig)
    # 与普通 schnorr 验签完全同一个入口
    assert keys.bip340_verify(grp.pubkey, msg, sig)
    assert verify_group_sig(grp.pubkey, msg, sig)


def test_all_two_subsets_verify_but_produce_distinct_signatures():
    grp = FrostGroup.dealer(3, 2, seed=b"subsets")
    msg = b"policy.change:epoch=2"
    sigs = [grp.sign(msg, subset) for subset in ([1, 2], [1, 3], [2, 3])]
    assert all(keys.bip340_verify(grp.pubkey, msg, s) for s in sigs)
    assert len(set(sigs)) == 3        # nonce 不复用：同一消息换子集签名不同


def test_below_threshold_cannot_sign():
    grp = FrostGroup.dealer(3, 2, seed=b"below")
    with pytest.raises(ValueError):
        grp.sign(b"x", [1])
    with pytest.raises(ValueError):
        grp.sign(b"x", [4])


def test_tampered_message_fails_verification():
    grp = FrostGroup.dealer(3, 2, seed=b"tamper")
    sig = grp.sign(b"original", [1, 2])
    assert not grp.verify(b"original!", sig)
    assert not keys.bip340_verify(grp.pubkey, b"original!", sig)


def test_three_of_five_and_partial_subsets():
    grp = FrostGroup.dealer(5, 3, seed=b"t-3of5")
    msg = b"relay.config"
    sig = grp.sign(msg, [1, 3, 5])
    assert keys.bip340_verify(grp.pubkey, msg, sig)
    sig2 = grp.sign(msg, [2, 4, 5])
    assert keys.bip340_verify(grp.pubkey, msg, sig2)
    assert sig != sig2


def test_single_seat_group_equals_plain_key():
    grp = FrostGroup.dealer(1, 1, seed=b"solo")
    msg = b"solo-msg"
    sig = grp.sign(msg, [1])
    assert keys.bip340_verify(grp.pubkey, msg, sig)


def test_dealer_rejects_impossible_threshold():
    with pytest.raises(ValueError):
        FrostGroup.dealer(2, 3)
