# -*- coding: utf-8 -*-
"""双边盲承诺-揭示测试（T-0776）：防串谋的关键是「哈希对不上就不算」。

覆盖：正常揭示、改 rating 被拒、作者不符被拒、超时不揭示判 no-show、
自己在 TTL 内未揭示算 pending（不立刻判死）。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from comms import events as comms_events                       # noqa: E402
from comms import keys, rep_signals                            # noqa: E402

SK_A = "11" * 32
SK_B = "22" * 32
PK_A = keys.pubkey_from_secret(SK_A)
PK_B = keys.pubkey_from_secret(SK_B)
THREAD = "cd" * 32
NONCE, SALT = "nonce-1", "salt-1"


def _commit(created_at=1_000_000):
    return rep_signals.build_commit(SK_B, subject=PK_A, rating=4, nonce=NONCE,
                                    salt=SALT, thread=THREAD, created_at=created_at)


def _reveal(rating=4, secret=SK_B, created_at=1_000_100):
    return rep_signals.build_reveal(secret, subject=PK_A, rating=rating, nonce=NONCE,
                                    salt=SALT, thread=THREAD, created_at=created_at)


def test_commit_and_reveal_resolve():
    res = rep_signals.resolve([_commit()], [_reveal()])
    assert res["broken"] == [] and res["pending"] == []
    assert res["revealed"][0]["rating"] == 4
    assert res["revealed"][0]["state"] == "revealed"
    assert res["hard_score_weight"] == 0


def test_changed_rating_breaks_the_hash():
    """改分数后哈希变了 → d 对不上，承诺被判 no-show（一样不算数）。"""
    res = rep_signals.resolve([_commit()], [_reveal(rating=5)])
    assert res["revealed"] == []
    assert res["broken"][0]["state"] == "no-show"


def test_same_d_but_wrong_payload_is_hash_mismatch():
    """d 对得上但内容被改（同一作者伪造揭示）→ 明确判 hash-mismatch。"""
    commit = _commit()
    d = "repr-" + json.loads(commit["content"])["commit"][:16]
    content = {"schema": rep_signals.SIGNAL_SCHEMA + "#reveal", "subject": PK_A,
               "rating": 5, "nonce": NONCE, "salt": SALT, "thread": THREAD}
    evt = {"kind": comms_events.KIND_AGENT_CARD, "created_at": 1_000_100,
           "tags": [["d", d], ["t", "reputation"], ["t", "rep-reveal"],
                    ["e", THREAD, "", "root"]],
           "content": json.dumps(content), "pubkey": ""}
    evt = comms_events.sign_event(SK_B, evt)
    res = rep_signals.resolve([commit], [evt])
    assert res["revealed"] == []
    assert res["broken"][0]["state"] == "hash-mismatch"


def test_reveal_by_another_author_is_rejected():
    """伪装成别人的揭示：d 标签能对上，但 pubkey 不是承诺人。"""
    commit = _commit()
    commit_hash = json.loads(commit["content"])["commit"]
    d = "repr-" + commit_hash[:16]
    content = {"schema": rep_signals.SIGNAL_SCHEMA + "#reveal", "subject": PK_A,
               "rating": 4, "nonce": NONCE, "salt": SALT, "thread": THREAD}
    forged = {"kind": comms_events.KIND_AGENT_CARD, "created_at": 1_000_100,
              "tags": [["d", d], ["t", "reputation"], ["t", "rep-reveal"],
                       ["e", THREAD, "", "root"]],
              "content": json.dumps(content), "pubkey": ""}
    forged = comms_events.sign_event(SK_A, forged)   # 用另一个人的钥签名
    res = rep_signals.resolve([commit], [forged])
    assert res["revealed"] == []
    assert res["broken"][0]["state"] == "author-mismatch"


def test_unrevealed_inside_ttl_is_pending_then_no_show():
    commit = _commit(created_at=1_000_000)
    inside = rep_signals.resolve([commit], [], now=1_000_000 + rep_signals.REVEAL_TTL - 10)
    assert inside["pending"][0]["state"] == "pending"

    outside = rep_signals.resolve([commit], [], now=1_000_000 + rep_signals.REVEAL_TTL + 10)
    assert outside["broken"][0]["state"] == "no-show"
    assert outside["revealed"] == []


def test_commit_and_reveal_use_distinct_d_prefixes():
    c, r = _commit(), _reveal()
    assert comms_events.card_d_tag(c).startswith("repc-")
    assert comms_events.card_d_tag(r).startswith("repr-")
    assert comms_events.card_d_tag(c)[5:] == comms_events.card_d_tag(r)[5:]


def test_forged_commit_signature_is_ignored():
    c = json.loads(json.dumps(_commit()))
    c["content"] = c["content"].replace(PK_A, PK_B)   # 改被评者 → id 不符
    assert rep_signals.parse_commit(c) is None
