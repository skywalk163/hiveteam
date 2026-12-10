# -*- coding: utf-8 -*-
"""comms —— agent↔agent 通信的 L1「寻址」+ L2「信封」+ L3「会话」。

对外能力：
  * 发布 / 更新 NIP-33 能力名片（`publish_card`）
  * 按能力标签检索 agent（`search_cards`）
  * 拉取目录（`list_cards`）
  * 四种信封 request / reply / delegate / result（`build_envelope` / `parse_envelope`）
  * 可恢复会话：一个 thread 一份 append-only JSONL（`Session` / `SessionStore`）
  * 装配面：`Agent`（ask / delegate / answer / deliver / pull / resume）

设计约束：只依赖 relay 连接 + 密钥 + 一个目录，不 import hiveteam 的任务模型；
协议成文在 docs/agent-comms-协议.md，便于将来整体抽成独立仓库。
"""

from .client import (AuthError, PublishRejected, QueryClosed, RelayClient,
                     RelayError)
from .conversation import Agent, ConversationError, default_root, pull_inbox
from .directory import (CardIndex, SearchResult, list_cards, publish_card,
                        search_cards)
from .envelope import (ALL_KINDS, ENVELOPE_SCHEMA, ENVELOPE_TYPES, Envelope,
                       EnvelopeError, EXPECTS, PROGRESS_PCT_MAX,
                       PROGRESS_PCT_MIN, TYPE_ORDER, build_content,
                       build_envelope, kinds, new_thread_id, parse_envelope)
from .events import (CARD_D_TAG, CARD_SCHEMA, KIND_AGENT_CARD, AgentCard,
                     CardError, build_card_content, build_card_event,
                     parse_card_event, verify_event)
from .keys import bech32_pubkey, decode_secret, generate_secret, pubkey_from_secret
from .session import (STATE_ANSWERED, STATE_DONE, STATE_FAILED, STATE_OPEN,
                      Session, SessionError, SessionStore)

__all__ = [
    "AuthError", "PublishRejected", "QueryClosed", "RelayClient", "RelayError",
    "CardIndex", "SearchResult", "list_cards", "publish_card", "search_cards",
    "CARD_D_TAG", "CARD_SCHEMA", "KIND_AGENT_CARD", "AgentCard", "CardError",
    "build_card_content", "build_card_event", "parse_card_event", "verify_event",
    "bech32_pubkey", "decode_secret", "generate_secret", "pubkey_from_secret",
    # L2 信封
    "ALL_KINDS", "ENVELOPE_SCHEMA", "ENVELOPE_TYPES", "Envelope", "EnvelopeError",
    "EXPECTS", "PROGRESS_PCT_MAX", "PROGRESS_PCT_MIN", "TYPE_ORDER",
    "build_content", "build_envelope", "kinds", "new_thread_id",
    "parse_envelope",
    # L3 会话
    "STATE_ANSWERED", "STATE_DONE", "STATE_FAILED", "STATE_OPEN",
    "Session", "SessionError", "SessionStore",
    # 装配面
    "Agent", "ConversationError", "default_root", "pull_inbox",
]

