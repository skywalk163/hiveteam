# -*- coding: utf-8 -*-
"""comms.conversation —— L2 信封 + L3 会话的装配层（一个 agent 的通信面）。

协议见 docs/agent-comms-协议.md §16。这一层只做**编排**，不放协议语义：

  * 发：`ask` / `delegate` / `answer` / `deliver`，每次都先落盘再上 relay；
  * 收：`pull` 从 relay 拉「发给我的」信封，逐条验签、按 thread 归档；
  * 恢复：`resume` 给出所有未结案会话的待办（谁欠谁一条回复）。

设计约束（沿用 M1 的抽离缝）：只依赖 relay client + 密钥 + 一个目录。
不 import hiveteam 任务模型；`body.task` 只是个字符串标签，不是外键。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Iterable

from . import envelope as env_mod
from . import keys, session as session_mod

#: 一次 pull 最多处理多少条信封，防止被刷屏拖死。
DEFAULT_PULL_LIMIT = 200


class ConversationError(RuntimeError):
    """编排层失败（会话找不到 / 没有可回的信封 / relay 拒收等）。"""


class _AlreadyKnown(Exception):
    """内部信号：这条信封已经在盘上了，pull 不该把它算作「新增」。"""


@dataclass
class Agent:
    """一个 agent 的通信面：身份 + relay 客户端 + 本地会话目录。

    `client` 只要有 `publish(event)` / `query(filters)` 两个方法就够
    （`comms.client.RelayClient` 满足，测试里可以用内存假 relay）。
    """

    client: object
    secret: str
    root: str
    _store: session_mod.SessionStore | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.secret = keys.decode_secret(self.secret)
        self.pubkey = keys.pubkey_from_secret(self.secret)
        self._store = session_mod.SessionStore(self.root, role=self.pubkey)

    # -- 身份 ---------------------------------------------------------------
    @property
    def npub(self) -> str:
        return keys.bech32_pubkey(self.pubkey)

    @property
    def store(self) -> session_mod.SessionStore:
        assert self._store is not None
        return self._store

    # -- 发 -----------------------------------------------------------------
    def _send(self, *, envelope_type: str, to: Iterable[str], body: dict,
              thread: str = "", reply_to: str = "", subject: str = "",
              seq: int = 0) -> env_mod.Envelope:
        """落盘 → 上 relay。顺序不可颠倒：本地事实先固化，对外事实后送达。"""
        sess = self._session(thread)
        evt = env_mod.build_envelope(
            secret=self.secret, envelope_type=envelope_type, to=to, body=body,
            thread=sess.thread, seq=seq or sess.next_seq(),
            reply_to=reply_to, subject=subject)
        env = sess.record(evt)          # 1) 先落盘（relay 挂了内容也不丢）
        self.client.publish(evt)        # 2) 再上 relay
        return env

    def _session(self, thread: str = "") -> session_mod.Session:
        """按 thread 取会话；没给 thread 就新开一个；文件缺失就按同 id 新建。"""
        th = (thread or "").strip().lower()
        if not th:
            return session_mod.Session.create(self.root, role=self.pubkey)
        try:
            return self.store.load(th)
        except session_mod.SessionError:
            return session_mod.Session.create(self.root, role=self.pubkey, thread=th)

    def ask(self, peer: str, body: dict, *, subject: str = "",
            thread: str = "") -> env_mod.Envelope:
        """发 `request`：问一件事，期待一条 `reply`。"""
        return self._send(envelope_type="request", to=[peer], body=body,
                          thread=thread, subject=subject)

    def delegate(self, peer: str, body: dict, *, subject: str = "",
                 thread: str = "") -> env_mod.Envelope:
        """发 `delegate`：派一个子任务，期待一条 `result`。"""
        return self._send(envelope_type="delegate", to=[peer], body=body,
                          thread=thread, subject=subject)

    def answer(self, thread: str, body: dict, *, subject: str = "") -> env_mod.Envelope:
        """回 `reply`：挂在当前会话里那条欠回复的 request 上。"""
        parent = self._owed(thread, want="reply")
        return self._send(envelope_type="reply", to=[parent.sender], body=body,
                          thread=thread, reply_to=parent.event_id,
                          subject=subject)

    def deliver(self, thread: str, body: dict, *, subject: str = "") -> env_mod.Envelope:
        """回 `result`：挂在当前会话里那条欠回复的 delegate 上。"""
        parent = self._owed(thread, want="result")
        return self._send(envelope_type="result", to=[parent.sender], body=body,
                          thread=thread, reply_to=parent.event_id,
                          subject=subject)

    def report(self, thread: str, body: dict, *, subject: str = "") -> env_mod.Envelope:
        """发 `progress`：给当前欠回复的 delegate 报一次进度。

        进度事件不是信封：不期待回执、不改变会话状态、不进「谁欠谁」的待办。
        它存在的理由是计划 §6.5 原则 2 —— 一个 delegate 可能跑几分钟到几十分钟，
        发起方需要看得见「它还在动、干到哪了」，而不是干等一条 result。
        """
        parent = self._owed(thread, want="result")
        return self._send(envelope_type="progress", to=[parent.sender], body=body,
                          thread=thread, reply_to=parent.event_id,
                          subject=subject)

    def _owed(self, thread: str, *, want: str) -> env_mod.Envelope:
        """找本会话里「别人发给我、期待我回、我还没回」的那条。"""
        try:
            sess = self.store.load(thread)
        except session_mod.SessionError as exc:
            raise ConversationError(str(exc)) from exc
        owed = [m for m in sess.messages
                if m.expects == want and m.addressed_to(self.pubkey)
                and m.sender != self.pubkey
                and not sess.is_answered(m.event_id)]
        if not owed:
            raise ConversationError(
                "会话 %s… 里没有欠回复的 %s 信封" % (sess.thread[:8], want))
        # 只回最新那条：老请求要么已被后一条取代，要么该由调用方显式指定。
        return owed[-1]
    # -- 收 -----------------------------------------------------------------
    def pull(self, *, since: int | None = None, limit: int = DEFAULT_PULL_LIMIT,
             peers: Iterable[str] = ()) -> list[env_mod.Envelope]:
        """拉「发给我的」信封并归档。返回本次**新增**的信封（幂等去重后）。

        过滤器用 `#p` 标签：relay 侧就能筛掉无关消息，不用把全量拉回来。
        `peers` 给了就只收这些发送方的（成员制下的粗粒度白名单）。
        """
        flt: dict = {"kinds": env_mod.kinds(), "#p": [self.pubkey],
                     "limit": int(limit)}
        if since is not None:
            flt["since"] = int(since)
        raw = self.client.query([flt])
        want = {str(p).strip().lower() for p in peers if str(p).strip()}
        out: list[env_mod.Envelope] = []
        for evt in raw or []:
            try:
                env = env_mod.parse_envelope(evt, expect_to=self.pubkey)
            except env_mod.EnvelopeError:
                # 验签不过 / 不是发给我的 / 形状不对：一律跳过，不进会话。
                continue
            if want and env.sender not in want:
                continue
            try:
                out.append(self._ingest(env))
            except _AlreadyKnown:
                continue
            except (env_mod.EnvelopeError, session_mod.SessionError):
                continue
        return out

    def _ingest(self, env: env_mod.Envelope) -> env_mod.Envelope:
        """归档一条收到的信封；已存在则抛 _AlreadyKnown（pull 据此不重复返回）。"""
        try:
            sess = self.store.load(env.thread)
        except session_mod.SessionError:
            sess = session_mod.Session.create(
                self.root, role=self.pubkey, thread=env.thread)
        if sess.record_new(env.raw) is None:
            raise _AlreadyKnown
        return env

    # -- 查询 ---------------------------------------------------------------
    def history(self, thread: str) -> session_mod.Session:
        return self.store.load(thread)

    def progress(self, thread: str) -> dict:
        """看某个会话的进度：最后一条进度事件 + 已收几条。"""
        sess = self.store.load(thread)
        last = sess.latest_progress()
        return {
            "thread": sess.thread,
            "state": sess.state,
            "pct": sess.progress_pct(),
            "count": len(sess.progress_events()),
            "last": last.to_public_dict() if last else None,
        }

    def resume(self) -> list[dict]:
        """断点续传：所有未结案会话的待办清单。"""
        return self.store.resume()

    def sessions(self) -> list[session_mod.Session]:
        return self.store.load_all()


def pull_inbox(agent: Agent, *, since: int | None = None,
               limit: int = DEFAULT_PULL_LIMIT) -> list[dict]:
    """`pull` 的字典版：给 CLI / 外部调用方用的公开形状。"""
    return [e.to_public_dict() for e in agent.pull(since=since, limit=limit)]


def default_root() -> str:
    """默认会话目录：`$HIVE_COMMS_SESSIONS` 或 `~/.hive/comms-sessions`。"""
    raw = os.environ.get("HIVE_COMMS_SESSIONS", "").strip()
    if raw:
        return raw
    return os.path.join(os.path.expanduser("~"), ".hive", "comms-sessions")


def now() -> int:
    return int(time.time())
