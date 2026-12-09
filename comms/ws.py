# -*- coding: utf-8 -*-
"""comms.ws —— 最小 RFC6455 WebSocket 客户端（仅标准库）。

为什么不用 websockets：comms/ 要能整体搬走、不引第三方依赖，并且离线测试
只需要一个可注入的 transport。这里只实现 relay 用得到的文本帧子集：
握手、掩码、分片、ping/pong、close；不做压缩扩展（relay 不强求）。
"""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
from urllib.parse import urlsplit

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(RuntimeError):
    pass


def encode_client_frame(payload: bytes, opcode: int = 0x1,
                        mask_key: bytes | None = None) -> bytes:
    """客户端发往服务端：必须掩码。返回完整帧字节。"""
    if mask_key is None:
        mask_key = os.urandom(4)
    if len(mask_key) != 4:
        raise ValueError("mask_key 必须 4 字节")
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
    elif n <= 0xFFFF:
        header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return header + mask_key + masked


def apply_mask(payload: bytes, mask_key: bytes) -> bytes:
    return bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))


class WebSocket:
    def __init__(self, sock, leftover: bytes = b""):
        self._sock = sock
        self._buf = bytearray(leftover)
        self._frag = bytearray()
        self.closed = False

    # -- 建连 ---------------------------------------------------------------
    @classmethod
    def connect(cls, url: str, timeout: float = 20.0) -> "WebSocket":
        parts = urlsplit(url)
        if parts.scheme not in ("ws", "wss"):
            raise WebSocketError("只支持 ws:// 或 wss://：" + url)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        raw = socket.create_connection((host, port), timeout=timeout)
        if parts.scheme == "wss":
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        raw.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode()
        host_header = host if parts.port in (None, 80, 443) else f"{host}:{port}"
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        raw.sendall(req.encode())

        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = raw.recv(4096)
            if not chunk:
                raise WebSocketError("握手期间连接被关闭")
            head.extend(chunk)
            if len(head) > 65536:
                raise WebSocketError("握手响应头过大")
        header_blob, _, leftover = bytes(head).partition(b"\r\n\r\n")
        text = header_blob.decode("latin-1")
        status_line = text.split("\r\n", 1)[0]
        if " 101 " not in status_line:
            raise WebSocketError("握手失败：" + status_line)
        expected = base64.b64encode(
            hashlib.sha1((key + _GUID).encode()).digest()).decode()
        got = ""
        for line in text.split("\r\n")[1:]:
            if line.lower().startswith("sec-websocket-accept:"):
                got = line.split(":", 1)[1].strip()
        if got != expected:
            raise WebSocketError("Sec-WebSocket-Accept 校验失败")
        return cls(raw, leftover)

    # -- 收发 ---------------------------------------------------------------
    def _read_exact(self, n: int, timeout: float | None) -> bytes:
        if timeout is not None:
            self._sock.settimeout(timeout)
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise WebSocketError("连接已关闭")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str) -> None:
        self._sock.sendall(encode_client_frame(text.encode("utf-8"), 0x1))

    def _send_frame(self, payload: bytes, opcode: int) -> None:
        self._sock.sendall(encode_client_frame(payload, opcode))

    def recv_text(self, timeout: float = 30.0) -> str | None:
        """收一条完整文本消息；对端 close 返回 None。"""
        while True:
            b1, b2 = self._read_exact(2, timeout)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, timeout))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, timeout))[0]
            mask_key = self._read_exact(4, timeout) if masked else b""
            payload = self._read_exact(length, timeout) if length else b""
            if masked:
                payload = apply_mask(payload, mask_key)

            if opcode == 0x8:  # close
                try:
                    self._send_frame(payload[:2] or b"", 0x8)
                except OSError:
                    pass
                self.closed = True
                return None
            if opcode == 0x9:  # ping
                self._send_frame(payload, 0xA)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x1:  # text
                self._frag = bytearray(payload)
            elif opcode == 0x0:  # continuation
                self._frag.extend(payload)
            else:
                raise WebSocketError(f"不支持的 opcode={opcode}")
            if fin:
                data = bytes(self._frag)
                self._frag = bytearray()
                return data.decode("utf-8")

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._send_frame(b"", 0x8)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False
