# -*- coding: utf-8 -*-
"""comms.client —— relay 连接：NIP-42 认证、发布事件、REQ 查询。

只依赖标准库与 comms.ws。读操作默认不强制认证（demo 档匿名可读），
写操作前必须完成 NIP-42；relay 要求认证时 AUTH 失败会直接抛错。
"""

from __future__ import annotations

import json
import os
import secrets
import time
from typing import Iterable

from . import events, keys
from .ws import WebSocket, WebSocketError


class RelayError(RuntimeError):
    """relay 通信失败（连接/协议层）。"""


class AuthError(RelayError):
    """NIP-42 认证失败。"""


class PublishRejected(RelayError):
    """relay 以 OK=false 拒收事件。"""


class QueryClosed(RelayError):
    """relay 关闭订阅（CLOSED），例如不支持该过滤器。"""


class RelayClient:
    def __init__(self, url: str, *, secret: str = "",
                 relay_tag: str | None = None, timeout: float = 20.0,
                 transport=None):
        self.url = url.rstrip("/")
        self.secret = keys.decode_secret(secret) if secret else ""
        self.relay_tag = relay_tag or os.environ.get("HIVE_RELAY_URL") or self.url
        self.timeout = timeout
        # transport(url, timeout) -> ws 对象；测试可注入内存假 WS，生产用真 WS。
        self._transport = transport or (
            lambda u, t: WebSocket.connect(u, timeout=t))
        self.ws = None
        self.pubkey = keys.pubkey_from_secret(self.secret) if self.secret else ""

    # -- 连接与认证 ---------------------------------------------------------
    def connect(self, *, auth: bool = True) -> "RelayClient":
        if self.ws is None:
            try:
                self.ws = self._transport(self.url, self.timeout)
            except (OSError, WebSocketError) as exc:
                raise RelayError(f"连不上 relay {self.url}：{exc}") from exc
        if auth:
            if not self.secret:
                raise AuthError("写操作需要私钥（secret）")
            challenge = self._wait_challenge()
            if not challenge:
                # 有些 relay 只在收到 REQ 后才发 challenge。
                self._send(["REQ", "comms-probe", {"kinds": [events.KIND_AGENT_CARD],
                                                   "limit": 1}])
                challenge = self._wait_challenge()
            if not challenge:
                raise AuthError("relay 没有下发 AUTH challenge")
            self._auth(challenge)
        return self

    def _send(self, payload) -> None:
        if not self.ws:
            raise RelayError("连接未建立")
        self.ws.send_text(json.dumps(payload, ensure_ascii=False))

    def _recv(self, timeout: float | None = None):
        if not self.ws:
            raise RelayError("连接未建立")
        try:
            text = self.ws.recv_text(self.timeout if timeout is None else timeout)
        except (OSError, WebSocketError) as exc:
            raise RelayError(f"relay 连接中断：{exc}") from exc
        if text is None:
            raise RelayError("relay 关闭了连接")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise RelayError("relay 返回非 JSON 帧") from exc

    def _wait_challenge(self, seconds: float = 3.0) -> str:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if not self.ws:
                return ""
            try:
                msg = self._recv(timeout=max(0.1, deadline - time.time()))
            except RelayError:
                return ""
            if isinstance(msg, list) and msg and msg[0] == "AUTH" and len(msg) > 1:
                return str(msg[1])
        return ""

    def _auth(self, challenge: str) -> None:
        evt = {
            "kind": 22242,
            "created_at": int(time.time()),
            "tags": [["relay", self.relay_tag], ["challenge", challenge]],
            "content": "",
            "pubkey": "",
        }
        events.sign_event(self.secret, evt)
        self._send(["AUTH", evt])
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            msg = self._recv(timeout=max(0.1, deadline - time.time()))
            if isinstance(msg, list) and msg and msg[0] == "OK" and len(msg) > 1 \
                    and msg[1] == evt["id"]:
                if len(msg) > 2 and msg[2]:
                    return
                reason = msg[3] if len(msg) > 3 else "auth rejected"
                raise AuthError("NIP-42 认证被拒：" + str(reason))
            if isinstance(msg, list) and msg and msg[0] == "NOTICE":
                raise AuthError("NIP-42 认证被拒：" + " ".join(str(x) for x in msg[1:]))
        raise AuthError("等待 AUTH 回执超时")

    # -- 事件 ---------------------------------------------------------------
    def publish(self, event: dict) -> None:
        """发布签名事件；relay 拒收时抛 PublishRejected（带 reason）。"""
        if not events.verify_event(event):
            raise PublishRejected("本地验签失败，事件未发出")
        self._send(["EVENT", event])
        deadline = time.time() + self.timeout
        notices: list[str] = []
        while time.time() < deadline:
            msg = self._recv(timeout=max(0.1, deadline - time.time()))
            if not isinstance(msg, list) or not msg:
                continue
            if msg[0] == "OK" and len(msg) > 1 and msg[1] == event["id"]:
                if len(msg) > 2 and msg[2]:
                    return
                reason = msg[3] if len(msg) > 3 else "publish rejected"
                raise PublishRejected(str(reason))
            if msg[0] == "NOTICE":
                notices.append(" ".join(str(x) for x in msg[1:]))
        hint = f"（relay NOTICE：{notices[-1]}）" if notices else ""
        raise RelayError("等待发布回执超时" + hint)

    def query(self, filters: Iterable[dict], *, timeout: float | None = None) -> list[dict]:
        """REQ 查询，返回 EVENT 列表直到 EOSE。relay CLOSED 时抛 QueryClosed。"""
        subid = "c" + secrets.token_hex(6)
        flt = list(filters)
        self._send(["REQ", subid, *flt])
        out: list[dict] = []
        deadline = time.time() + (self.timeout if timeout is None else timeout)
        try:
            while time.time() < deadline:
                msg = self._recv(timeout=max(0.1, deadline - time.time()))
                if not isinstance(msg, list) or not msg:
                    continue
                if msg[0] == "EVENT" and len(msg) > 2 and msg[1] == subid:
                    if isinstance(msg[2], dict):
                        out.append(msg[2])
                elif msg[0] == "EOSE" and len(msg) > 1 and msg[1] == subid:
                    return out
                elif msg[0] == "CLOSED" and len(msg) > 1 and msg[1] == subid:
                    reason = msg[2] if len(msg) > 2 else "closed"
                    raise QueryClosed(str(reason))
                elif msg[0] == "NOTICE":
                    # 2026-12-11 实测：本 relay 对未认证/越权订阅回 NOTICE 而不是 CLOSED：
                    #   ["NOTICE","auth-required: authenticate before subscribing"]
                    #   ["NOTICE","restricted: p-gated events require #p matching your pubkey"]
                    # 若不当终止，调用方会一直等到 EOSE 超时（默认 20s），把「明确拒绝」
                    # 误报成「查询超时」。这里只对「拒绝类」NOTICE 终止，其它广播照旧忽略。
                    text = " ".join(str(x) for x in msg[1:])
                    low = text.lower()
                    if "auth-required" in low or "restricted:" in low:
                        raise QueryClosed(text)
            raise RelayError("查询等待 EOSE 超时")
        finally:
            try:
                self._send(["CLOSE", subid])
            except RelayError:
                pass

    def close(self) -> None:
        if self.ws:
            self.ws.close()
            self.ws = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
