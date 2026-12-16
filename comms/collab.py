# -*- coding: utf-8 -*-
"""comms.collab —— 跨 OPC 签名协作频道：派发/交付/变更全程签名留痕。

硬规则：**不在签名频道里发生的「我们当时说好了」，不算数。**

现有 ``comms.envelope`` 是单次消息信封；本模块是「一条跨 OPC 交付链」的契约账本：
谁先派发、谁交了什么摘要、变更请求有没有被对方确认、哪些约定没有留痕。

设计要点：
  * **不新增 relay kind**：复用已验证可写的 ``30078``，每条事件用唯一 ``d`` 槽
    ``collab-<thread>-<seq>``，避免 NIP-33 可替换事件互相覆盖历史；
  * **身份靠签名**：``content.agent`` 必须等于事件 ``pubkey``；签名复用
    ``comms.events`` 的 ``sign_event`` / ``verify_event``；
  * **明文公开可读**：content 复用 ``comms.events._scan_for_private`` 拒收
    绝对路径 / 内部账户名 / 明文凭据；只放摘要与引用；
  * **状态机 fail-closed**：乱序、越权、重复、分叉一律抛 ``CollabError``。

本模块纯标准库、不联网、不发真实事件、不读真实私钥。
"""

from __future__ import annotations

import copy
import json
import re
import secrets as _secrets
import time
from typing import Any, Iterable

from . import events, keys

KIND_COLLAB = 30078
COLLAB_SCHEMA = "hiveteam.collab-event/v1"
CLIENT_TAG = events.CLIENT_TAG
GENESIS = "0" * 64

COLLAB_TYPES = ("dispatch", "delivery", "change_request", "change_accept", "change_reject")
ROLES = ("acquisition", "delivery", "review", "reserve")

D_TAG_PREFIX = "collab-"
T_TAG_ROOT = "hive.collab"
MAX_NOTE = 1000
MAX_TASK_REF = 64

_THREAD_RE = re.compile(r"^[0-9a-f]{32}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_TASK_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,63}$")

CONTENT_FIELDS = (
    "schema", "type", "thread", "seq", "from_party", "to_party", "agent",
    "role", "task_ref", "prev", "artifact_digest", "note",
)


class CollabError(ValueError):
    """协作事件/账本状态机不通过。消息里带明确 reason 代码。"""


def new_thread_id() -> str:
    """新的协作 thread id：32 位小写 hex。"""
    return _secrets.token_hex(16)


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _d_tag(thread: str, seq: int) -> str:
    return "%s%s-%d" % (D_TAG_PREFIX, thread, seq)


def _tag_values(event: dict, key: str) -> list[str]:
    out = []
    for tag in event.get("tags") or []:
        if isinstance(tag, list) and len(tag) >= 2 and tag[0] == key:
            out.append(str(tag[1]))
    return out


def _has_tag(event: dict, tag: list[str]) -> bool:
    for t in event.get("tags") or []:
        if isinstance(t, list) and [str(x) for x in t[:2]] == tag:
            return True
    return False


def _content_json(content: dict) -> str:
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"))


def _parse_content(event: dict) -> dict:
    if not isinstance(event, dict):
        raise CollabError("not_an_event: 事件必须是 dict")
    raw = event.get("content")
    if not isinstance(raw, str):
        raise CollabError("bad_content: content 必须是 JSON 字符串")
    try:
        content = json.loads(raw)
    except ValueError as exc:
        raise CollabError("bad_content_json: content 不是合法 JSON") from exc
    if not isinstance(content, dict):
        raise CollabError("bad_content: content 必须是 JSON 对象")
    return content


def _validate_content_fields(content: dict) -> list[str]:
    problems: list[str] = []
    extra = set(content) - set(CONTENT_FIELDS)
    for k in sorted(extra):
        problems.append("unknown_field:" + str(k))
    missing = [k for k in CONTENT_FIELDS if k not in content]
    if missing:
        problems.append("missing_field:" + ",".join(missing))
        return problems
    if content.get("schema") != COLLAB_SCHEMA:
        problems.append("bad_schema")
    etype = content.get("type")
    if etype not in COLLAB_TYPES:
        problems.append("bad_type")
    if not isinstance(content.get("thread"), str) or not _THREAD_RE.match(content["thread"]):
        problems.append("bad_thread")
    seq = content.get("seq")
    if not _is_int(seq) or seq < 1:
        problems.append("bad_seq")
    for field in ("from_party", "to_party", "prev", "agent"):
        if not _is_hex64(content.get(field)):
            problems.append("bad_field:" + field)
    if _is_hex64(content.get("from_party")) and content.get("from_party") == content.get("to_party"):
        problems.append("same_party")
    if content.get("role") not in ROLES:
        problems.append("bad_role")
    task_ref = content.get("task_ref")
    if not isinstance(task_ref, str) or len(task_ref) > MAX_TASK_REF:
        problems.append("bad_task_ref")
    elif task_ref and not _TASK_REF_RE.match(task_ref):
        problems.append("bad_task_ref")
    digest = content.get("artifact_digest")
    if not isinstance(digest, str):
        problems.append("bad_field:artifact_digest")
    elif digest and not _is_hex64(digest):
        problems.append("bad_artifact_digest")
    elif etype == "delivery" and not _is_hex64(digest):
        problems.append("missing_artifact_digest")
    note = content.get("note")
    if not isinstance(note, str) or len(note) > MAX_NOTE:
        problems.append("bad_note")
    return problems


def build_event(secret: str, *, type: str, thread: str, seq: int,
                from_party: str, to_party: str, role: str,
                task_ref: str = "", prev: str = GENESIS,
                artifact_digest: str = "", note: str = "",
                counterparty_agent_pubkey: str = "",
                created_at: int | None = None) -> dict:
    """构造并签名一条协作事件（kind 恒为 30078，唯一 d 槽 collab-<thread>-<seq>）。"""
    if type not in COLLAB_TYPES:
        raise CollabError("bad_type: 未知事件类型 %r" % (type,))
    if not isinstance(thread, str) or not _THREAD_RE.match(thread):
        raise CollabError("bad_thread: thread 必须是 32 位小写 hex")
    if not _is_int(seq) or seq < 1:
        raise CollabError("bad_seq: seq 从 1 递增")
    if not _is_hex64(from_party):
        raise CollabError("bad_field:from_party 必须是 64 位小写 hex")
    if not _is_hex64(to_party):
        raise CollabError("bad_field:to_party 必须是 64 位小写 hex")
    if from_party == to_party:
        raise CollabError("same_party: from_party 与 to_party 不能相同")
    if role not in ROLES:
        raise CollabError("bad_role: 未知角色 %r" % (role,))
    if not _is_hex64(prev):
        raise CollabError("bad_prev: prev 必须是 64 位 hex")
    if not isinstance(note, str) or len(note) > MAX_NOTE:
        raise CollabError("bad_note: note 必须是不超过 %d 字符的字符串" % MAX_NOTE)
    if not isinstance(task_ref, str) or len(task_ref) > MAX_TASK_REF:
        raise CollabError("bad_task_ref: task_ref 不超过 %d 字符" % MAX_TASK_REF)
    if task_ref and not _TASK_REF_RE.match(task_ref):
        raise CollabError("bad_task_ref: task_ref 形状不合法")
    if artifact_digest and not _is_hex64(artifact_digest):
        raise CollabError("bad_artifact_digest: 必须是 64 位小写 hex")
    if type == "delivery" and not _is_hex64(artifact_digest):
        raise CollabError("missing_artifact_digest: delivery 必须带 64 位 hex artifact_digest")
    if counterparty_agent_pubkey and not _is_hex64(counterparty_agent_pubkey):
        raise CollabError("bad_field:counterparty_agent_pubkey 必须是 64 位小写 hex")

    agent = keys.pubkey_from_secret(secret)
    content = {
        "schema": COLLAB_SCHEMA,
        "type": type,
        "thread": thread,
        "seq": seq,
        "from_party": from_party,
        "to_party": to_party,
        "agent": agent,
        "role": role,
        "task_ref": task_ref,
        "prev": prev,
        "artifact_digest": artifact_digest,
        "note": note,
    }
    try:
        events._scan_for_private(content)
    except events.CardError as exc:
        raise CollabError("private_content: " + str(exc)) from exc

    tags: list[list[str]] = [
        ["d", _d_tag(thread, seq)],
        ["t", T_TAG_ROOT],
        ["t", "%s.%s" % (T_TAG_ROOT, type)],
        ["client", CLIENT_TAG],
        ["p", to_party],
    ]
    if counterparty_agent_pubkey:
        tags.append(["p", counterparty_agent_pubkey])

    evt = {
        "kind": KIND_COLLAB,
        "created_at": int(created_at if created_at is not None else time.time()),
        "tags": tags,
        "content": _content_json(content),
        "pubkey": "",
    }
    return events.sign_event(secret, evt)


def verify_event(event: dict, *, agents_by_party: dict | None = None) -> tuple[bool, list[str]]:
    """校验一条协作事件；返回 (ok, problems)。problems 是明确 reason 列表。"""
    problems: list[str] = []
    if not isinstance(event, dict):
        return False, ["not_an_event"]
    if not events.verify_event(event):
        problems.append("bad_signature")
    try:
        kind = int(event.get("kind", -1))
    except (TypeError, ValueError):
        kind = -1
    if kind != KIND_COLLAB:
        problems.append("bad_kind")
    try:
        content = _parse_content(event)
    except CollabError as exc:
        problems.append(str(exc).split(":")[0])
        return False, problems

    problems.extend(_validate_content_fields(content))
    if content.get("agent") != event.get("pubkey"):
        problems.append("agent_pubkey_mismatch")

    # 标签与 content 交叉校验
    thread = content.get("thread")
    seq = content.get("seq")
    if isinstance(thread, str) and _THREAD_RE.match(thread) and _is_int(seq):
        d_vals = _tag_values(event, "d")
        if d_vals != [_d_tag(thread, seq)]:
            problems.append("bad_d_tag")
        etype = content.get("type")
        t_vals = _tag_values(event, "t")
        if T_TAG_ROOT not in t_vals:
            problems.append("missing_t_tag")
        if isinstance(etype, str) and ("%s.%s" % (T_TAG_ROOT, etype)) not in t_vals:
            problems.append("missing_t_tag")
        if not _has_tag(event, ["client", CLIENT_TAG]):
            problems.append("missing_client_tag")
        to_party = content.get("to_party")
        if isinstance(to_party, str) and not _has_tag(event, ["p", to_party]):
            problems.append("missing_p_tag")

    if agents_by_party is not None:
        from_party = content.get("from_party")
        agent = content.get("agent")
        allowed = []
        if isinstance(agents_by_party, dict) and isinstance(from_party, str):
            allowed = agents_by_party.get(from_party) or []
        if not isinstance(allowed, (list, tuple, set)) or agent not in allowed:
            problems.append("agent_not_in_party")

    return (not problems), problems


def _summary(event: dict) -> dict:
    c = _parse_content(event)
    return {
        "event_id": str(event.get("id", "")),
        "type": c.get("type"),
        "seq": c.get("seq"),
        "from_party": c.get("from_party"),
        "to_party": c.get("to_party"),
        "agent": c.get("agent"),
        "role": c.get("role"),
        "artifact_digest": c.get("artifact_digest"),
        "note": c.get("note"),
    }


class CollabLedger:
    """按 thread 维护签名协作链；每条事件先验签再过状态机。"""

    def __init__(self, *, agents_by_party: dict | None = None):
        self.agents_by_party = agents_by_party
        self.threads: dict[str, list[dict]] = {}
        self._ids: set[str] = set()

    def append(self, event: dict) -> dict:
        ok, problems = verify_event(event, agents_by_party=self.agents_by_party)
        if not ok:
            raise CollabError("invalid_event: " + ",".join(problems))
        content = _parse_content(event)
        tid = content["thread"]
        etype = content["type"]
        seq = content["seq"]
        eid = str(event.get("id", ""))
        if eid in self._ids:
            raise CollabError("duplicate_event: 同一事件不能重复 append")

        evs = self.threads.get(tid)
        if not evs:
            if etype != "dispatch":
                raise CollabError("first_event_must_be_dispatch: 首条必须是 dispatch")
            if seq != 1:
                raise CollabError("bad_seq: 首条 seq 必须为 1")
            if content["prev"] != GENESIS:
                raise CollabError("bad_prev: 首条 prev 必须是 GENESIS")
            self.threads[tid] = [event]
            self._ids.add(eid)
            return _summary(event)

        last = evs[-1]
        last_c = _parse_content(last)
        if seq != last_c["seq"] + 1:
            raise CollabError("bad_seq: 期望 seq=%d，实际 %d（跳号或分叉）"
                              % (last_c["seq"] + 1, seq))
        if content["prev"] != last.get("id"):
            raise CollabError("bad_prev: prev 与上一条事件 id 不符（断链或分叉）")

        dispatch_c = _parse_content(evs[0])
        parties = (dispatch_c["from_party"], dispatch_c["to_party"])

        if etype == "dispatch":
            raise CollabError("unexpected_dispatch: 同一 thread 只能有一条 dispatch")
        if etype == "delivery":
            if content["from_party"] != dispatch_c["to_party"] \
                    or content["to_party"] != dispatch_c["from_party"]:
                raise CollabError("delivery_direction: delivery 只能由 dispatch.to_party 发回 dispatch.from_party")
            if not content["artifact_digest"]:
                raise CollabError("missing_artifact_digest: delivery 必须带 artifact_digest")
            if any(_parse_content(e)["type"] == "delivery" for e in evs):
                raise CollabError("duplicate_delivery: 该 thread 已有 delivery")
        elif etype == "change_request":
            if content["from_party"] not in parties or content["to_party"] not in parties:
                raise CollabError("party_not_in_thread: 变更请求只能由 thread 双方发出")
            if not str(content.get("note") or "").strip():
                raise CollabError("empty_note: change_request 的 note 不能为空")
            if self.pending_change(tid) is not None:
                raise CollabError("pending_change_exists: 同一 thread 同时只能有 1 条未决变更")
        elif etype in ("change_accept", "change_reject"):
            pend = self.pending_change(tid)
            if pend is None:
                raise CollabError("no_pending_change: 没有待确认的 change_request")
            if content["from_party"] == pend["from_party"]:
                raise CollabError("self_confirm_forbidden: 请求方不能确认自己的变更")
            if content["from_party"] != pend["to_party"] or content["to_party"] != pend["from_party"]:
                raise CollabError("not_counterparty: 只能由变更请求的对方确认")

        evs.append(event)
        self._ids.add(eid)
        return _summary(event)

    def timeline(self, thread: str) -> list[dict]:
        return [_summary(e) for e in self.threads.get(thread, [])]

    def pending_change(self, thread: str) -> dict | None:
        pending = None
        for e in self.threads.get(thread, []):
            c = _parse_content(e)
            if c["type"] == "change_request":
                pending = _summary(e)
            elif c["type"] in ("change_accept", "change_reject"):
                pending = None
        return pending

    def is_complete(self, thread: str) -> bool:
        evs = self.threads.get(thread, [])
        if not evs:
            return False
        types = [_parse_content(e)["type"] for e in evs]
        return "dispatch" in types and "delivery" in types and self.pending_change(thread) is None

    def export(self, thread: str) -> dict:
        evs = self.threads.get(thread, [])
        return {
            "thread": thread,
            "events": [copy.deepcopy(e) for e in evs],
            "head": str(evs[-1].get("id", "")) if evs else GENESIS,
            "complete": self.is_complete(thread),
        }


def audit_events(events_in: Iterable, *, agents_by_party: dict | None = None) -> dict:
    """对任意（可乱序）事件输入按 thread 重建并审计。

    返回 ``{ok, threads: {thread: {ok, problems, complete}}, problems}``。
    没有 dispatch 的 delivery、没有 change_request 的 change_accept、
    篡改/伪造事件都判 not ok，并给出明确 reason。
    """
    raw_events = list(events_in or [])
    valid_by_thread: dict[str, list[dict]] = {}
    problems_by_thread: dict[str, list[str]] = {}
    global_problems: list[str] = []

    def _thread_of(ev: Any) -> str | None:
        try:
            c = _parse_content(ev)
        except CollabError:
            return None
        th = c.get("thread")
        return th if isinstance(th, str) and _THREAD_RE.match(th) else None

    for idx, ev in enumerate(raw_events):
        ok, probs = verify_event(ev, agents_by_party=agents_by_party)
        tid = _thread_of(ev)
        if not ok:
            key = tid or "__invalid__"
            for p in probs:
                problems_by_thread.setdefault(key, []).append("invalid_event:" + p)
            if tid is None:
                global_problems.append("invalid_event[index=%d]:%s" % (idx, ",".join(probs)))
            continue
        c = _parse_content(ev)
        valid_by_thread.setdefault(c["thread"], []).append(ev)

    all_tids = sorted(set(valid_by_thread) | set(problems_by_thread))
    threads: dict[str, dict] = {}
    for tid in all_tids:
        probs = list(problems_by_thread.get(tid, []))
        evs = sorted(valid_by_thread.get(tid, []),
                     key=lambda e: (_parse_content(e)["seq"],
                                    int(e.get("created_at", 0) or 0), str(e.get("id", ""))))
        ledger = CollabLedger(agents_by_party=agents_by_party)
        for e in evs:
            try:
                ledger.append(e)
            except CollabError as exc:
                probs.append(str(exc))

        all_types: list[str] = []
        for ev in raw_events:
            if _thread_of(ev) != tid:
                continue
            try:
                all_types.append(_parse_content(ev).get("type"))
            except CollabError:
                pass
        if "delivery" in all_types and "dispatch" not in all_types:
            probs.append("missing_dispatch: delivery requires a preceding dispatch")
        if any(t in ("change_accept", "change_reject") for t in all_types) \
                and "change_request" not in all_types:
            probs.append("missing_change_request: change response requires a change_request")

        seen = set()
        uniq: list[str] = []
        for p in probs:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        complete = (not uniq) and ledger.is_complete(tid)
        threads[tid] = {"ok": not uniq, "problems": uniq, "complete": complete}
        for p in uniq:
            global_problems.append("%s: %s" % (tid, p))

    ok_all = not global_problems and all(t["ok"] for t in threads.values())
    return {"ok": ok_all, "threads": threads, "problems": global_problems}