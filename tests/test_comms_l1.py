# -*- coding: utf-8 -*-
"""T-0744 L1 能力目录：名片构建 / 幂等发布 / 检索降级（全部离线）。

跑法：python -m pytest -q tests/test_comms_l1.py
"""

from __future__ import annotations

import json

import pytest

from comms import directory, events, keys
from comms.client import QueryClosed

SK = "11" * 32
PUB = "4f355bdcb7cc0af728ef3cceb9615d90684bb5b2ca5f859ab0f0b704075871aa"
NPUB = "npub1fu64hh9hes90w2808n8tjc2ajp5yhddjef0ctx4s7zmsgp6cwx4qgy4eg9"


class FakeRelay:
    """内存 relay：只实现本卡用到的 NIP-01/NIP-33 语义。

    - publish：验签后按 (kind, pubkey, d) 覆盖（NIP-33 参数化可替换）；
    - query：支持 kinds / limit / `#t` 标签过滤，`search` 用简单子串匹配模拟 NIP-50；
      构造时 supports_search=False 就抛 CLOSED；
      `honor_tags=False` 模拟「relay 不支持 #t 过滤（CLOSED）」，用来测降级。
    """

    def __init__(self, supports_search: bool = True, honor_tags: bool = True):
        self.store: dict[tuple[int, str, str], dict] = {}
        self.supports_search = supports_search
        self.honor_tags = honor_tags
        self.published: list[dict] = []

    def publish(self, event: dict) -> None:
        assert events.verify_event(event)
        key = (int(event["kind"]), event["pubkey"], events.card_d_tag(event))
        if key in self.store and self.store[key]["created_at"] > event["created_at"]:
            return
        self.store[key] = event
        self.published.append(event)

    def query(self, filters):
        out = []
        for flt in filters:
            if "search" in flt and not self.supports_search:
                raise QueryClosed("search is not supported by this relay")
            for evt in self.store.values():
                if "kinds" in flt and int(evt["kind"]) not in flt["kinds"]:
                    continue
                if "#t" in flt and not self.honor_tags:
                    raise QueryClosed("tag filter is not supported by this relay")
                if "#t" in flt and self.honor_tags:
                    want = {str(x).lower() for x in flt["#t"]}
                    have = {str(v).lower() for v in events.tag_values(evt, "t")}
                    if not (want & have):
                        continue
                if "search" in flt:
                    needle = str(flt["search"]).lower()
                    hay = (evt["content"] + " " + json.dumps(evt["tags"])).lower()
                    if needle not in hay:
                        continue
                out.append(evt)
        out.sort(key=lambda e: e["created_at"], reverse=True)
        return out[: int(filters[0].get("limit", len(out)) or len(out))]


def make_card(sk: str = SK, caps=("code", "pytest"), ts: int = 1_800_000_000,
              **kw) -> dict:
    return events.build_card_event(secret=sk, capabilities=list(caps),
                                   created_at=ts, **kw)


# --------------------------------------------------------------------------- #
# 密钥与事件
# --------------------------------------------------------------------------- #
def test_pubkey_npub_vectors():
    assert keys.pubkey_from_secret(SK) == PUB
    assert keys.bech32_pubkey(PUB) == NPUB
    assert keys.decode_secret("11" * 32) == SK


def test_sign_and_verify_event():
    evt = make_card()
    assert evt["pubkey"] == PUB
    assert events.verify_event(evt)
    tampered = dict(evt, content=evt["content"].replace("code", "evil"))
    assert not events.verify_event(tampered)


def test_card_shape_is_nip33_with_t_tags():
    evt = make_card(name="worker-a")
    assert evt["kind"] == events.KIND_AGENT_CARD == 30078
    assert 30000 <= evt["kind"] <= 39999  # NIP-33 参数化可替换区间
    assert events.card_d_tag(evt) == events.CARD_D_TAG
    assert events.tag_values(evt, "t") == ["code", "pytest"]
    content = json.loads(evt["content"])
    assert content["schema"] == events.CARD_SCHEMA
    assert content["version"] == events.CARD_VERSION
    assert content["capabilities"] == ["code", "pytest"]
    assert content["name"] == "worker-a"


def test_card_has_no_internal_identity_leaks():
    evt = make_card(name="worker-a", about="会写 Python 的蜂",
                    contact={"relay": "wss://hiveteam.quye.com"})
    blob = json.dumps(evt, ensure_ascii=False).lower()
    for needle in ("skywalk", "workbuddy", "g:\\\\", "c:\\\\", "192.168.",
                   "nsec1", "password", "token"):
        assert needle not in blob
    assert set(json.loads(evt["content"])) <= {
        "schema", "capabilities", "version", "name", "about", "contact"}
    assert set(json.loads(evt["content"])["contact"]) <= {"relay", "nostr", "url"}


@pytest.mark.parametrize("bad", [
    {"contact": {"url": "ssh://workbuddy@192.168.0.88"}},
    {"about": r"工作目录在 G:\dswork\duan-light-merge"},
    {"name": "x", "contact": {"password": "hunter2"}},
])
def test_card_rejects_private_or_internal_fields(bad):
    with pytest.raises(events.CardError):
        events.build_card_content(capabilities=["code"], **bad)


def test_capabilities_are_normalized_and_validated():
    content = events.build_card_content(capabilities=[" Code ", "PYTEST", "code"])
    assert content["capabilities"] == ["code", "pytest"]
    with pytest.raises(events.CardError):
        events.build_card_content(capabilities=["中文能力"])
    with pytest.raises(events.CardError):
        events.build_card_content(capabilities=[])


# --------------------------------------------------------------------------- #
# 发布幂等 + 目录检索
# --------------------------------------------------------------------------- #
def test_publish_is_idempotent_replace_not_append():
    relay = FakeRelay()
    evt1 = directory.publish_card(relay, secret=SK, capabilities=["code"],
                                  created_at=100)
    assert events.verify_event(evt1)
    evt2 = directory.publish_card(relay, secret=SK, capabilities=["code", "pytest"],
                                  created_at=200)
    assert evt2["id"] != evt1["id"]
    assert len(relay.store) == 1  # 同一 (kind,pubkey,d) 原地更新
    card = directory.list_cards(relay)[0]
    assert card.capabilities == ["code", "pytest"]
    assert card.created_at == 200


def test_search_uses_tag_filter_first():
    """2026-12-11 实测：线上 relay 的 NIP-50 不覆盖 kind:30078，`#t` 才是可靠路径。"""
    relay = FakeRelay(supports_search=True)
    directory.publish_card(relay, secret=SK, capabilities=["pytest"], created_at=100)
    directory.publish_card(relay, secret="22" * 32, capabilities=["docs"],
                           created_at=110)
    res = directory.search_cards(relay, "pytest")
    assert res.mode == directory.MODE_TAG
    assert [c.pubkey for c in res.cards] == [PUB]
    assert res.to_public_dict()["count"] == 1


def test_search_falls_back_to_local_index_when_relay_ignores_tags():
    relay = FakeRelay(supports_search=False, honor_tags=False)
    directory.publish_card(relay, secret=SK, capabilities=["pytest"], created_at=100)
    directory.publish_card(relay, secret="22" * 32, capabilities=["pytest"],
                           created_at=120)
    res = directory.search_cards(relay, "pytest")
    assert res.mode == directory.MODE_LOCAL
    assert len(res.cards) == 2
    assert res.cards[0].created_at == 120  # 新的在前


def test_search_uses_nip50_only_when_explicitly_asked():
    relay = FakeRelay(supports_search=True, honor_tags=False)
    directory.publish_card(relay, secret=SK, capabilities=["pytest"], created_at=100)
    res = directory.search_cards(relay, "pytest", use_search=True)
    assert res.mode == directory.MODE_NIP50
    assert [c.pubkey for c in res.cards] == [PUB]


def test_index_ignores_tampered_and_foreign_events():
    relay = FakeRelay()
    good = make_card(caps=("code",))
    relay.publish(good)
    tampered = json.loads(json.dumps(good))
    tampered["content"] = tampered["content"].replace("code", "evil")
    relay.store[(30078, good["pubkey"], "agent-card")] = tampered
    cards = directory.list_cards(relay)
    assert cards == []  # 验签不过 → 不进索引

    relay.store[(30078, good["pubkey"], "agent-card")] = good
    foreign = dict(good, kind=1)
    relay.store[(1, good["pubkey"], "agent-card")] = foreign
    cards = directory.list_cards(relay)
    assert len(cards) == 1 and cards[0].capabilities == ["code"]


def test_parse_rejects_wrong_schema():
    evt = make_card()
    evt["content"] = json.dumps({"schema": "other/v1", "capabilities": ["code"],
                                 "version": "1"})
    with pytest.raises(events.CardError):
        events.parse_card_event(evt)
