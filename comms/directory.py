# -*- coding: utf-8 -*-
"""comms.directory —— 能力目录：发布名片 + 按能力检索（L1 寻址）。

检索顺序（2026-12-11 对线上 relay 的实测结论，见 `docs/relay-能力实测-2026-12-11.md`）：
  1. **首选标签检索** `{"kinds":[30078], "#t":["<capability>"]}`；
  2. 可选 NIP-50（`search`）——实测**不覆盖 30078**（名片无 `h`、不在频道全文索引里），
     只有显式 `use_search=True` 才试，命中才采信；
  3. 兜底：拉全量 kind:30078，本地按 `t` 标签过滤。

降级不是兜底谎言：返回值里带 `mode`（"tag-index" / "nip50" / "local-index"），
调用方能看见这次走的是哪条路。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from . import events
from .client import QueryClosed, RelayError

MODE_NIP50 = "nip50"
MODE_LOCAL = "local-index"
MODE_TAG = "tag-index"


@dataclass
class SearchResult:
    capability: str
    mode: str
    cards: list[events.AgentCard] = field(default_factory=list)

    def to_public_dict(self) -> dict:
        return {
            "capability": self.capability,
            "mode": self.mode,
            "count": len(self.cards),
            "agents": [c.to_public_dict() for c in self.cards],
        }


class CardIndex:
    """本地名片索引：按 (pubkey, d) 去重，保留最新一张。"""

    def __init__(self, cards: Iterable[events.AgentCard] = ()):
        self._cards: dict[tuple[str, str], events.AgentCard] = {}
        for card in cards:
            self.add(card)

    def add(self, card: events.AgentCard) -> None:
        key = (card.pubkey, events.card_d_tag(card.raw))
        old = self._cards.get(key)
        if old is None or card.created_at >= old.created_at:
            self._cards[key] = card

    def extend(self, cards: Iterable[events.AgentCard]) -> None:
        for card in cards:
            self.add(card)

    def search(self, capability: str) -> list[events.AgentCard]:
        cap = capability.strip().lower()
        hits = [c for c in self._cards.values() if cap and cap in c.capabilities]
        return sorted(hits, key=lambda c: c.created_at, reverse=True)

    def all(self) -> list[events.AgentCard]:
        return sorted(self._cards.values(), key=lambda c: c.created_at, reverse=True)

    def by_pubkey(self, pubkey: str) -> list[events.AgentCard]:
        return [c for c in self._cards.values() if c.pubkey == pubkey]


def _parse_events(raw_events: Iterable[dict]) -> list[events.AgentCard]:
    out: list[events.AgentCard] = []
    for raw in raw_events:
        try:
            if not events.verify_event(raw):
                continue
            out.append(events.parse_card_event(raw))
        except (events.CardError, ValueError):
            continue
    return out


def publish_card(client, *, secret: str, capabilities: Iterable[str],
                 version: str = events.CARD_VERSION, name: str = "",
                 about: str = "", contact: dict | None = None,
                 created_at: int | None = None) -> dict:
    """发布（或原地更新）一张能力名片，返回签好的事件。

    幂等：d 标签固定为 `agent-card`，NIP-33 语义下同一 (kind,pubkey,d)
    只有最新一条，重复发布是覆盖而不是追加。
    """
    evt = events.build_card_event(
        secret=secret, capabilities=capabilities, version=version,
        name=name, about=about, contact=contact, created_at=created_at)
    client.publish(evt)
    return evt


def search_cards(client, capability: str, *, limit: int = 200,
                 allow_fallback: bool = True, use_search: bool = False) -> SearchResult:
    """按能力标签检索 agent 名片。

    顺序：`#t` 标签 → （可选）NIP-50 → 本地索引。理由见模块 docstring：
    线上 relay 的 `search` 对 30078 恒空，只有标签过滤是可靠的。
    """
    cap = capability.strip().lower()
    if not cap:
        raise ValueError("capability 不能为空")

    # 1) 标签检索：名片本身带 ["t", <capability>]，服务端按标签过滤最稳。
    try:
        raw = client.query([{"kinds": [events.KIND_AGENT_CARD],
                             "#t": [cap], "limit": limit}])
        cards = [c for c in _parse_events(raw) if cap in c.capabilities]
        if cards:
            cards.sort(key=lambda c: c.created_at, reverse=True)
            return SearchResult(capability=cap, mode=MODE_TAG, cards=cards)
    except QueryClosed:
        if not allow_fallback:
            raise

    # 2) 可选 NIP-50（默认关：实测对 30078 无效，开着只会多一次空查询）
    if use_search:
        try:
            raw = client.query([{"kinds": [events.KIND_AGENT_CARD],
                                 "search": cap, "limit": limit}])
            cards = [c for c in _parse_events(raw) if cap in c.capabilities]
            if cards:
                cards.sort(key=lambda c: c.created_at, reverse=True)
                return SearchResult(capability=cap, mode=MODE_NIP50, cards=cards)
        except QueryClosed:
            if not allow_fallback:
                raise

    if not allow_fallback:
        return SearchResult(capability=cap, mode=MODE_TAG, cards=[])
    return SearchResult(capability=cap, mode=MODE_LOCAL,
                        cards=_local_search(client, cap, limit=limit))


def list_cards(client, *, limit: int = 500) -> list[events.AgentCard]:
    """拉取当前 relay 上所有能力名片（去重后按时间倒序）。"""
    raw = client.query([{"kinds": [events.KIND_AGENT_CARD], "limit": limit}])
    index = CardIndex(_parse_events(raw))
    return index.all()


def _local_search(client, capability: str, *, limit: int = 500) -> list[events.AgentCard]:
    try:
        cards = list_cards(client, limit=limit)
    except RelayError:
        return []
    return [c for c in cards if capability in c.capabilities]
