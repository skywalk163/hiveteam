# -*- coding: utf-8 -*-
"""软声誉信号测试（T-0775）：能签名、能发现、能聚合，**但永不进硬分**。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from comms import events as comms_events                       # noqa: E402
from comms import keys, rep_signals                            # noqa: E402
from comms.client import QueryClosed                           # noqa: E402

SK_A = "11" * 32
SK_B = "22" * 32
PK_A = keys.pubkey_from_secret(SK_A)
PK_B = keys.pubkey_from_secret(SK_B)
THREAD = "ab" * 32


class FakeRelay:
    def __init__(self, events=None):
        self.rows = list(events or [])
        self.filters = []

    def query(self, filters):
        self.filters.append(filters[0])
        flt = filters[0]
        out = []
        for evt in self.rows:
            if flt.get("kinds") and evt["kind"] not in flt["kinds"]:
                continue
            if "#t" in flt:
                want = set(flt["#t"])
                have = set(comms_events.tag_values(evt, "t"))
                if not (want & have):
                    continue
            if "#d" in flt and comms_events.card_d_tag(evt) not in flt["#d"]:
                continue
            out.append(evt)
        return out


def test_build_and_parse_roundtrip():
    evt = rep_signals.build_signal(SK_B, subject=PK_A, rating=4, thread=THREAD,
                                   note="交付准时", created_at=1_800_000_000)
    assert rep_signals.signal_d(PK_A).startswith("rep-")
    assert comms_events.card_d_tag(evt) == rep_signals.signal_d(PK_A)
    assert set(["reputation", "rep-soft"]) <= set(comms_events.tag_values(evt, "t"))
    parsed = rep_signals.parse_signal(evt)
    assert parsed["author"] == PK_B and parsed["subject"] == PK_A
    assert parsed["rating"] == 4 and parsed["thread"] == THREAD
    content = json.loads(evt["content"])
    assert content["hard_score_weight"] == 0


def test_self_rating_is_invalid():
    evt = rep_signals.build_signal(SK_A, subject=PK_A, rating=5, thread=THREAD)
    assert rep_signals.parse_signal(evt) is None
    assert rep_signals.aggregate([evt]) == {}


def test_thread_must_be_real_event_id():
    with pytest.raises(ValueError):
        rep_signals.build_signal(SK_B, subject=PK_A, rating=4, thread="conversation-1")
    with pytest.raises(ValueError):
        rep_signals.build_signal(SK_B, subject=PK_A, rating=9, thread=THREAD)


def test_aggregate_keeps_latest_per_author_and_never_feeds_hard_score():
    old = rep_signals.build_signal(SK_B, subject=PK_A, rating=2, thread=THREAD,
                                   created_at=100)
    new = rep_signals.build_signal(SK_B, subject=PK_A, rating=5, thread=THREAD,
                                   created_at=200)
    other = rep_signals.build_signal(SK_A, subject=PK_B, rating=3, thread=THREAD,
                                     created_at=150)
    agg = rep_signals.aggregate([old, new, other])
    assert agg[PK_A]["signals"] == 1 and agg[PK_A]["median"] == 5
    assert agg[PK_A]["hard_score_weight"] == 0
    assert agg[PK_B]["median"] == 3


def test_other_schemas_are_not_signals():
    card = comms_events.build_card_event(secret=SK_B, capabilities=["code"])
    assert rep_signals.parse_signal(card) is None


def test_discover_uses_tag_filter():
    evt = rep_signals.build_signal(SK_B, subject=PK_A, rating=4, thread=THREAD)
    relay = FakeRelay([evt])
    rows = rep_signals.discover(relay, PK_A)
    assert len(rows) == 1
    assert relay.filters[0]["#t"] == ["reputation", "rep-soft"]
    assert relay.filters[0]["#d"] == [rep_signals.signal_d(PK_A)]
