# -*- coding: utf-8 -*-
"""T-0744 传输层：WS 掩码/帧、NIP-42 认证、发布与查询回执（全部离线）。

跑法：python -m pytest -q tests/test_comms_transport.py
"""

from __future__ import annotations

import json
import socket
import struct
import threading

import pytest

from comms import events
from comms.client import AuthError, PublishRejected, RelayClient, RelayError
from comms.ws import WebSocket, apply_mask, encode_client_frame

SK = "11" * 32
RELAY = "wss://relay.example"


# --------------------------------------------------------------------------- #
# 帧编码
# --------------------------------------------------------------------------- #
def test_client_frame_is_masked_and_roundtrips():
    payload = b'["REQ","x",{"kinds":[30078]}]'
    key = b"\x01\x02\x03\x04"
    frame = encode_client_frame(payload, 0x1, mask_key=key)
    assert frame[0] == 0x81
    assert frame[1] == 0x80 | len(payload)
    assert frame[2:6] == key
    assert apply_mask(frame[6:], key) == payload


def test_client_frame_uses_extended_length():
    payload = b"x" * 300
    frame = encode_client_frame(payload, 0x1, mask_key=b"\x00\x00\x00\x00")
    assert frame[1] == 0x80 | 126
    assert struct.unpack("!H", frame[2:4])[0] == 300
    assert frame[4:8] == b"\x00\x00\x00\x00"
    assert frame[8:] == payload  # key 全 0，掩码等于原文


# --------------------------------------------------------------------------- #
# 与本地 socket 对打：服务端帧不带掩码
# --------------------------------------------------------------------------- #
def _read_client_frame(sock):
    b1, b2 = sock.recv(2)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", sock.recv(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", sock.recv(8))[0]
    key = sock.recv(4)
    body = b""
    while len(body) < length:
        body += sock.recv(length - len(body))
    return b1 & 0x0F, apply_mask(body, key)


def _server_text_frame(text: str) -> bytes:
    data = text.encode()
    return struct.pack("!BB", 0x81, len(data)) + data


def test_recv_text_over_socketpair():
    left, right = socket.socketpair()
    ws = WebSocket(left)
    try:
        _, payload = None, None
        threading.Thread(
            target=lambda: right.sendall(_server_text_frame('["NOTICE","hi"]')),
            daemon=True).start()
        assert ws.recv_text(timeout=5) == '["NOTICE","hi"]'

        # 客户端发文本帧，服务端能按掩码解回
        threading.Thread(target=lambda: None, daemon=True).start()
        ws.send_text('["EVENT",{}]')
        opcode, body = _read_client_frame(right)
        assert opcode == 0x1
        assert json.loads(body) == ["EVENT", {}]
    finally:
        ws.close()
        right.close()


def test_ping_is_answered_with_pong():
    left, right = socket.socketpair()
    ws = WebSocket(left)
    try:
        right.sendall(struct.pack("!BB", 0x89, 0))       # ping
        right.sendall(_server_text_frame("pong-then-text"))  # text
        assert ws.recv_text(timeout=5) == "pong-then-text"
        opcode, body = _read_client_frame(right)
        assert opcode == 0xA and body == b""
    finally:
        ws.close()
        right.close()


# --------------------------------------------------------------------------- #
# NIP-42 / publish / query（假 WS，不联网）
# --------------------------------------------------------------------------- #
class ScriptedWS:
    """按脚本回应：第一次给 AUTH challenge，之后按最近一次请求给 OK。"""

    def __init__(self, *, reject_publish: str = "", query_events=None):
        self.sent: list[list] = []
        self.reject_publish = reject_publish
        self.query_events = query_events or []
        self.closed = False
        self._queue: list[str] = []

    def send_text(self, text: str) -> None:
        msg = json.loads(text)
        self.sent.append(msg)
        if msg[0] == "AUTH":
            self._queue.append(json.dumps(["OK", msg[1]["id"], True, ""]))
        elif msg[0] == "EVENT":
            if self.reject_publish:
                self._queue.append(json.dumps(
                    ["OK", msg[1]["id"], False, self.reject_publish]))
            else:
                self._queue.append(json.dumps(["OK", msg[1]["id"], True, ""]))
        elif msg[0] == "REQ":
            subid = msg[1]
            for evt in self.query_events:
                self._queue.append(json.dumps(["EVENT", subid, evt]))
            self._queue.append(json.dumps(["EOSE", subid]))

    def recv_text(self, timeout=None):
        if self._queue:
            return self._queue.pop(0)
        return json.dumps(["AUTH", "challenge-1"])

    def close(self):
        self.closed = True


def _client(ws, *, secret=SK):
    return RelayClient(RELAY, secret=secret, transport=lambda u, t: ws)


def test_nip42_auth_uses_configured_relay_tag():
    client = _client(ScriptedWS())
    client.connect(auth=True)
    auth = [m for m in client.ws.sent if m[0] == "AUTH"][0][1]
    assert auth["kind"] == 22242
    assert ["relay", RELAY] in auth["tags"]
    assert ["challenge", "challenge-1"] in auth["tags"]
    assert auth["pubkey"] == events.sign_event(SK, {"kind": 1, "created_at": 0,
                                                    "tags": [], "content": ""})["pubkey"]


def test_auth_rejection_raises():
    class RejectWS(ScriptedWS):
        def recv_text(self, timeout=None):
            if self.sent and self.sent[-1][0] == "AUTH":
                return json.dumps(["OK", self.sent[-1][1]["id"], False, "restricted"])
            return json.dumps(["AUTH", "c"])

    client = _client(RejectWS())
    with pytest.raises(AuthError):
        client.connect(auth=True)


def test_publish_rejected_carries_reason():
    client = _client(ScriptedWS(reject_publish="restricted: unknown event kind"))
    client.connect(auth=True)
    evt = events.build_card_event(secret=SK, capabilities=["code"])
    with pytest.raises(PublishRejected) as exc:
        client.publish(evt)
    assert "unknown event kind" in str(exc.value)


def test_query_collects_until_eose():
    evt = events.build_card_event(secret=SK, capabilities=["code"])
    client = _client(ScriptedWS(query_events=[evt]))
    client.connect(auth=False)
    got = client.query([{"kinds": [30078], "limit": 10}])
    assert got == [evt]
    assert client.ws.sent[-1][0] == "CLOSE"


def test_publish_requires_valid_signature_local_first():
    client = _client(ScriptedWS())
    client.connect(auth=True)
    evt = events.build_card_event(secret=SK, capabilities=["code"])
    evt["content"] = evt["content"].replace("code", "evil")
    with pytest.raises(PublishRejected):
        client.publish(evt)
    # 本地验签失败时不应把坏事件发出去
    assert not [m for m in client.ws.sent if m[0] == "EVENT"]


def test_read_without_secret_cannot_auth():
    client = _client(ScriptedWS(), secret="")
    with pytest.raises(AuthError):
        client.connect(auth=True)
