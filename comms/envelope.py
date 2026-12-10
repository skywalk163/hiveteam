# -*- coding: utf-8 -*-
"""comms.envelope —— L2 信封：request / reply / delegate / result（签名明文）。

协议见 docs/agent-comms-协议.md §10–§14。四条硬约束：

1. **信封是普通事件，不是可替换事件**。消息只能追加，后来的同 thread 消息
   绝不能覆盖先前的——所以 kind 落在 NIP-01 的 40000–49999「应用自定义」段，
   而不是 M1 名片用的 30000–39999 可替换段。
2. **一种信封一个 kind**：relay 侧按 kind 白名单放行、订阅方按 kind 取件，
   不必解析 content 才知道这是不是给我的活。
3. **签名明文阶段**：身份可验证性 100% 由事件自身的 BIP340 签名提供
   （`pubkey` 是从签名里恢复的，伪造不了）。因此 content 是**公开可读**的，
   禁止放任何秘密、路径、内部账户名——复用 M1 的 `_scan_for_private`。
4. **`from` 必须等于事件 `pubkey`**：否则 B 可以拿别人的事件声称自己是 C。
   这条在 build 时写入、在 parse 时强校验，不靠调用方自觉。
"""

from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import events, keys

ENVELOPE_SCHEMA = "hiveteam.envelope/v1"
CLIENT_TAG = events.CLIENT_TAG

#: 信封 kind 基址。NIP-01：40000–49999 = 应用自定义、**非可替换**、正常存储。
#: 换号段是部署参数（relay 白名单不收时的唯一改动点），不是协议变更。
KIND_BASE_DEFAULT = 40000
KIND_BASE_MIN = 40000
KIND_BASE_MAX = 49995

#: 四种信封的固定顺序；kind = 基址 + 序号，同序保证号段连续、便于白名单。
#: `progress` 是第五个 kind，但它**不是信封**——它是会话内的进度事件，
#: 不期待回执、不起 thread、不参与「谁欠谁」的待办计算（见 §15.4）。
TYPE_ORDER = ("request", "reply", "delegate", "result", "progress")

#: 真正意义上的「信封」（有问有答的四种）。progress 不在其中。
ENVELOPE_TYPES = ("request", "reply", "delegate", "result")

#: 每种信封「期待对方回什么」。空串 = 终结型，不需要回。
EXPECTS = {
    "request": "reply",
    "reply": "",
    "delegate": "result",
    "result": "",
    "progress": "",
}

#: 需要 `reply_to` 指回父事件的类型（有来有回）。
#: progress 也要指回它汇报的那条 delegate —— 否则不知道在给谁报进度。
NEEDS_REPLY_TO = ("reply", "result", "progress")

#: 起 thread 的类型（reply/result/progress 必须挂到已有 thread 上）。
STARTS_THREAD = ("request", "delegate")

MAX_CONTENT_BYTES = 32 * 1024
MAX_TEXT = 4000
MAX_TO = 8
MAX_ARTIFACTS = 16
MAX_ARTIFACT_FIELD = 512
MAX_PROGRESS_TEXT = 500
RESULT_STATUSES = ("ok", "error", "partial")

#: 进度百分比的分母固定 100；progress 事件的 `pct` 是 0–100 的整数。
PROGRESS_PCT_MIN = 0
PROGRESS_PCT_MAX = 100

#: body 允许的键，按类型分别约束。多出来的键直接拒收，不做「宽容解析」。
BODY_KEYS = {
    "request": frozenset({"text", "data"}),
    "reply": frozenset({"text", "data"}),
    "delegate": frozenset({"text", "data", "task", "deadline"}),
    "result": frozenset({"text", "data", "status", "artifacts"}),
    "progress": frozenset({"text", "pct", "data"}),
}

_THREAD_RE = re.compile(r"^[0-9a-f]{32}$")
_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")


def _kind_base() -> int:
    raw = os.environ.get("HIVE_COMMS_KIND_BASE", "")
    if not raw.strip():
        return KIND_BASE_DEFAULT
    try:
        base = int(raw.strip())
    except ValueError as exc:
        raise ValueError("HIVE_COMMS_KIND_BASE 必须是整数") from exc
    if not KIND_BASE_MIN <= base <= KIND_BASE_MAX:
        raise ValueError(
            "HIVE_COMMS_KIND_BASE 必须落在 %d–%d（40000–49999 才是非可替换段）"
            % (KIND_BASE_MIN, KIND_BASE_MAX))
    return base


KIND_BY_TYPE = {t: _kind_base() + i + 1 for i, t in enumerate(TYPE_ORDER)}
TYPE_BY_KIND = {v: k for k, v in KIND_BY_TYPE.items()}
ALL_KINDS = tuple(KIND_BY_TYPE[t] for t in TYPE_ORDER)


class EnvelopeError(ValueError):
    """信封不合规（构建期或解析期）。"""


def kinds() -> list[int]:
    """四种信封的 kind 列表，供订阅/查询过滤器用。"""
    return list(ALL_KINDS)


def kind_of(envelope_type: str) -> int:
    try:
        return KIND_BY_TYPE[envelope_type]
    except KeyError as exc:
        raise EnvelopeError("未知信封类型：" + repr(envelope_type)) from exc


def type_of_kind(kind: int) -> str:
    try:
        return TYPE_BY_KIND[int(kind)]
    except (KeyError, TypeError, ValueError) as exc:
        raise EnvelopeError("不是信封 kind：" + repr(kind)) from exc


def new_thread_id() -> str:
    """新的会话 id：32 位小写 hex（16 字节随机）。发起方生成一次，全 thread 复用。"""
    return _secrets.token_hex(16)


def _as_pubkey(value: str, what: str) -> str:
    pk = (value or "").strip().lower()
    if not keys.is_hex64(pk):
        raise EnvelopeError("%s 必须是 64 位 hex 公钥：%r" % (what, value))
    return pk


def normalize_recipients(to: Iterable[str]) -> list[str]:
    """收件人去重保序，1–8 个。空值/格式不对直接拒收。"""
    if isinstance(to, str):
        to = [to]
    out: list[str] = []
    seen: set[str] = set()
    for raw in to or []:
        pk = _as_pubkey(str(raw), "收件人")
        if pk not in seen:
            seen.add(pk)
            out.append(pk)
    if not out:
        raise EnvelopeError("收件人不能为空（至少 1 个 pubkey）")
    if len(out) > MAX_TO:
        raise EnvelopeError("收件人最多 %d 个" % MAX_TO)
    return out


def _check_body(envelope_type: str, body: Any) -> dict:
    if not isinstance(body, dict):
        raise EnvelopeError("body 必须是 JSON 对象")
    allowed = BODY_KEYS[envelope_type]
    extra = set(body) - allowed
    if extra:
        raise EnvelopeError(
            "%s 信封的 body 不允许这些键：%s（允许：%s）"
            % (envelope_type, ",".join(sorted(extra)), ",".join(sorted(allowed))))
    out: dict[str, Any] = {}

    if "text" in body:
        text = body["text"]
        if not isinstance(text, str):
            raise EnvelopeError("body.text 必须是字符串")
        if len(text) > MAX_TEXT:
            raise EnvelopeError("body.text 超过 %d 字符" % MAX_TEXT)
        if text.strip():
            out["text"] = text
    if "data" in body:
        data = body["data"]
        if not isinstance(data, dict):
            raise EnvelopeError("body.data 必须是 JSON 对象")
        out["data"] = data
    if "task" in body:
        task = str(body["task"]).strip()
        if not _TASK_RE.match(task):
            raise EnvelopeError("body.task 只允许 1–64 位字母/数字与 . _ : / -")
        out["task"] = task
    if "deadline" in body:
        try:
            deadline = int(body["deadline"])
        except (TypeError, ValueError) as exc:
            raise EnvelopeError("body.deadline 必须是 Unix 秒整数") from exc
        if deadline <= 0:
            raise EnvelopeError("body.deadline 必须为正")
        out["deadline"] = deadline
    if "status" in body:
        status = str(body["status"]).strip().lower()
        if status not in RESULT_STATUSES:
            raise EnvelopeError(
                "body.status 只允许 %s" % "/".join(RESULT_STATUSES))
        out["status"] = status
    if "artifacts" in body:
        arts = body["artifacts"]
        if not isinstance(arts, list):
            raise EnvelopeError("body.artifacts 必须是数组")
        if len(arts) > MAX_ARTIFACTS:
            raise EnvelopeError("body.artifacts 最多 %d 条" % MAX_ARTIFACTS)
        cleaned = []
        for art in arts:
            if not isinstance(art, dict):
                raise EnvelopeError("body.artifacts 每条必须是对象")
            extra_art = set(art) - {"kind", "ref", "note"}
            if extra_art:
                raise EnvelopeError(
                    "body.artifacts 只允许 kind/ref/note：%s"
                    % ",".join(sorted(extra_art)))
            item = {}
            for k in ("kind", "ref", "note"):
                if k in art:
                    v = str(art[k])
                    if len(v) > MAX_ARTIFACT_FIELD:
                        raise EnvelopeError(
                            "body.artifacts.%s 超过 %d 字符" % (k, MAX_ARTIFACT_FIELD))
                    item[k] = v
            if not item:
                raise EnvelopeError("body.artifacts 每条不能为空对象")
            cleaned.append(item)
        out["artifacts"] = cleaned
    if "pct" in body:
        pct = body["pct"]
        if isinstance(pct, bool) or not isinstance(pct, int):
            raise EnvelopeError("body.pct 必须是整数（0–100）")
        if not PROGRESS_PCT_MIN <= pct <= PROGRESS_PCT_MAX:
            raise EnvelopeError("body.pct 必须落在 0–100")
        out["pct"] = pct

    # result 必须明说成败：不让「没说 status」被默认为成功。
    if envelope_type == "result" and "status" not in out:
        raise EnvelopeError("result 信封必须带 body.status（ok/error/partial）")
    if not out:
        raise EnvelopeError("body 不能为空（至少给 text / data / task / status 之一）")
    return out


def build_content(*, envelope_type: str, sender: str, to: Iterable[str],
                  body: Any, thread: str = "", seq: int = 1,
                  reply_to: str = "", subject: str = "",
                  created_at: int | None = None) -> dict:
    """构造并校验信封 content（不含签名）。"""
    etype = str(envelope_type or "").strip().lower()
    if etype not in BODY_KEYS:
        raise EnvelopeError("未知信封类型：" + repr(envelope_type))
    from_pk = _as_pubkey(sender, "sender")
    recipients = normalize_recipients(to)

    th = (thread or "").strip().lower()
    if not th:
        if etype in NEEDS_REPLY_TO:
            raise EnvelopeError("%s 信封必须带 thread（挂到已有会话上）" % etype)
        th = new_thread_id()
    elif not _THREAD_RE.match(th):
        raise EnvelopeError("thread 必须是 32 位小写 hex")

    try:
        seq_i = int(seq)
    except (TypeError, ValueError) as exc:
        raise EnvelopeError("seq 必须是整数") from exc
    if seq_i < 1:
        raise EnvelopeError("seq 从 1 开始")

    parent = (reply_to or "").strip().lower()
    if parent and not keys.is_hex64(parent):
        raise EnvelopeError("reply_to 必须是 64 位 hex 事件 id")
    if not parent and etype in NEEDS_REPLY_TO:
        raise EnvelopeError("%s 信封必须带 reply_to（指回父事件）" % etype)

    subj = (subject or "").strip()
    if len(subj) > 120:
        raise EnvelopeError("subject 超过 120 字符")

    content: dict[str, Any] = {
        "schema": ENVELOPE_SCHEMA,
        "type": etype,
        "thread": th,
        "seq": seq_i,
        "from": from_pk,
        "to": recipients,
        "body": _check_body(etype, body),
        "created_at": int(created_at if created_at is not None else time.time()),
    }
    if parent:
        content["reply_to"] = parent
    if subj:
        content["subject"] = subj

    # 明文信封公开可读：复用 M1 的隐私红线，构建期就拒收。
    try:
        events._scan_for_private(content)
    except events.CardError as exc:
        raise EnvelopeError(str(exc)) from exc
    return content


def build_envelope(*, secret: str, envelope_type: str, to: Iterable[str],
                   body: Any, thread: str = "", seq: int = 1,
                   reply_to: str = "", subject: str = "",
                   created_at: int | None = None) -> dict:
    """构造并签名一个信封事件。"""
    sender = keys.pubkey_from_secret(secret)
    content = build_content(
        envelope_type=envelope_type, sender=sender, to=to, body=body,
        thread=thread, seq=seq, reply_to=reply_to, subject=subject,
        created_at=created_at)
    etype = content["type"]
    tags: list[list[str]] = [["p", pk] for pk in content["to"]]
    if content.get("reply_to"):
        tags.append(["e", content["reply_to"]])
    tags.append(["t", etype])
    tags.append(["client", CLIENT_TAG])
    evt = {
        "kind": kind_of(etype),
        "created_at": content["created_at"],
        "tags": tags,
        "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
        "pubkey": "",
    }
    blob = len(evt["content"].encode("utf-8"))
    if blob > MAX_CONTENT_BYTES:
        raise EnvelopeError(
            "信封 content 超过 %d 字节（实际 %d）" % (MAX_CONTENT_BYTES, blob))
    return events.sign_event(secret, evt)


@dataclass
class Envelope:
    """解析后的信封（只读视图）。`sender` 已确认等于事件 pubkey。"""

    event_id: str
    kind: int
    type: str
    thread: str
    seq: int
    sender: str
    to: list[str] = field(default_factory=list)
    reply_to: str = ""
    subject: str = ""
    body: dict = field(default_factory=dict)
    created_at: int = 0
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def expects(self) -> str:
        """期待对方回什么（空串 = 终结型）。progress 也是终结型：不期待回执。"""
        return EXPECTS.get(self.type, "")

    @property
    def is_root(self) -> bool:
        return self.type in STARTS_THREAD and not self.reply_to

    @property
    def is_progress(self) -> bool:
        """是不是进度事件（会话内的过程汇报，不是信封）。"""
        return self.type == "progress"

    def pct(self) -> int:
        """进度百分比；不是 progress 事件返回 -1（区别于合法的 0）。"""
        if not self.is_progress:
            return -1
        return int(self.body.get("pct", 0))

    def status(self) -> str:
        return str(self.body.get("status", ""))

    def addressed_to(self, pubkey: str) -> bool:
        return (pubkey or "").strip().lower() in self.to

    def to_public_dict(self) -> dict:
        d = {
            "event_id": self.event_id,
            "kind": self.kind,
            "type": self.type,
            "thread": self.thread,
            "seq": self.seq,
            "from": self.sender,
            "from_npub": keys.bech32_pubkey(self.sender),
            "to": list(self.to),
            "created_at": self.created_at,
            "body": dict(self.body),
        }
        if self.reply_to:
            d["reply_to"] = self.reply_to
        if self.subject:
            d["subject"] = self.subject
        return d


def parse_envelope(event: dict, *, expect_from: str = "",
                   expect_to: str = "", thread: str = "",
                   verify: bool = True) -> Envelope:
    """把事件解析成 Envelope，并强校验「这真是 sender 发的」。

    `verify=True` 时校验 BIP340 签名与事件 id；`from` 必须等于事件 pubkey。
    `expect_from` / `expect_to` / `thread` 给了就做对应的期望校验，不匹配抛
    EnvelopeError——调用方不必自己再比一遍。
    """
    if not isinstance(event, dict):
        raise EnvelopeError("信封必须是事件对象")
    try:
        kind = int(event.get("kind", -1))
    except (TypeError, ValueError) as exc:
        raise EnvelopeError("kind 不是整数") from exc
    etype = type_of_kind(kind)

    if verify and not events.verify_event(event):
        raise EnvelopeError("信封签名/事件 id 校验不通过（可能被篡改或不是原发送方）")

    raw_content = event.get("content")
    try:
        content = json.loads(raw_content or "{}")
    except json.JSONDecodeError as exc:
        raise EnvelopeError("content 不是合法 JSON") from exc
    if not isinstance(content, dict):
        raise EnvelopeError("content 必须是 JSON 对象")
    if content.get("schema") != ENVELOPE_SCHEMA:
        raise EnvelopeError("schema 不是 " + ENVELOPE_SCHEMA)

    declared = str(content.get("type", "")).strip().lower()
    if declared != etype:
        raise EnvelopeError(
            "content.type=%r 与 kind=%d（%s）不一致" % (declared, kind, etype))

    # 核心防伪：from 必须就是签名者本人。
    from_pk = _as_pubkey(str(content.get("from", "")), "from")
    event_pubkey = str(event.get("pubkey", "")).strip().lower()
    if from_pk != event_pubkey:
        raise EnvelopeError(
            "from 与事件签名者不一致（声称 %s…，实际 %s…）"
            % (from_pk[:12], event_pubkey[:12]))

    th = str(content.get("thread", "")).strip().lower()
    if not _THREAD_RE.match(th):
        raise EnvelopeError("thread 必须是 32 位小写 hex")
    try:
        seq_i = int(content.get("seq"))
    except (TypeError, ValueError) as exc:
        raise EnvelopeError("seq 必须是整数") from exc
    if seq_i < 1:
        raise EnvelopeError("seq 从 1 开始")

    recipients = normalize_recipients(content.get("to") or [])
    body = _check_body(etype, content.get("body"))
    parent = str(content.get("reply_to", "")).strip().lower()
    if parent and not keys.is_hex64(parent):
        raise EnvelopeError("reply_to 必须是 64 位 hex 事件 id")
    if not parent and etype in NEEDS_REPLY_TO:
        raise EnvelopeError("%s 信封必须带 reply_to" % etype)

    # 标签与 content 交叉校验：防止「标签指向 A、content 指向 B」的分裂。
    tag_p = sorted(events.tag_values(event, "p"))
    if tag_p != sorted(recipients):
        raise EnvelopeError("p 标签与 content.to 不一致")
    tag_e = events.tag_values(event, "e")
    if parent and tag_e and parent not in tag_e:
        raise EnvelopeError("e 标签与 content.reply_to 不一致")

    if expect_from and from_pk != _as_pubkey(expect_from, "expect_from"):
        raise EnvelopeError("发送方不是期望的 agent")
    if expect_to and not (expect_to.strip().lower() in recipients):
        raise EnvelopeError("该信封不是发给指定 agent 的")
    if thread and th != thread.strip().lower():
        raise EnvelopeError("thread 不是期望的会话")

    try:
        created = int(content.get("created_at") or event.get("created_at") or 0)
    except (TypeError, ValueError) as exc:
        raise EnvelopeError("created_at 不是整数") from exc

    return Envelope(
        event_id=str(event.get("id", "")),
        kind=kind,
        type=etype,
        thread=th,
        seq=seq_i,
        sender=from_pk,
        to=recipients,
        reply_to=parent,
        subject=str(content.get("subject", "")),
        body=body,
        created_at=created,
        raw=event,
    )
