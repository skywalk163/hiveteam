# -*- coding: utf-8 -*-
"""T-0749：relay 只读护栏（scripts/relay_guard.py）的可复验测试。

两层：
  * 纯函数层：帧编解码、环境变量解析；
  * 端到端层：起一个**最小假 relay**（标准库 socket，不依赖 websockets），
    让真 guard 夹在中间，验证四条上限真的生效：
      连接数超限 → 503；REQ 的 limit 被夹到上限；单连接订阅数超限 → CLOSED；
      单次查询事件超限 → 截断 + 对 relay 发 CLOSE；关掉护栏 → 一条都不拦。

不连真 relay、不占固定端口、不写文件，CI/离线可跑。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import relay_guard as rg  # noqa: E402

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# --------------------------------------------------------------------------
# 假 relay：只实现 guard 会转发的几条消息
# --------------------------------------------------------------------------
class FakeRelay:
    """收到 REQ 就按 filters 里的 limit 回事件；honor_limit=False 时无视 limit。"""

    def __init__(self, events_available=10, honor_limit=True, reply=True):
        self.events_available = events_available
        self.honor_limit = honor_limit
        self.reply = reply          # False = 只记账不回 EOSE（订阅保持活跃，便于测上限）
        self.filters = []          # 每次 REQ 收到的 filter 列表
        self.closed_subs = []      # 收到的 CLOSE sub id
        self.lock = threading.Lock()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            key = ""
            for line in head.decode("latin-1").split("\r\n")[1:]:
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + _GUID).encode()).digest()).decode()
            conn.sendall(
                ("HTTP/1.1 101 Switching Protocols\r\n"
                 "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                 "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            reader = rg.FrameReader(conn)
            asm = rg.MessageAssembler()
            while True:
                fin, opcode, payload = reader.read_frame()
                if opcode == 0x8:
                    return
                if opcode in (0x9, 0xA):
                    continue
                data = asm.feed(fin, opcode, payload)
                if data is None:
                    continue
                if not self._on_message(conn, json.loads(data.decode())):
                    return
        except (OSError, ConnectionError, ValueError):
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _on_message(self, conn, msg):
        if not isinstance(msg, list) or not msg:
            return True
        if msg[0] == "REQ":
            sub = str(msg[1])
            filters = msg[2:]
            with self.lock:
                self.filters.append(filters)
            if not self.reply:
                return True
            want = None
            if filters and isinstance(filters[0], dict):
                want = filters[0].get("limit")
            n = self.events_available
            if self.honor_limit and isinstance(want, int):
                n = min(n, want)
            for i in range(n):
                conn.sendall(rg.encode_frame(json.dumps(
                    ["EVENT", sub, {"id": str(i)}]).encode()))
            conn.sendall(rg.encode_frame(json.dumps(["EOSE", sub]).encode()))
            return True
        if msg[0] == "CLOSE" and len(msg) > 1:
            with self.lock:
                self.closed_subs.append(str(msg[1]))
            return True
        return True


# --------------------------------------------------------------------------
# 最小 WS 客户端（对 guard 说话，必须掩码）
# --------------------------------------------------------------------------
class HandshakeError(RuntimeError):
    def __init__(self, status, head):
        super().__init__("握手失败：%s" % status)
        self.status = status
        self.head = head


class Client:
    def __init__(self, port, timeout=8.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET / HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % key
        )
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise HandshakeError(0, head)
            head += chunk
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status:
            raise HandshakeError(status, head)
        _, _, leftover = head.partition(b"\r\n\r\n")
        self.reader = rg.FrameReader(self.sock, leftover)
        self.asm = rg.MessageAssembler()

    def send(self, obj):
        self.sock.sendall(rg.encode_frame(json.dumps(obj).encode(), mask=True))

    def recv(self, timeout=6.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.sock.settimeout(max(0.1, deadline - time.time()))
            fin, opcode, payload = self.reader.read_frame()
            if opcode == 0x8:
                raise ConnectionError("closed")
            if opcode in (0x9, 0xA):
                continue
            data = self.asm.feed(fin, opcode, payload)
            if data is None:
                continue
            return json.loads(data.decode())

    def close(self):
        try:
            self.sock.sendall(rg.encode_frame(b"", 0x8, mask=True))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------
class GuardFixture:
    def __init__(self, **cfg_kwargs):
        self.relay = FakeRelay(
            events_available=cfg_kwargs.pop("events_available", 10),
            honor_limit=cfg_kwargs.pop("honor_limit", True),
            reply=cfg_kwargs.pop("reply", True)).start()
        cfg = rg.GuardConfig(listen="127.0.0.1:0",
                             upstream="127.0.0.1:%d" % self.relay.port,
                             stats_interval=0,
                             **cfg_kwargs)
        self.guard = rg.GuardServer(cfg)
        self.port = self.guard.bind()
        threading.Thread(target=self.guard.serve_forever, daemon=True).start()
        time.sleep(0.05)

    def stop(self):
        self.guard.stop()
        self.relay.stop()


@pytest.fixture
def guard_factory():
    made = []

    def _make(**kwargs):
        fx = GuardFixture(**kwargs)
        made.append(fx)
        return fx

    yield _make
    for fx in made:
        fx.stop()


# --------------------------------------------------------------------------
# 纯函数层
# --------------------------------------------------------------------------
def test_frame_codec_roundtrip_masked():
    a, b = socket.socketpair()
    try:
        payload = b'["REQ","sub",{"limit":3}]'
        a.sendall(rg.encode_frame(payload, mask=True))
        reader = rg.FrameReader(b)
        fin, opcode, got = reader.read_frame()
        assert fin and opcode == 0x1
        assert got == payload
    finally:
        a.close()
        b.close()


def test_config_from_env_defaults_and_override():
    cfg = rg.GuardConfig.from_env({})
    assert cfg.enabled is True
    assert cfg.max_conns == 200
    assert cfg.max_subs == 8
    assert cfg.max_events == 500

    cfg = rg.GuardConfig.from_env({
        "GUARD_ENABLED": "0",
        "GUARD_MAX_CONNS": "7",
        "GUARD_MAX_SUBS": "2",
        "GUARD_MAX_EVENTS": "50",
    })
    assert cfg.enabled is False
    assert cfg.max_conns == 7
    assert cfg.max_subs == 2
    assert cfg.max_events == 50


# --------------------------------------------------------------------------
# 端到端层
# --------------------------------------------------------------------------
def test_conn_cap_returns_503(guard_factory):
    fx = guard_factory(max_conns=2)
    c1 = Client(fx.port)
    c2 = Client(fx.port)
    try:
        with pytest.raises(HandshakeError) as err:
            Client(fx.port)
        assert "503" in err.value.status
        assert b"too_many_connections" in err.value.head
    finally:
        c1.close()
        c2.close()


def test_limit_is_clamped(guard_factory):
    fx = guard_factory(max_events=3)
    c = Client(fx.port)
    try:
        c.send(["REQ", "s1", {"kinds": [1], "limit": 9999}])
        while True:
            msg = c.recv()
            if msg[0] == "EOSE":
                break
        assert fx.relay.filters[0][0]["limit"] == 3
    finally:
        c.close()


def test_missing_limit_is_clamped(guard_factory):
    fx = guard_factory(max_events=4)
    c = Client(fx.port)
    try:
        c.send(["REQ", "s1", {"kinds": [1]}])
        while True:
            msg = c.recv()
            if msg[0] == "EOSE":
                break
        assert fx.relay.filters[0][0]["limit"] == 4
    finally:
        c.close()


def test_per_conn_sub_cap(guard_factory):
    # reply=False：假 relay 不回 EOSE，订阅保持活跃，上限判定才是确定的。
    fx = guard_factory(max_subs=2, reply=False)
    c = Client(fx.port)
    try:
        c.send(["REQ", "a", {"kinds": [1], "limit": 1}])
        c.send(["REQ", "b", {"kinds": [1], "limit": 1}])
        c.send(["REQ", "c", {"kinds": [1], "limit": 1}])
        msg = c.recv()
        assert msg[0] == "CLOSED" and msg[1] == "c"
        assert len(fx.relay.filters) == 2  # 第三个没被转发
    finally:
        c.close()


def test_query_event_cap_truncates_and_closes(guard_factory):
    # 假 relay 无视 limit，一次灌 10 条；guard 上限 3 → 只放 3 条，然后 CLOSED。
    fx = guard_factory(max_events=3, events_available=10, honor_limit=False)
    c = Client(fx.port)
    try:
        c.send(["REQ", "s1", {"kinds": [1]}])
        events = 0
        closed = None
        deadline = time.time() + 6
        while time.time() < deadline:
            msg = c.recv()
            if msg[0] == "EVENT":
                events += 1
            elif msg[0] == "CLOSED":
                closed = msg
                break
        assert events == 3
        assert closed and closed[1] == "s1"
        # 超限后 guard 还要通知 relay 停发
        deadline = time.time() + 3
        while time.time() < deadline and not fx.relay.closed_subs:
            time.sleep(0.05)
        assert fx.relay.closed_subs == ["s1"]
    finally:
        c.close()


def test_disabled_is_passthrough(guard_factory):
    fx = guard_factory(enabled=False, max_conns=1, max_events=3)
    c1 = Client(fx.port)
    c2 = Client(fx.port)   # 关掉护栏后不再按 1 条连接拦
    try:
        c1.send(["REQ", "s1", {"kinds": [1], "limit": 9999}])
        while True:
            msg = c1.recv()
            if msg[0] == "EOSE":
                break
        assert fx.relay.filters[0][0]["limit"] == 9999
    finally:
        c1.close()
        c2.close()


def test_guard_stats_endpoint(guard_factory):
    import urllib.request
    fx = guard_factory(max_conns=5)
    with urllib.request.urlopen("http://127.0.0.1:%d/_guard/stats" % fx.port,
                                timeout=5) as resp:
        payload = json.loads(resp.read().decode())
    assert payload["ok"] is True
    assert payload["config"]["max_conns"] == 5
    assert "conns_active" in payload["stats"]
