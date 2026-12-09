# -*- coding: utf-8 -*-
"""comms.events —— Nostr 事件外壳 + NIP-33 能力名片（L1）。

协议见 docs/agent-comms-协议.md。要点：
  * kind = 30078（30000–39999 = NIP-33 参数化可替换事件）；
  * d 标签固定 `agent-card`：同一 agent 重复发布原地更新，不刷屏；
  * 能力标签同时写 `t` 标签，供 NIP-50 搜索与本地索引过滤；
  * content 只放公开名片字段，**不允许内部机器账户名 / 路径 / 凭据**。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import keys

# NIP-33 参数化可替换事件区间里选一个应用数据 kind（NIP-78 同号，语义为应用自定义）。
KIND_AGENT_CARD = 30078
CARD_D_TAG = "agent-card"
CARD_SCHEMA = "hiveteam.agent-card/v1"
CLIENT_TAG = "hiveteam-comms/0.1.0"
CARD_VERSION = "0.1.0"

_CAP_RE = re.compile(r"^[a-z0-9][a-z0-9+._-]{0,31}$")

# 名片里不允许出现的键：内部账户/机器/凭据相关。
FORBIDDEN_KEYS = {
    "host", "hostname", "machine", "user", "username", "account", "owner",
    "ssh", "ssh_user", "ssh_pass", "password", "passwd", "token", "secret",
    "private_key", "keyfile", "key_file", "worktree", "repo_path", "home",
}

# 值里不允许出现的形状：绝对路径、user@host、明文凭据、私钥。
_FORBIDDEN_VALUE_PATTERNS = [
    (re.compile(r"\b[A-Za-z]:\\"), "Windows 绝对路径"),
    (re.compile(r"(?<![\w.-])/(?:home|Users|root)/"), "用户主目录路径"),
    (re.compile(r"(?i)\bssh://"), "ssh 目标"),
    (re.compile(r"\b[\w.+-]+@[\w.-]+"), "邮箱/ssh 目标"),
    (re.compile(r"\bnsec1[0-9a-z]{20,}\b"), "Nostr 私钥"),
    (re.compile(r"(?i)\b(password|passwd|token|secret)\s*[=:]"), "明文凭据"),
]


class CardError(ValueError):
    """名片内容不合规。"""


def canonical(event: dict) -> str:
    """NIP-01 事件序列化：只含 6 个字段，紧凑 JSON。"""
    return json.dumps(
        [0, event["pubkey"], event["created_at"], event["kind"],
         event["tags"], event["content"]],
        separators=(",", ":"), ensure_ascii=False)


def compute_id(event: dict) -> str:
    return hashlib.sha256(canonical(event).encode("utf-8")).hexdigest()


def sign_event(sk_hex: str, event: dict) -> dict:
    """补 pubkey / id / sig，返回同一个 dict（就地更新）。"""
    evt = dict(event)
    evt["pubkey"] = keys.pubkey_from_secret(sk_hex)
    evt.setdefault("created_at", int(time.time()))
    evt.setdefault("tags", [])
    evt.setdefault("content", "")
    evt["id"] = compute_id(evt)
    evt["sig"] = keys.bip340_sign(sk_hex, bytes.fromhex(evt["id"]))
    event.clear()
    event.update(evt)
    return event


def verify_event(event: dict) -> bool:
    """校验事件 id 与 BIP340 签名。字段缺失/类型不对一律 False。"""
    try:
        if event.get("id") != compute_id(event):
            return False
        return keys.bip340_verify(event["pubkey"], bytes.fromhex(event["id"]),
                                  event["sig"])
    except Exception:
        return False


def normalize_capabilities(caps: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen = set()
    for raw in caps or []:
        if not isinstance(raw, str):
            raise CardError("能力标签必须是字符串")
        cap = raw.strip().lower()
        if not cap:
            continue
        if not _CAP_RE.match(cap):
            raise CardError(
                "能力标签只允许小写字母/数字与 + . _ -，长度 1–32：" + repr(raw))
        if cap not in seen:
            seen.add(cap)
            out.append(cap)
    if not out:
        raise CardError("能力标签不能为空（至少 1 个）")
    if len(out) > 32:
        raise CardError("能力标签最多 32 个")
    return out


def _scan_for_private(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            lk = str(k).strip().lower()
            if lk in FORBIDDEN_KEYS:
                raise CardError(f"名片不允许字段 {path}{k}（内部账户/凭据类）")
            _scan_for_private(v, f"{path}{k}.")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _scan_for_private(v, f"{path}{i}.")
    elif isinstance(value, str):
        for pat, why in _FORBIDDEN_VALUE_PATTERNS:
            if pat.search(value):
                raise CardError(f"名片字段 {path or '<root>'} 含{why}，已拒绝")


def build_card_content(*, capabilities: Iterable[str], version: str = CARD_VERSION,
                       name: str = "", about: str = "",
                       contact: dict | None = None) -> dict:
    """构造名片 content 并做公开性校验。"""
    caps = normalize_capabilities(capabilities)
    ver = (version or "").strip()
    if not ver or len(ver) > 32:
        raise CardError("version 必填且 ≤32 字符")
    content: dict[str, Any] = {
        "schema": CARD_SCHEMA,
        "capabilities": caps,
        "version": ver,
    }
    if name:
        nm = name.strip()
        if len(nm) > 40:
            raise CardError("name ≤40 字符")
        content["name"] = nm
    if about:
        ab = about.strip()
        if len(ab) > 280:
            raise CardError("about ≤280 字符")
        content["about"] = ab
    if contact:
        if not isinstance(contact, dict):
            raise CardError("contact 必须是对象")
        allowed = {"relay", "nostr", "url"}
        extra = set(contact) - allowed
        if extra:
            raise CardError("contact 只允许 relay / nostr / url：" + ",".join(sorted(extra)))
        cleaned = {k: str(v).strip() for k, v in contact.items() if str(v).strip()}
        if cleaned:
            content["contact"] = cleaned
    _scan_for_private(content)
    return content


def build_card_event(*, secret: str, capabilities: Iterable[str],
                     version: str = CARD_VERSION, name: str = "",
                     about: str = "", contact: dict | None = None,
                     created_at: int | None = None) -> dict:
    """构造并签名一张 NIP-33 能力名片事件。"""
    content = build_card_content(capabilities=capabilities, version=version,
                                 name=name, about=about, contact=contact)
    tags = [["d", CARD_D_TAG], ["client", CLIENT_TAG]]
    tags += [["t", cap] for cap in content["capabilities"]]
    evt = {
        "kind": KIND_AGENT_CARD,
        "created_at": int(created_at if created_at is not None else time.time()),
        "tags": tags,
        "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
        "pubkey": "",
    }
    return sign_event(secret, evt)


def card_d_tag(event: dict) -> str:
    for tag in event.get("tags") or []:
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "d":
            return str(tag[1])
    return ""


def tag_values(event: dict, key: str) -> list[str]:
    return [str(t[1]) for t in (event.get("tags") or [])
            if isinstance(t, list) and len(t) >= 2 and t[0] == key]


@dataclass
class AgentCard:
    """解析后的名片（只读视图，不含任何密钥）。"""
    pubkey: str
    event_id: str
    created_at: int
    capabilities: list[str] = field(default_factory=list)
    version: str = ""
    name: str = ""
    about: str = ""
    contact: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def npub(self) -> str:
        return keys.bech32_pubkey(self.pubkey)

    def to_public_dict(self) -> dict:
        d = {
            "pubkey": self.pubkey,
            "npub": self.npub,
            "event_id": self.event_id,
            "created_at": self.created_at,
            "capabilities": list(self.capabilities),
            "version": self.version,
        }
        if self.name:
            d["name"] = self.name
        if self.about:
            d["about"] = self.about
        if self.contact:
            d["contact"] = dict(self.contact)
        return d


def parse_card_event(event: dict) -> AgentCard:
    """把 kind:30078 事件解析成 AgentCard；不是名片则抛 CardError。"""
    if int(event.get("kind", -1)) != KIND_AGENT_CARD:
        raise CardError(f"不是能力名片事件（kind={event.get('kind')}）")
    if card_d_tag(event) != CARD_D_TAG:
        raise CardError("d 标签不是 " + CARD_D_TAG)
    try:
        content = json.loads(event.get("content") or "{}")
    except json.JSONDecodeError as exc:
        raise CardError("content 不是合法 JSON") from exc
    if not isinstance(content, dict):
        raise CardError("content 必须是 JSON 对象")
    if content.get("schema") != CARD_SCHEMA:
        raise CardError("schema 不是 " + CARD_SCHEMA)
    caps = content.get("capabilities")
    if not isinstance(caps, list):
        raise CardError("capabilities 必须是数组")
    return AgentCard(
        pubkey=str(event.get("pubkey", "")),
        event_id=str(event.get("id", "")),
        created_at=int(event.get("created_at", 0)),
        capabilities=normalize_capabilities([c for c in caps if isinstance(c, str)]),
        version=str(content.get("version", "")),
        name=str(content.get("name", "")),
        about=str(content.get("about", "")),
        contact=dict(content.get("contact") or {}),
        raw=event,
    )
