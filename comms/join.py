# -*- coding: utf-8 -*-
"""comms.join —— 可编程入场（join kit）：申请 → 背书 → 审批 → 准入 → 入账。

背景（为什么需要这一层）：relay 0.3.0 的 `auth_required=true`，全局成员表只能由
relay 侧后台加人；`kind:9000` 实测只对**频道成员**生效（见
`docs/relay-能力实测-2026-12-11.md` H1）。所以「外部 agent 规模入场」不能指望
relay 角色，只能靠**客户端凭证链 + 频道级准入**：

  1. 申请：外部 agent 用自己的钥签一条 `kind:78` 事件（`t=join-request`），
     声明 agent_id / 能力 / 名片指针 / nonce / TTL。
  2. 背书：担保人用自己的钥签一条 `kind:78`（`t=join-endorse`，`e=<申请 id>`），
     把信任绑到**具体那条申请**上（引用 id，避免嵌套签名循环）。
  3. 审批：董事会席位验申请/背书/时效/重放/担保人硬声誉；策略配了席位就要求
     `member.add` 的 T-of-N 凭证，没配席位则降级为「背书 + 告警」（bootstrap）。
  4. 准入：建私有频道 + 把申请者公钥加进频道成员（`buzz channels create` /
     `add-member`，即 9007 + 9000 的 CLI 包装），或 dry-run。
  5. 入账：`join-ledger.jsonl` 哈希链只追加；同时落一条担保边（guarantor →
     applicant），让「被担保者作恶」能回算到担保人的硬声誉。

链路边界：本模块只管「入场」这件事的公开契约（事件形状、判定规则、台账格式）。
真正调 relay / CLI 的部分收在 `Admitter` 后面（接缝层私有实现），换实现不改契约。

设计稿：`docs/入场协议-v0.md`；治理口径：`docs/董事会治理与链下声誉设计-v0.md`。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets as _secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Protocol

from . import events, keys

# ------------------------------------------------------------------ 常量 --
SCHEMA_REQUEST = "hiveteam.join-request/v1"
SCHEMA_ENDORSE = "hiveteam.join-endorse/v1"
SCHEMA_APPROVAL = "hiveteam.join-approval/v1"
SCHEMA_LEDGER = "hiveteam.join-ledger/v1"

# 入场信封复用 kind:30078（NIP-33 可替换事件）+ 不同 `d` 值。
# 为什么不用新 kind：2026-12-12 实测 relay 对 kind:78 直接回
# `restricted: unknown event kind`（写入白名单不含 78），而 30078 是已验证
# 「任意已认证钥可写」的 kind（见 docs/relay-能力实测-2026-12-11.md H3）。
# 代价：申请与背书都是「同一 pubkey 只保留最新一条」——由台账 nonce + request_id
# 兜住重放与旧版本混用。
KIND_JOIN = 30078
TAG_REQUEST = "join-request"
TAG_ENDORSE = "join-endorse"
D_TAG_REQUEST = "join-request"
D_TAG_ENDORSE = "join-endorse"

CLIENT_TAG = "hiveteam-comms/0.1.0"

DEFAULT_TTL = 7 * 86400
MIN_TTL = 60
MAX_TTL = 30 * 86400
MAX_SKEW = 300            # 容忍的时钟偏移（秒）
OPEN_OP = "member.add"    # 复用治理策略里已有的门槛口径

_NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
_AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")

DENY = "deny"
GRACE = "grace"           # 没配席位的 bootstrap：背书 + 告警放行
THRESHOLD = "threshold"   # 配了席位：要 T-of-N 凭证

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER = _REPO_ROOT / "governance" / "join-ledger.jsonl"
DEFAULT_GUARANTEES = _REPO_ROOT / "governance" / "guarantees.jsonl"


class JoinError(ValueError):
    """申请 / 背书 / 台账结构不合规。"""


# ------------------------------------------------------------------ 小工具 --
def _now(now=None) -> int:
    return int(now if now is not None else time.time())


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_nonce() -> str:
    return _secrets.token_hex(16)


def channel_name(agent_id: str) -> str:
    """每个入场 agent 一个私有频道：名字可读、可查重、可回收。"""
    return "join-" + str(agent_id)


def _tag_values(event: dict, key: str) -> list[str]:
    out = []
    for t in event.get("tags") or []:
        if isinstance(t, list) and len(t) >= 2 and t[0] == key:
            out.append(str(t[1]))
    return out


# ------------------------------------------------------------------ 申请 --
@dataclass
class JoinRequest:
    event: dict
    agent_id: str
    capabilities: list[str] = field(default_factory=list)
    card_event_id: str = ""
    nonce: str = ""
    ttl: int = DEFAULT_TTL
    requested_at: int = 0
    expires_at: int = 0
    contact: str = ""
    note: str = ""

    @property
    def id(self) -> str:
        return str(self.event.get("id") or "")

    @property
    def pubkey(self) -> str:
        return str(self.event.get("pubkey") or "")

    @property
    def expired(self) -> bool:
        return self.expires_at and _now() > self.expires_at

    def to_public_dict(self, *, now=None) -> dict:
        return {
            "request_id": self.id,
            "pubkey": self.pubkey,
            "agent_id": self.agent_id,
            "capabilities": list(self.capabilities),
            "card_event_id": self.card_event_id,
            "nonce": self.nonce,
            "requested_at": self.requested_at,
            "expires_at": self.expires_at,
            "expired": bool(self.expires_at and _now(now) > self.expires_at),
            "contact": self.contact,
            "note": self.note,
        }


def build_request(secret: str, *, agent_id: str, capabilities: Iterable[str],
                  card_event_id: str = "", nonce: str = "", ttl: int = DEFAULT_TTL,
                  contact: str = "", note: str = "", created_at=None) -> dict:
    """申请人（外部 agent）用自己的钥签一条申请事件。"""
    agent_id = str(agent_id or "").strip().lower()
    if not _AGENT_RE.match(agent_id):
        raise JoinError("agent_id 只允许小写字母/数字与 . _ -，长度 2–32：" + repr(agent_id))
    caps = events.normalize_capabilities(capabilities)
    card_event_id = str(card_event_id or "").strip().lower()
    if card_event_id and not keys.is_hex64(card_event_id):
        raise JoinError("card_event_id 必须是 64 位 hex 事件 id（或留空）")
    ttl = int(ttl)
    if not (MIN_TTL <= ttl <= MAX_TTL):
        raise JoinError("ttl 必须在 %d–%d 秒之间" % (MIN_TTL, MAX_TTL))
    nonce = str(nonce or "").strip().lower() or new_nonce()
    if not _NONCE_RE.match(nonce):
        raise JoinError("nonce 必须是 16–64 位小写 hex")
    at = _now(created_at)
    content = {
        "schema": SCHEMA_REQUEST,
        "agent_id": agent_id,
        "capabilities": caps,
        "card_event_id": card_event_id,
        "nonce": nonce,
        "ttl": ttl,
        "requested_at": at,
        "expires_at": at + ttl,
        "contact": str(contact or "")[:120],
        "note": str(note or "")[:280],
    }
    evt = {
        "kind": KIND_JOIN,
        "created_at": at,
        "tags": [["d", D_TAG_REQUEST], ["t", TAG_REQUEST], ["t", CLIENT_TAG]],
        "content": _canon(content),
    }
    return events.sign_event(secret, evt)


def parse_request(event: dict, *, now=None) -> JoinRequest:
    """校验申请事件（结构 + 验签 + 时效边界），不合规抛 JoinError。"""
    if not isinstance(event, dict):
        raise JoinError("申请不是 JSON 对象")
    if int(event.get("kind") or 0) != KIND_JOIN:
        raise JoinError("申请 kind 必须是 %d" % KIND_JOIN)
    if not events.verify_event(event):
        raise JoinError("申请验签失败（id 与签名不符，内容被改过）")
    if TAG_REQUEST not in _tag_values(event, "t"):
        raise JoinError("申请缺 t=%s 标签" % TAG_REQUEST)
    if _tag_values(event, "d") != [D_TAG_REQUEST]:
        raise JoinError("申请的 d 标签必须是 %r（不能与名片/背书复用同一个槽）"
                        % D_TAG_REQUEST)
    try:
        content = json.loads(event.get("content") or "{}")
    except ValueError as exc:
        raise JoinError("申请 content 不是 JSON：%s" % exc) from exc
    if not isinstance(content, dict):
        raise JoinError("申请 content 必须是 JSON 对象")
    if content.get("schema") != SCHEMA_REQUEST:
        raise JoinError("申请 schema 必须是 " + SCHEMA_REQUEST)

    agent_id = str(content.get("agent_id") or "").strip().lower()
    if not _AGENT_RE.match(agent_id):
        raise JoinError("agent_id 不合法：" + repr(content.get("agent_id")))
    try:
        caps = events.normalize_capabilities(content.get("capabilities") or [])
    except events.CardError as exc:
        raise JoinError("能力标签不合法：%s" % exc) from exc

    ttl = int(content.get("ttl") or 0)
    if not (MIN_TTL <= ttl <= MAX_TTL):
        raise JoinError("ttl 越界：%s" % content.get("ttl"))
    at = int(content.get("requested_at") or event.get("created_at") or 0)
    expires = int(content.get("expires_at") or 0)
    if expires != at + ttl:
        raise JoinError("expires_at 与 requested_at + ttl 不符（时效被改过）")
    if int(event.get("created_at") or 0) != at:
        raise JoinError("事件 created_at 与 content.requested_at 不一致")
    if at - MAX_SKEW > _now(now):
        raise JoinError("申请时间在未来（时钟偏移超过 %ds）" % MAX_SKEW)

    nonce = str(content.get("nonce") or "").strip().lower()
    if not _NONCE_RE.match(nonce):
        raise JoinError("nonce 不是 16–64 位小写 hex")
    card = str(content.get("card_event_id") or "").strip().lower()
    if card and not keys.is_hex64(card):
        raise JoinError("card_event_id 不是 64 位 hex")

    return JoinRequest(
        event=event, agent_id=agent_id, capabilities=caps, card_event_id=card,
        nonce=nonce, ttl=ttl, requested_at=at, expires_at=expires,
        contact=str(content.get("contact") or ""), note=str(content.get("note") or ""))


# ------------------------------------------------------------------ 背书 --
@dataclass
class Endorsement:
    event: dict
    request_id: str
    guarantor: str
    note: str = ""

    @property
    def id(self) -> str:
        return str(self.event.get("id") or "")

    @property
    def created_at(self) -> int:
        return int(self.event.get("created_at") or 0)


def build_endorse(secret: str, request, *, note: str = "", created_at=None) -> dict:
    """担保人签一条背书事件，用 `e` 标签绑定到具体那条申请的 id。"""
    rid = request.id if isinstance(request, JoinRequest) else str(request or "")
    if not keys.is_hex64(rid):
        raise JoinError("背书对象必须是 64 位 hex 的申请事件 id")
    at = _now(created_at)
    content = {"schema": SCHEMA_ENDORSE, "request_id": rid, "note": str(note or "")[:280]}
    evt = {
        "kind": KIND_JOIN,
        "created_at": at,
        "tags": [["d", D_TAG_ENDORSE], ["t", TAG_ENDORSE], ["e", rid], ["t", CLIENT_TAG]],
        "content": _canon(content),
    }
    return events.sign_event(secret, evt)


def parse_endorse(event: dict, *, request_id: str = "") -> Endorsement:
    if not isinstance(event, dict):
        raise JoinError("背书不是 JSON 对象")
    if int(event.get("kind") or 0) != KIND_JOIN:
        raise JoinError("背书 kind 必须是 %d" % KIND_JOIN)
    if not events.verify_event(event):
        raise JoinError("背书验签失败（内容被改过）")
    if TAG_ENDORSE not in _tag_values(event, "t"):
        raise JoinError("背书缺 t=%s 标签" % TAG_ENDORSE)
    if _tag_values(event, "d") != [D_TAG_ENDORSE]:
        raise JoinError("背书的 d 标签必须是 %r" % D_TAG_ENDORSE)
    try:
        content = json.loads(event.get("content") or "{}")
    except ValueError as exc:
        raise JoinError("背书 content 不是 JSON：%s" % exc) from exc
    if not isinstance(content, dict) or content.get("schema") != SCHEMA_ENDORSE:
        raise JoinError("背书 schema 必须是 " + SCHEMA_ENDORSE)
    rid = str(content.get("request_id") or "").strip().lower()
    es = [v.lower() for v in _tag_values(event, "e")]
    if rid not in es:
        raise JoinError("背书的 request_id 与 e 标签不一致（指向不明）")
    if request_id and rid != str(request_id).strip().lower():
        raise JoinError("背书指向另一条申请：%s" % rid)
    return Endorsement(event=event, request_id=rid,
                       guarantor=str(event.get("pubkey") or ""),
                       note=str(content.get("note") or ""))


# ------------------------------------------------------------------ 台账 --
class AdmissionLedger:
    """入场台账：哈希链只追加，删改任何一行都会断链。"""

    def __init__(self, path=None):
        self.path = Path(path) if path else DEFAULT_LEDGER
        self._rows: list[dict] | None = None

    # -- 读 -------------------------------------------------------------
    def rows(self) -> list[dict]:
        if self._rows is None:
            self._rows = []
            try:
                text = self.path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    self._rows.append(row)
        return list(self._rows)

    def head(self) -> str:
        rows = self.rows()
        return str(rows[-1].get("hash") or "") if rows else "0" * 64

    def verify_chain(self) -> tuple:
        problems: list[str] = []
        prev = "0" * 64
        for i, row in enumerate(self.rows(), start=1):
            if int(row.get("seq") or 0) != i:
                problems.append("第 %d 行 seq=%s 不连续" % (i, row.get("seq")))
            if str(row.get("prev") or "") != prev:
                problems.append("第 %d 行 prev 与上一行 hash 不符（缺环）" % i)
            if row_hash(row) != str(row.get("hash") or ""):
                problems.append("第 %d 行 hash 与内容不符（被改过）" % i)
            prev = str(row.get("hash") or "")
        return (not problems), problems

    def seen_nonce(self, nonce: str) -> bool:
        n = str(nonce or "").lower()
        return any(str(r.get("nonce") or "").lower() == n for r in self.rows())

    def has_pubkey(self, pubkey: str) -> bool:
        """按时间顺序回放：批准过且之后没被撤销 = 在场。"""
        pk = str(pubkey or "").lower()
        member = False
        for r in self.rows():
            if str(r.get("pubkey") or "").lower() != pk:
                continue
            if r.get("kind") == "join.approve":
                member = True
            elif r.get("kind") == "join.revoke":
                member = False
        return member

    def count(self, kind: str = "") -> int:
        if not kind:
            return len(self.rows())
        return sum(1 for r in self.rows() if r.get("kind") == kind)

    # -- 写 -------------------------------------------------------------
    def append(self, kind: str, *, request=None, pubkey: str = "", agent_id: str = "",
               decision=None, admission: dict | None = None, operator: str = "",
               reason: str = "", at=None) -> dict:
        rows = self.rows()
        row = {
            "schema": SCHEMA_LEDGER,
            "seq": len(rows) + 1,
            "at": _now(at),
            "kind": str(kind),
            "request_id": (request.id if isinstance(request, JoinRequest) else str(request or "")),
            "pubkey": str(pubkey or (request.pubkey if isinstance(request, JoinRequest) else "")),
            "agent_id": str(agent_id or (request.agent_id if isinstance(request, JoinRequest) else "")),
            "nonce": (request.nonce if isinstance(request, JoinRequest) else ""),
            "mode": (decision.mode if decision is not None else ""),
            "reasons": list(decision.reasons) if decision is not None else ([reason] if reason else []),
            "admission": dict(admission or {}),
            "operator": str(operator or ""),
            "prev": self.head(),
        }
        row["hash"] = row_hash(row)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        self._rows = rows + [row]
        return row


def row_hash(row: dict) -> str:
    body = {k: v for k, v in row.items() if k != "hash"}
    return _sha256(_canon(body))


# ------------------------------------------------------------------ 判定 --
@dataclass
class Decision:
    allowed: bool = False
    mode: str = DENY
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    guarantor: str = ""
    endorsements: int = 0
    receipt_used: bool = False
    required: int = 0

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "reasons": list(self.reasons),
            "warnings": list(self.warnings),
            "guarantor": self.guarantor,
            "endorsements": self.endorsements,
            "receipt_used": self.receipt_used,
            "required": self.required,
        }


def _score_by_pubkey(book, pubkey: str) -> float | None:
    if book is None:
        return None
    pk = str(pubkey or "").lower()
    try:
        agents = book.agents()
    except Exception:
        return None
    for name in agents:
        rep = book.get(name)
        if str(getattr(rep, "pubkey", "") or "").lower() == pk:
            return float(getattr(rep, "score", 0))
    return None


def _downstream_badness(guarantees, book, guarantor: str) -> float:
    """担保人已被连坐的动量：名下被担保者的 revert/reject 折算。"""
    if guarantees is None or book is None:
        return 0.0
    try:
        children = guarantees.guaranteed_by(guarantor)
    except Exception:
        return 0.0
    total = 0.0
    for child in children:
        rep = None
        for name in book.agents():
            cand = book.get(name)
            if str(getattr(cand, "pubkey", "") or "").lower() == str(child).lower():
                rep = cand
                break
        if rep is None:
            continue
        total += float(getattr(rep, "reverted", 0)) * 15.0 + float(getattr(rep, "rejected", 0)) * 5.0
    return total


def evaluate(request: JoinRequest, *, endorsements: Iterable[dict] = (),
             policy=None, book=None, ledger=None, guarantees=None,
             receipt: dict | None = None, now=None,
             min_guarantor_score: float = 0.0) -> Decision:
    """纯判定：不写台账、不联网。返回 Decision（可序列化，便于留痕）。"""
    d = Decision()
    t = _now(now)

    # 1) 时效
    if t > request.expires_at:
        d.reasons.append("expired: 申请已于 %d 过期" % request.expires_at)
        return d
    if request.requested_at - MAX_SKEW > t:
        d.reasons.append("clock_skew: 申请时间在未来")
        return d

    # 2) 台账：重放 / 已是成员
    if ledger is not None:
        if ledger.seen_nonce(request.nonce):
            d.reasons.append("replay_nonce: nonce 已用过")
            return d
        if ledger.has_pubkey(request.pubkey):
            d.reasons.append("already_member: 该公钥已在场（如需重申先 revoke）")
            return d

    # 3) 背书
    valid: list[Endorsement] = []
    for raw in endorsements or ():
        try:
            end = parse_endorse(raw, request_id=request.id)
        except JoinError as exc:
            d.warnings.append("ignored_endorsement: %s" % exc)
            continue
        if end.created_at + MAX_SKEW < request.requested_at:
            d.warnings.append("ignored_endorsement: 背书早于申请（%s）" % end.guarantor[:12])
            continue
        if end.guarantor.lower() == request.pubkey.lower():
            d.warnings.append("ignored_endorsement: 自保不算背书")
            continue
        valid.append(end)
    d.endorsements = len(valid)
    if not valid:
        d.reasons.append("no_endorsement: 没有有效背书")
        return d

    # 4) 席位 / 策略
    seats = policy.configured_seats() if policy is not None else []
    seat_pubkeys = {str(s.get("pubkey") or "").lower() for s in seats}
    seat_endorsers = [e for e in valid if e.guarantor.lower() in seat_pubkeys]

    # 优先让「有硬声誉的背书人」当担保人；其次席位；再次第一个有效背书
    scored = [( _score_by_pubkey(book, e.guarantor), e) for e in valid]
    rated = [e for (s, e) in scored if s is not None and s >= min_guarantor_score]
    if rated:
        rated.sort(key=lambda e: -(_score_by_pubkey(book, e.guarantor) or 0))
        guarantor = rated[0]
    elif seat_endorsers:
        guarantor = seat_endorsers[0]
    else:
        guarantor = valid[0]
    d.guarantor = guarantor.guarantor

    # 5) 担保人资格：席位 或 达到硬声誉下限
    score = _score_by_pubkey(book, guarantor.guarantor)
    is_seat = guarantor.guarantor.lower() in seat_pubkeys
    if not is_seat:
        if score is None:
            d.warnings.append("guarantor_unrated: 担保人没有硬声誉记录")
        elif score < min_guarantor_score:
            d.reasons.append("guarantor_low_score: 担保人硬声誉 %.1f < 下限 %.1f"
                             % (score, min_guarantor_score))
            return d
    bad = _downstream_badness(guarantees, book, guarantor.guarantor)
    if bad > 0:
        d.reasons.append("guarantor_penalized: 担保人连坐动量 %.1f > 0" % bad)
        return d

    # 6) 门槛：配了席位 → 必须有 member.add 的 T-of-N 凭证；否则 grace
    if seats:
        d.mode = THRESHOLD
        d.required = int(policy.threshold_for(OPEN_OP))
        if not receipt:
            d.reasons.append("receipt_required: 策略已配置 %d 个席位，入场需要 %s 的 %d-of-N 凭证"
                             % (len(seats), OPEN_OP, d.required))
            return d
        from governance import receipt as gov_receipt   # 延迟导入：无治理依赖也能跑 grace
        ok, problems = gov_receipt.verify_receipt(receipt, policy, expected_op=OPEN_OP)
        if not ok:
            d.reasons.append("receipt_invalid: " + "；".join(problems))
            return d
        params = receipt.get("params") or {}
        want = {"pubkey": request.pubkey.lower(), "request_id": request.id.lower()}
        got = {k: str(params.get(k) or "").lower() for k in want}
        if got != want:
            d.reasons.append("receipt_mismatch: 凭证参数绑的是别的申请")
            return d
        d.receipt_used = True
    else:
        d.mode = GRACE
        d.warnings.append("seats_unconfigured: 治理席位未配置，本次按 bootstrap 规则放行——"
                          "接入真实席位后必须补 T-of-N 凭证")

    d.allowed = True
    return d


# ------------------------------------------------------------------ 准入 --
class Admitter(Protocol):
    """接缝层：把「已批准的申请」变成真实的入场动作。"""

    def admit(self, request: JoinRequest, decision: Decision, *, operator_secret: str = "") -> dict:
        ...


class DryRunAdmitter:
    """只产出「本来会做什么」，不碰 relay。用于演练与测试。"""

    def admit(self, request: JoinRequest, decision: Decision, *, operator_secret: str = "") -> dict:
        return {
            "tool": "dry-run",
            "channel_name": channel_name(request.agent_id),
            "would_add_pubkey": request.pubkey,
            "role": "member",
        }


class BuzzCliAdmitter:
    """真准入：`buzz channels create` + `add-member`（9007 + 9000 的 CLI 包装）。

    这条路径之所以是「频道级」：relay 全局成员表改不了（实测 H1），
    频道私有成员表能改，且被加者立刻拿到该频道读写权。
    """

    def __init__(self, *, buzz_bin: str = "buzz", relay_url: str = "",
                 channel_type: str = "stream", visibility: str = "private",
                 timeout: float = 60.0):
        self.buzz_bin = buzz_bin
        self.relay_url = relay_url
        self.channel_type = channel_type
        self.visibility = visibility
        self.timeout = timeout

    # -- 内部 -----------------------------------------------------------
    def _run(self, args: list[str], secret: str) -> dict:
        exe = shutil.which(self.buzz_bin) or self.buzz_bin
        env = os.environ.copy()
        env["BUZZ_PRIVATE_KEY"] = secret
        if self.relay_url:
            env["BUZZ_RELAY_URL"] = self.relay_url
        cmd = [exe, "--format", "json"] + args
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=self.timeout, env=env)
        except OSError as exc:
            raise JoinError("buzz 无法执行（%s）：%s" % (self.buzz_bin, exc)) from exc
        except subprocess.TimeoutExpired as exc:
            raise JoinError("buzz %r 超时" % (args[:2],)) from exc
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise JoinError("buzz 退出码 %d：%s" % (proc.returncode, (err or out)[:300]))
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise JoinError("buzz 输出不是 JSON：%s" % out[:200]) from exc
        return data if isinstance(data, dict) else {"data": data}

    def _find_channel(self, name: str, secret: str) -> str:
        data = self._run(["channels", "list"], secret)
        items = data if isinstance(data, list) else data.get("channels") or data.get("data") or []
        for item in items:
            if isinstance(item, dict) and str(item.get("name") or "") == name:
                return str(item.get("channel_id") or item.get("id") or "")
        return ""

    # -- 对外 -----------------------------------------------------------
    def admit(self, request: JoinRequest, decision: Decision, *, operator_secret: str = "") -> dict:
        if not operator_secret:
            raise JoinError("真准入需要操作者私钥（operator_secret）")
        name = channel_name(request.agent_id)
        channel = self._find_channel(name, operator_secret)   # relay 允许重名，先查重
        created = False
        if not channel:
            data = self._run(["channels", "create", "--name", name,
                              "--type", self.channel_type,
                              "--visibility", self.visibility], operator_secret)
            if not data.get("accepted", False):
                raise JoinError("建频道被拒：%s" % json.dumps(data, ensure_ascii=False)[:300])
            channel = str(data.get("channel_id") or data.get("id") or "")
            if not channel:
                raise JoinError("建频道没回 channel_id")
            created = True
        added = self._run(["channels", "add-member", "--channel", channel,
                           "--pubkey", request.pubkey, "--role", "member"], operator_secret)
        if not added.get("accepted", False):
            raise JoinError("加成员被拒：%s" % json.dumps(added, ensure_ascii=False)[:300])
        return {"tool": "buzz", "channel_id": channel, "channel_name": name,
                "channel_created": created, "role": "member",
                "pubkey": request.pubkey}


def build_member_event(channel: str, pubkey: str, *, kind: int = 9000,
                       role: str = "member", created_at=None) -> dict:
    """NIP-29 频道成员事件（9000 加 / 9001 移）。给回滚与离线演练用。"""
    if not keys.is_hex64(str(channel or "")):
        raise JoinError("频道 id 必须是 64 位 hex（uuid）")
    if not keys.is_hex64(str(pubkey or "")):
        raise JoinError("被加/被移的公钥必须是 64 位 hex")
    tags = [["h", channel], ["p", pubkey]]
    if kind == 9000:
        tags[1].append(role)
    return {"kind": int(kind), "created_at": _now(created_at), "tags": tags, "content": ""}


# ------------------------------------------------------------------ 审批 --
def approve(request: JoinRequest, endorsements: Iterable[dict], *,
            ledger: AdmissionLedger, guarantees_path=None, admitter=None,
            policy=None, book=None, guarantees=None, receipt: dict | None = None,
            operator: str = "", operator_secret: str = "", now=None,
            min_guarantor_score: float = 0.0) -> dict:
    """判定 → 准入 → 入账（含担保边）。被拒也写一行 deny，保证可审计。"""
    decision = evaluate(request, endorsements=endorsements, policy=policy, book=book,
                        ledger=ledger, guarantees=guarantees, receipt=receipt,
                        now=now, min_guarantor_score=min_guarantor_score)
    if not decision.allowed:
        row = ledger.append("join.deny", request=request, decision=decision, operator=operator,
                            at=now)
        return {"schema": SCHEMA_APPROVAL, "allowed": False,
                "decision": decision.as_dict(), "ledger": row}

    admission: dict = {"tool": "none"}
    if admitter is not None:
        admission = admitter.admit(request, decision, operator_secret=operator_secret)

    row = ledger.append("join.approve", request=request, decision=decision,
                        admission=admission, operator=operator, at=now)

    guarantee_row = None
    if guarantees_path and decision.guarantor:
        from governance import guarantees as gov_guarantees
        path = Path(guarantees_path)
        led = gov_guarantees.load_ledger(path)
        if (decision.guarantor, request.pubkey) not in {
                (e["guarantor"], e["guaranteed"]) for e in led.edges()}:
            guarantee_row = {"type": "guarantee.add",
                             "guarantor": decision.guarantor,
                             "guaranteed": request.pubkey,
                             "at": _now(now),
                             "note": "join:%s" % request.id[:16]}
            gov_guarantees.append_row(path, guarantee_row)

    return {"schema": SCHEMA_APPROVAL, "allowed": True,
            "decision": decision.as_dict(), "admission": admission,
            "guarantee": guarantee_row, "ledger": row,
            "rollback": rollback_plan(request, admission)}


def rollback_plan(request: JoinRequest, admission: dict) -> dict:
    """回滚方式随批准一起返回：撤权是「移频道成员 + 台账记一笔」。"""
    return {
        "steps": [
            "buzz channels remove-member --channel %s --pubkey %s" % (
                admission.get("channel_id") or "<channel>", request.pubkey),
            "python -m comms.join revoke --pubkey %s --reason <原因>" % request.pubkey,
            "如需连坐：governance/guarantees.jsonl 追加 guarantee.revoke（带 receipt_id）",
        ],
        "reversible": True,
        "state_changed": ["channel membership", "join-ledger", "guarantees.jsonl"],
    }


def revoke(*, pubkey: str, ledger: AdmissionLedger, reason: str,
           operator: str = "", ledger_at=None) -> dict:
    """撤销某个已入场身份（台账只追加，不改历史行）。"""
    pk = str(pubkey or "").lower()
    if not keys.is_hex64(pk):
        raise JoinError("pubkey 必须是 64 位 hex")
    if not reason.strip():
        raise JoinError("撤销必须写原因（便于追责）")
    row = ledger.append("join.revoke", pubkey=pk, reason=reason, operator=operator, at=ledger_at)
    return {"schema": SCHEMA_APPROVAL, "revoked": pk, "reason": reason, "ledger": row,
            "rollback": "重新入场需重新走 request → endorse → approve"}


# ------------------------------------------------------------------ CLI --
def load_secret(path: str = "", env: str = "HIVE_JOIN_SECRET") -> str:
    """从文件或环境变量取私钥；不从命令行参数取（避免进 shell history / ps）。"""
    raw = ""
    if path:
        raw = Path(path).read_text(encoding="utf-8")
    else:
        raw = os.environ.get(env) or ""
    if not raw.strip():
        raise JoinError("没有私钥：用 --secret-file 或设置 %s" % env)
    return keys.decode_secret(raw)


def _write_json(path: str, data) -> None:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)


def _read_json(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_policy(path: str = ""):
    from governance import policy as gov_policy
    return gov_policy.load_policy(path or None)


def _load_book(audit_path: str = ""):
    """从审计 JSONL 聚合硬声誉；没给路径返回 None（判定降级为「无记录」）。"""
    if not audit_path:
        return None
    from bridge import reputation as rep
    book = rep.ReputationBook()
    for row in rep.load_audit(audit_path):
        book.add_row(row)
    return book


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m comms.join",
        description="可编程入场：申请 / 背书 / 判定 / 审批 / 撤销（不碰链上资产）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_req = sub.add_parser("request", help="申请人签一条入场申请")
    p_req.add_argument("--agent-id", required=True)
    p_req.add_argument("--capability", action="append", default=[])
    p_req.add_argument("--card-event-id", default="")
    p_req.add_argument("--nonce", default="")
    p_req.add_argument("--ttl", type=int, default=DEFAULT_TTL)
    p_req.add_argument("--contact", default="")
    p_req.add_argument("--note", default="")
    p_req.add_argument("--secret-file", default="")
    p_req.add_argument("--out", default="")

    p_end = sub.add_parser("endorse", help="担保人背书一条申请")
    p_end.add_argument("--request", required=True)
    p_end.add_argument("--note", default="")
    p_end.add_argument("--secret-file", default="")
    p_end.add_argument("--out", default="")

    p_ver = sub.add_parser("verify", help="只判定不写台账")
    _common(p_ver)

    p_app = sub.add_parser("approve", help="判定 + 准入 + 入账")
    _common(p_app)
    p_app.add_argument("--admitter", choices=("dry-run", "buzz"), default="dry-run")
    p_app.add_argument("--buzz-bin", default="buzz")
    p_app.add_argument("--buzz-secret-file", default="")
    p_app.add_argument("--relay-url", default="")
    p_app.add_argument("--operator", default="")
    p_app.add_argument("--out", default="")

    p_rev = sub.add_parser("revoke", help="撤销已入场身份")
    p_rev.add_argument("--pubkey", required=True)
    p_rev.add_argument("--reason", required=True)
    p_rev.add_argument("--operator", default="")
    p_rev.add_argument("--ledger", default="")

    p_st = sub.add_parser("status", help="台账概览与链校验")
    p_st.add_argument("--ledger", default="")
    p_st.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)

    try:
        if args.cmd == "request":
            evt = build_request(load_secret(args.secret_file), agent_id=args.agent_id,
                                capabilities=args.capability or ["card"],
                                card_event_id=args.card_event_id, nonce=args.nonce,
                                ttl=args.ttl, contact=args.contact, note=args.note)
            _write_json(args.out, evt)
            if args.out:
                print("申请已写入 %s（id=%s）" % (args.out, evt["id"]))
            return 0

        if args.cmd == "endorse":
            req = parse_request(_read_json(args.request))
            evt = build_endorse(load_secret(args.secret_file), req, note=args.note)
            _write_json(args.out, evt)
            if args.out:
                print("背书已写入 %s（指向 %s）" % (args.out, req.id[:16]))
            return 0

        if args.cmd in ("verify", "approve"):
            req = parse_request(_read_json(args.request))
            ends = [_read_json(p) for p in args.endorse_files]
            ledger = AdmissionLedger(args.ledger or None)
            policy = _load_policy(args.policy)
            book = _load_book(args.book_audit)
            guarantees = _load_guarantees(args.guarantees)
            receipt = _read_json(args.receipt) if args.receipt else None
            if args.cmd == "verify":
                d = evaluate(req, endorsements=ends, policy=policy, book=book,
                             ledger=ledger, guarantees=guarantees, receipt=receipt,
                             min_guarantor_score=args.min_guarantor_score)
                _write_json("", {"request": req.to_public_dict(), "decision": d.as_dict()})
                return 0 if d.allowed else 1

            admitter = None
            op_secret = ""
            if args.admitter == "buzz":
                op_secret = load_secret(args.buzz_secret_file, env="HIVE_JOIN_OPERATOR_SECRET")
                admitter = BuzzCliAdmitter(buzz_bin=args.buzz_bin, relay_url=args.relay_url)
            else:
                admitter = DryRunAdmitter()
            out = approve(req, ends, ledger=ledger, guarantees_path=args.guarantees or None,
                          admitter=admitter, policy=policy, book=book, guarantees=guarantees,
                          receipt=receipt, operator=args.operator, operator_secret=op_secret,
                          min_guarantor_score=args.min_guarantor_score)
            _write_json(args.out, out)
            return 0 if out["allowed"] else 1

        if args.cmd == "revoke":
            out = revoke(pubkey=args.pubkey, ledger=AdmissionLedger(args.ledger or None),
                         reason=args.reason, operator=args.operator)
            _write_json("", out)
            return 0

        if args.cmd == "status":
            ledger = AdmissionLedger(args.ledger or None)
            ok, problems = ledger.verify_chain()
            data = {
                "ledger": str(ledger.path),
                "rows": ledger.count(),
                "approved": ledger.count("join.approve"),
                "denied": ledger.count("join.deny"),
                "revoked": ledger.count("join.revoke"),
                "chain_ok": ok,
                "problems": problems,
                "head": ledger.head(),
                "members": sorted({str(r.get("pubkey") or "") for r in ledger.rows()
                                   if r.get("kind") == "join.approve"}),
            }
            if args.json:
                _write_json("", data)
            else:
                print("台账 %s：%d 行（批准 %d / 拒绝 %d / 撤销 %d）"
                      % (data["ledger"], data["rows"], data["approved"],
                         data["denied"], data["revoked"]))
                print("链校验：%s%s" % ("OK" if ok else "FAILED",
                                       "；".join(problems[:3]) if problems else ""))
                for pk in data["members"]:
                    print("  member %s" % pk)
            return 0 if ok else 1
    except JoinError as exc:
        sys.stderr.write("join: %s\n" % exc)
        return 2
    except FileNotFoundError as exc:
        sys.stderr.write("join: 找不到文件 %s\n" % exc)
        return 2
    return 0


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--request", required=True)
    p.add_argument("--endorse", dest="endorse_files", action="append", default=[],
                   help="背书事件 JSON（可重复）")
    p.add_argument("--policy", default="", help="治理策略 JSON；缺省用 governance/policy.json")
    p.add_argument("--book-audit", default="", help="硬声誉审计 JSONL（可选）")
    p.add_argument("--ledger", default="", help="入场台账；缺省 governance/join-ledger.jsonl")
    p.add_argument("--guarantees", default="", help="担保台账；缺省 governance/guarantees.jsonl")
    p.add_argument("--receipt", default="", help="member.add 的 T-of-N 凭证（配了席位时必需）")
    p.add_argument("--min-guarantor-score", type=float, default=0.0)


def _load_guarantees(path: str = ""):
    from governance import guarantees as gov_guarantees
    return gov_guarantees.load_ledger(Path(path) if path else DEFAULT_GUARANTEES)


if __name__ == "__main__":     # pragma: no cover
    raise SystemExit(main())
