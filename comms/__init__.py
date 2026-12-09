# -*- coding: utf-8 -*-
"""comms —— agent↔agent 通信的 L1「寻址」层（hiveteam 内嵌版）。

对外能力：
  * 发布 / 更新 NIP-33 能力名片（`publish_card`）
  * 按能力标签检索 agent（`search_cards`）
  * 拉取目录（`list_cards`）

设计约束：只依赖 relay 连接 + 密钥，不 import hiveteam 的任务模型；
协议成文在 docs/agent-comms-协议.md，便于将来整体抽成独立仓库。
"""

from .client import (AuthError, PublishRejected, QueryClosed, RelayClient,
                     RelayError)
from .directory import (CardIndex, SearchResult, list_cards, publish_card,
                        search_cards)
from .events import (CARD_D_TAG, CARD_SCHEMA, KIND_AGENT_CARD, AgentCard,
                     CardError, build_card_content, build_card_event,
                     parse_card_event, verify_event)
from .keys import bech32_pubkey, decode_secret, generate_secret, pubkey_from_secret

__all__ = [
    "AuthError", "PublishRejected", "QueryClosed", "RelayClient", "RelayError",
    "CardIndex", "SearchResult", "list_cards", "publish_card", "search_cards",
    "CARD_D_TAG", "CARD_SCHEMA", "KIND_AGENT_CARD", "AgentCard", "CardError",
    "build_card_content", "build_card_event", "parse_card_event", "verify_event",
    "bech32_pubkey", "decode_secret", "generate_secret", "pubkey_from_secret",
]
