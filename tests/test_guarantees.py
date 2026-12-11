# -*- coding: utf-8 -*-
"""担保台账与担保链权重测试（T-0774）。

钉住三条纪律：
  1. 自保、重复担保、无凭证撤销一律不接受；
  2. 连坐按跳数衰减（0.5 / 0.25），二跳封顶；
  3. 连坐**只降不升**且不超过担保人硬分正值的 30%。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge.reputation import ReputationBook                   # noqa: E402
from governance.guarantees import (                            # noqa: E402
    GuaranteeLedger, append_row, apply_to_book, load_ledger, penalties, weight_for_hop,
)


def _row(agent, commit, action="auto-land", row_type="card.landed", task="T-1"):
    return {"type": row_type, "agent": agent, "commit": commit, "task": task,
            "action": action, "at": "2026-12-01T10:00:00+0800"}


def _book(rows):
    return ReputationBook().extend(rows)


# --------------------------------------------------------------------------- #
# 台账
# --------------------------------------------------------------------------- #
def test_self_guarantee_and_duplicate_are_rejected():
    led = GuaranteeLedger()
    with pytest.raises(ValueError):
        led.add("alice", "alice")
    led.add("alice", "bob")
    with pytest.raises(ValueError):
        led.add("alice", "bob")          # 幂等：重复不记
    assert len(led.edges()) == 1


def test_revoke_requires_receipt():
    led = GuaranteeLedger()
    led.add("alice", "bob")
    with pytest.raises(ValueError):
        led.revoke("alice", "bob", receipt_id="")     # 没凭证 = 不算撤销
    assert len(led.edges()) == 1
    led.revoke("alice", "bob", receipt_id="ab" * 32)
    assert led.edges() == []


def test_ledger_jsonl_roundtrip(tmp_path):
    path = tmp_path / "guarantees.jsonl"
    append_row(path, {"type": "guarantee.add", "guarantor": "alice", "guaranteed": "bob",
                      "at": 1, "note": "试用一周"})
    append_row(path, {"type": "guarantee.revoke", "guarantor": "alice", "guaranteed": "bob",
                      "at": 2, "receipt_id": "cd" * 32})
    led = load_ledger(path)
    assert led.rows[0]["note"] == "试用一周"
    assert led.edges() == []           # add + revoke 后不再生效


def test_hop_weights():
    assert weight_for_hop(1) == 0.5
    assert weight_for_hop(2) == 0.25
    assert weight_for_hop(3) == 0.0


def test_hops_stop_at_two():
    led = GuaranteeLedger()
    led.add("g", "a")
    led.add("a", "b")
    led.add("b", "c")
    hops = led.hops_from("g")
    assert hops == {"a": 1, "b": 2}    # c 在三跳，不连坐


# --------------------------------------------------------------------------- #
# 连坐
# --------------------------------------------------------------------------- #
def test_guarantor_penalised_for_downstream_reverts():
    book = _book([_row("g", "1" * 40)] + [_row("a", c * 40, "revert") for c in "23"])
    led = GuaranteeLedger()
    led.add("g", "a")
    got = apply_to_book(led, book)
    assert got == {"g": 15.0}                       # 2×15 的作恶量 × 0.5 权重
    assert book.get("g").guarantee_applied == 3.0   # 实扣封顶 0.3×10
    assert book.get("g").score == 7


def test_second_hop_halves_the_weight():
    book = _book([_row("g", "1" * 40)] + [_row("b", "3" * 40, "revert")])
    led = GuaranteeLedger()
    led.add("g", "a")
    led.add("a", "b")
    assert penalties(led, book) == {"g": 3.75}      # 15 × 0.25
    assert penalties(led, book) == {"g": 3.75}      # 纯函数，可重复算


def test_penalty_never_exceeds_thirty_percent_of_positive_base():
    book = _book([_row("g", "1" * 40)] + [_row("a", c * 40, "revert") for c in "234567"])
    led = GuaranteeLedger()
    led.add("g", "a")
    apply_to_book(led, book)
    rep = book.get("g")
    assert rep.base == 10
    assert rep.guarantee_penalty == 45.0            # 动量记满
    assert rep.guarantee_applied == 3.0             # 实扣封顶 30%
    assert rep.score == 7


def test_reject_also_counts_as_badness():
    book = _book([_row("g", "1" * 40)] + [_row("a", "3" * 40, "reject", "card.rejected")])
    led = GuaranteeLedger()
    led.add("g", "a")
    assert penalties(led, book) == {"g": 2.5}       # 5 × 0.5


def test_guarantee_never_raises_score():
    book = _book([_row("g", "1" * 40, "revert")])   # base = -15，正值为 0
    led = GuaranteeLedger()
    led.add("g", "a")
    book.add_row(_row("a", "9" * 40, "revert"))
    apply_to_book(led, book)
    rep = book.get("g")
    assert rep.guarantee_applied == 0.0
    assert rep.score == -15
