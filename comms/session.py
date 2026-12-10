# -*- coding: utf-8 -*-
"""comms.session —— L3 会话：一次协作 = 一个 thread，落盘可恢复。

协议见 docs/agent-comms-协议.md §15。三条硬约束（对应计划 §6.5 原则 2）：

1. **落盘是 append-only JSONL**，一行一个信封。写入用「写临时文件 + fsync +
   os.replace」的原子追加法：进程在任何时刻被杀，最坏丢掉**正在写的那一行**，
   已确认的行一定还在。不用 SQLite：一个 thread 的消息量级是几十条，
   JSONL 能被人直接 `cat` 看，符合「抽离缝」里不引第三方依赖的要求。
2. **恢复不猜状态**：`Session.load()` 只从盘上的信封重建状态，不信任任何
   「上次退出时我说我在等谁」的快照。盘是唯一事实来源。
3. **断点续传**：`pending()` 从盘上算出「我发出去还没人回」和「我欠别人回复」
   两类待办，所以 agent 挂掉重启后不需要重新走一遍握手。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from typing import Iterable, Iterator

from . import envelope as env_mod
from . import keys

SCHEMA = "hiveteam.session/v1"

#: thread id 形状：32 位小写 hex（16 字节随机，见 envelope.new_thread_id）。
_THREAD_RE = re.compile(r"^[0-9a-f]{32}$")


def is_thread_id(value: str) -> bool:
    """是不是一个合法 thread id（32 位小写 hex）。"""
    return bool(_THREAD_RE.match(value or ""))

STATE_OPEN = "open"
STATE_ANSWERED = "answered"
STATE_DONE = "done"
STATE_FAILED = "failed"

#: 会话从发起到结案的允许状态转移。非法转移直接拒，不做「尽力而为」。
_TRANSITIONS = {
    STATE_OPEN: {STATE_OPEN, STATE_ANSWERED, STATE_DONE, STATE_FAILED},
    STATE_ANSWERED: {STATE_ANSWERED, STATE_DONE, STATE_FAILED},
    STATE_DONE: {STATE_DONE},
    STATE_FAILED: {STATE_FAILED},
}


class SessionError(ValueError):
    """会话状态或落盘文件有问题。"""


def _atomic_append(path: str, line: str) -> None:
    """原子追加一行：整文件重写 + fsync + os.replace。

    为什么不是 `open(path, "a")`：追加写在中途被杀会留下半行，恢复时
    整条 thread 解析失败。这里宁可多一次全量写（thread 只有几十行），
    换「要么整行在，要么整行不在」。
    """
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d or ".", prefix=".session-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as src:
                    for old in src:
                        if old.strip():
                            fh.write(old.rstrip("\n") + "\n")
            fh.write(line.rstrip("\n") + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_lines(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    out: list[str] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(line.strip())
    return out


def session_path(root: str, thread: str) -> str:
    """会话文件路径：`<root>/<thread>.jsonl`。thread 必须是 32 位小写 hex。"""
    th = (thread or "").strip().lower()
    if not is_thread_id(th):
        raise SessionError("thread 必须是 32 位小写 hex")
    return os.path.join(root, th + ".jsonl")


@dataclass
class Session:
    """一个 thread 的可恢复视图。

    `role` 是本地 agent 自己的 pubkey——会话是「以我为主语」的，同一份盘
    从 A 看和从 B 看结论不同（谁欠谁一条回复），所以必须显式给。
    """

    thread: str
    role: str
    path: str = ""
    state: str = STATE_OPEN
    messages: list[env_mod.Envelope] = field(default_factory=list)

    # -- 构造与恢复 ---------------------------------------------------------
    @classmethod
    def create(cls, root: str, *, role: str, thread: str = "") -> "Session":
        """新建会话（thread 不给就生成一个）。落盘文件此时还不创建。"""
        th = (thread or env_mod.new_thread_id()).strip().lower()
        return cls(thread=th, role=_role_pubkey(role),
                   path=session_path(root, th))

    @classmethod
    def load(cls, root: str, thread: str, *, role: str) -> "Session":
        """从盘上恢复会话；文件不存在抛 SessionError（不静默新建）。"""
        path = session_path(root, thread)
        if not os.path.exists(path):
            raise SessionError("会话文件不存在：" + os.path.basename(path))
        sess = cls(thread=thread.strip().lower(), role=_role_pubkey(role),
                   path=path)
        bad = 0
        for i, line in enumerate(_read_lines(path), start=1):
            try:
                raw = json.loads(line)
                evt = raw["event"] if isinstance(raw, dict) and "event" in raw else raw
                sess._apply(env_mod.parse_envelope(evt))
            except (json.JSONDecodeError, KeyError, env_mod.EnvelopeError):
                bad += 1
        if bad:
            # 半行/被篡改的行不能静默吞掉：告诉调用方「恢复不完整」。
            raise SessionError(
                "会话文件有 %d 行无法解析（%s）；已确认的 %d 条仍可用"
                % (bad, os.path.basename(path), len(sess.messages)))
        return sess

    # -- 追加 ---------------------------------------------------------------
    def has(self, event_id: str) -> bool:
        """这条信封是否已在会话里（去重靠它，不靠异常）。"""
        return any(m.event_id == event_id for m in self.messages)

    def record(self, event: dict) -> env_mod.Envelope:
        """校验并追加一个信封事件：先落盘成功，再进内存。

        顺序不能反：先改内存后落盘的话，落盘失败会让内存里多出一条盘上没有
        的消息，下次恢复时它凭空消失。

        幂等：同一条信封重复投递**不重复写盘**（否则 append-only 文件会膨胀，
        且恢复时的消息计数会翻倍）。要不要知道「这条是不是新的」，用 `has()`
        先问，或用 `record_new()`。
        """
        env = env_mod.parse_envelope(event, thread=self.thread)
        if self.has(env.event_id):
            return env
        if not self.path:
            raise SessionError("会话没有落盘路径，不能 record")
        _atomic_append(self.path, json.dumps({"schema": SCHEMA, "event": event},
                                             ensure_ascii=False,
                                             separators=(",", ":")))
        self._apply(env)
        return env

    def record_new(self, event: dict) -> env_mod.Envelope | None:
        """只在事件确实是新的时候落盘；已存在返回 None。"""
        env = env_mod.parse_envelope(event, thread=self.thread)
        if self.has(env.event_id):
            return None
        return self.record(event)

    def _apply(self, env: env_mod.Envelope) -> None:
        if env.thread != self.thread:
            raise SessionError("信封不属于本会话（%s ≠ %s）"
                               % (env.thread, self.thread))
        if self.has(env.event_id):
            return
        self.messages.append(env)
        self.messages.sort(key=lambda m: (m.created_at, m.seq, m.event_id))
        self._recompute_state()

    def _recompute_state(self) -> None:
        # 只看信封：progress 是过程汇报，不能让会话「变成有回复」。
        roots = [m for m in self.messages if m.type in env_mod.STARTS_THREAD]
        results = [m for m in self.messages if m.type == "result"]
        if any(m.status() == "error" for m in results):
            self.state = STATE_FAILED
        elif results and all(m.status() in ("ok", "partial") for m in results):
            self.state = STATE_DONE
        elif any(m.type == "reply" for m in self.messages) or results:
            self.state = STATE_ANSWERED
        else:
            self.state = STATE_OPEN

    # -- 查询 ---------------------------------------------------------------
    def root(self) -> env_mod.Envelope | None:
        for m in self.messages:
            if m.is_root:
                return m
        return None

    def latest(self) -> env_mod.Envelope | None:
        return self.messages[-1] if self.messages else None

    def progress_events(self) -> list[env_mod.Envelope]:
        """会话里的进度事件，按时间升序（过程汇报，不是信封）。"""
        return [m for m in self.messages if m.is_progress]

    def latest_progress(self) -> env_mod.Envelope | None:
        """最后一条进度事件；没有则 None。恢复时靠它回答「干到哪了」。"""
        events = self.progress_events()
        return events[-1] if events else None

    def progress_pct(self) -> int:
        """最后一条进度事件的百分比；没有进度事件返回 -1。

        取「最后一条」而不是最大值：agent 可能回退（发现做错了要重来），
        进度条该跟着它的真实自述走，不该被历史最高点卡住。
        """
        last = self.latest_progress()
        return last.pct() if last else -1

    def progress_for(self, parent_event_id: str) -> list[env_mod.Envelope]:
        """某条 delegate 下的所有进度事件（按时间升序）。"""
        return [m for m in self.messages
                if m.is_progress and m.reply_to == parent_event_id]

    def replies_to(self, event_id: str) -> list[env_mod.Envelope]:
        """所有指向该事件的后续消息（含 progress）。"""
        return [m for m in self.messages if m.reply_to == event_id]

    def answers_to(self, event_id: str) -> list[env_mod.Envelope]:
        """指向该事件的**回执**（reply / result）。

        与 `replies_to` 的区别很关键：progress 也带 `reply_to`，但它只是过程汇报，
        不能算「已经回过」。判断「谁还欠一条回复」必须用这个，不能用 replies_to，
        否则一条进度事件就会让 delegate 显示成已回复。
        """
        return [m for m in self.messages
                if m.reply_to == event_id and m.type in ("reply", "result")]

    def is_answered(self, event_id: str) -> bool:
        """该事件是否已收到回执（progress 不算）。"""
        return bool(self.answers_to(event_id))

    def next_seq(self) -> int:
        return max((m.seq for m in self.messages), default=0) + 1

    def last_event_id(self) -> str:
        last = self.latest()
        return last.event_id if last else ""

    def pending(self) -> list[dict]:
        """从盘上算出待办：谁欠谁。挂掉重启后靠它接着干。

        两类：
          * `awaiting`：我发的、期待回复的，还没有人回；
          * `owed`：别人发给我的、期待我回的，我还没回。
        """
        answered: set[str] = {m.reply_to for m in self.messages
                              if m.reply_to and m.type in ("reply", "result")}
        out: list[dict] = []
        for m in self.messages:
            if not m.expects or m.event_id in answered:
                continue
            if m.sender == self.role:
                out.append({
                    "direction": "awaiting",
                    "event_id": m.event_id,
                    "thread": m.thread,
                    "type": m.type,
                    "expects": m.expects,
                    "peer": m.to[0] if m.to else "",
                    "seq": m.seq,
                    "subject": m.subject,
                })
            elif m.addressed_to(self.role):
                out.append({
                    "direction": "owed",
                    "event_id": m.event_id,
                    "thread": m.thread,
                    "type": m.type,
                    "expects": m.expects,
                    "peer": m.sender,
                    "seq": m.seq,
                    "subject": m.subject,
                })
        return out

    def to_public_dict(self) -> dict:
        last = self.latest_progress()
        return {
            "schema": SCHEMA,
            "thread": self.thread,
            "role": self.role,
            "role_npub": keys.bech32_pubkey(self.role),
            "state": self.state,
            "count": len(self.messages),
            "progress": {
                "count": len(self.progress_events()),
                "pct": self.progress_pct(),
                "last": last.to_public_dict() if last else None,
            },
            "pending": self.pending(),
            "messages": [m.to_public_dict() for m in self.messages],
        }


def _role_pubkey(role: str) -> str:
    """`role` 接受 hex 公钥或私钥；统一转成公钥。"""
    raw = (role or "").strip()
    if not raw:
        raise SessionError("role 不能为空（给本地 agent 的公钥或私钥）")
    if keys.is_hex64(raw) and raw == raw.lower():
        # 64 位 hex 既可能是公钥也可能是私钥，无法从形状区分：
        # 由调用方保证传公钥；这里按公钥处理，私钥入口见 role_from_secret。
        return raw
    try:
        return keys.pubkey_from_secret(keys.decode_secret(raw))
    except keys.KeyError_ as exc:
        raise SessionError("role 不是合法公钥/私钥：%s" % exc) from exc


def role_from_secret(secret: str) -> str:
    """从私钥得到会话 role（公钥）。私钥绝不落盘。"""
    return keys.pubkey_from_secret(keys.decode_secret(secret))


class SessionStore:
    """一个目录下的多会话集合：列出、按 thread 取、恢复全部。"""

    def __init__(self, root: str, *, role: str):
        self.root = root
        self.role = _role_pubkey(role)

    def threads(self) -> list[str]:
        if not os.path.isdir(self.root):
            return []
        out = []
        for name in os.listdir(self.root):
            if not name.endswith(".jsonl") or name.startswith("."):
                continue
            stem = name[: -len(".jsonl")]
            if is_thread_id(stem):
                out.append(stem)
        return sorted(out)

    def load(self, thread: str) -> Session:
        return Session.load(self.root, thread, role=self.role)

    def load_all(self, *, skip_broken: bool = True) -> list[Session]:
        """恢复全部会话。`skip_broken=False` 时任一损坏即抛错。"""
        out: list[Session] = []
        for th in self.threads():
            try:
                out.append(self.load(th))
            except SessionError:
                if not skip_broken:
                    raise
        return out

    def resume(self) -> list[dict]:
        """断点续传入口：所有未结案会话的待办清单，按会话分组。"""
        out: list[dict] = []
        for sess in self.load_all():
            pend = sess.pending()
            if pend:
                out.append({
                    "thread": sess.thread,
                    "state": sess.state,
                    "pending": pend,
                })
        return out

    def iter_envelopes(self) -> Iterator[env_mod.Envelope]:
        for sess in self.load_all():
            for m in sess.messages:
                yield m
