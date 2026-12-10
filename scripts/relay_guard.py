#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""relay_guard —— 只读资源护栏（连接数 / 订阅数 / 单次查询事件上限）。

背景（T-0749 / 设计 v0 §5）：
    只读同样会吃 CPU/内存。爬虫只要开很多连接、每个连接发一个不限 limit 的
    REQ，就能把 relay 的历史全量拉一遍。Buzz relay 0.3.0 **没有任何限流配置项**
    （设计 v0 §2 实测：`.env` 里没有 RATE/LIMIT 开关），所以只能在 relay 前面
    加一层自己的 WS 代理，先把「连接 / 订阅 / 单次查询」三个上限兜住；
    per-key 分级限流（信任分）留阶段 ③。

它做什么（只做这四件事，不改协议语义）：
    1. 连接上限：超过 GUARD_MAX_CONNS 的握手直接回 503（带 Retry-After），
       不落到 relay —— 这样 relay 的 fd / 内存不会被无限连接吃掉。
    2. 单连接订阅上限：一个连接里同时活着的 REQ 超过 GUARD_MAX_SUBS 时，
       只给这个 sub 回 CLOSED，不转发给 relay。
    3. 全局订阅上限：所有连接的活跃订阅总数超过 GUARD_MAX_SUBS_TOTAL 时同上。
    4. 单次查询事件上限：REQ 过滤器里 `limit` 缺失或大于 GUARD_MAX_EVENTS 时，
       改写成 GUARD_MAX_EVENTS 再转发；并且按订阅计数，relay 回的事件一旦超过
       该上限就主动 CLOSE（对客户端回 CLOSED，对 relay 发 CLOSE），避免一条
       REQ 把整段历史灌进内存。

它**不做什么**：
    * 不做 per-key 限流（relay 0.3.0 没有可用钩子，留阶段 ③）；
    * 不动签名/认证：AUTH、EVENT、EVENT 回执原样透传，guard 不持有任何密钥；
    * 不做内容过滤（内容治理走 NIP-56 + 人工，见设计 v0 §3.4）。

回滚：GUARD_ENABLED=0 时退化成纯透传代理（一条环境变量回到现状）；
更彻底的回滚是把 Caddy 的 upstream 改回 relay:3000（见 deploy/limits.md）。

用法：
    python3 scripts/relay_guard.py --listen 0.0.0.0:3100 --upstream relay:3000
    GUARD_MAX_CONNS=200 GUARD_MAX_SUBS=8 GUARD_MAX_EVENTS=500 \\
        python3 scripts/relay_guard.py

只依赖标准库（和 comms/ws.py 同一套最小 RFC6455 子集），离线可测。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import threading
import time

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
class GuardConfig:
    """护栏参数。全部走环境变量，方便 compose 层一条条改/回滚。"""

    def __init__(self, *, enabled=True, max_conns=200, max_subs=8,
                 max_subs_total=800, max_events=500, max_filters=10,
                 stats_interval=15.0, upstream="relay:3000",
                 listen="0.0.0.0:3100"):
        self.enabled = bool(enabled)
        self.max_conns = int(max_conns)
        self.max_subs = int(max_subs)
        self.max_subscriptions_total = int(max_subs_total)
        self.max_events = int(max_events)
        self.max_filters = int(max_filters)
        self.stats_interval = float(stats_interval)
        self.upstream = upstream
        self.listen = listen

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env

        def _int(name, default):
            raw = str(env.get(name, "") or "").strip()
            if not raw:
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        def _flag(name, default):
            raw = str(env.get(name, "") or "").strip().lower()
            if not raw:
                return default
            return raw not in ("0", "false", "no", "off")

        return cls(
            enabled=_flag("GUARD_ENABLED", True),
            max_conns=_int("GUARD_MAX_CONNS", 200),
            max_subs=_int("GUARD_MAX_SUBS", 8),
            max_subs_total=_int("GUARD_MAX_SUBS_TOTAL", 800),
            max_events=_int("GUARD_MAX_EVENTS", 500),
            max_filters=_int("GUARD_MAX_FILTERS", 10),
            stats_interval=float(_int("GUARD_STATS_INTERVAL", 15)),
            upstream=str(env.get("GUARD_UPSTREAM", "relay:3000") or "relay:3000"),
            listen=str(env.get("GUARD_LISTEN", "0.0.0.0:3100") or "0.0.0.0:3100"),
        )

    def as_dict(self):
        return {
            "enabled": self.enabled,
            "max_conns": self.max_conns,
            "max_subs": self.max_subs,
            "max_subs_total": self.max_subscriptions_total,
            "max_events": self.max_events,
            "max_filters": self.max_filters,
        }


# --------------------------------------------------------------------------
# 最小 RFC6455 帧编解码（服务端方向）
# --------------------------------------------------------------------------
def encode_frame(payload: bytes, opcode: int = 0x1, mask: bool = False,
                 mask_key: bytes | None = None) -> bytes:
    """服务端发客户端：不掩码；测试里给 guard 当客户端时可用 mask=True。"""
    n = len(payload)
    first = 0x80 | (opcode & 0x0F)
    mask_bit = 0x80 if mask else 0x00
    if n < 126:
        header = struct.pack("!BB", first, mask_bit | n)
    elif n <= 0xFFFF:
        header = struct.pack("!BBH", first, mask_bit | 126, n)
    else:
        header = struct.pack("!BBQ", first, mask_bit | 127, n)
    if not mask:
        return header + payload
    key = mask_key or os.urandom(4)
    masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return header + key + masked


class FrameReader:
    """带缓冲的帧读取器：一条连接一个。"""

    def __init__(self, sock: socket.socket, initial: bytes = b""):
        self.sock = sock
        self.buf = bytearray(initial)

    def _read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("连接已关闭")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read_frame(self):
        """返回 (fin, opcode, payload)；对端关闭时抛 ConnectionError。"""
        b1, b2 = self._read_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        key = self._read_exact(4) if masked else b""
        payload = self._read_exact(length) if length else b""
        if masked:
            payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload


class MessageAssembler:
    """把分片帧拼成完整文本消息；返回 None 表示还在攒。"""

    def __init__(self):
        self._frag = bytearray()
        self._opcode = None

    def feed(self, fin, opcode, payload):
        if opcode in (0x1, 0x2):
            self._frag = bytearray(payload)
            self._opcode = opcode
        elif opcode == 0x0:
            if self._opcode is None:
                return None
            self._frag.extend(payload)
        else:
            return None
        if not fin:
            return None
        data = bytes(self._frag)
        self._frag = bytearray()
        self._opcode = None
        return data


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------
class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.conns_active = 0
        self.conns_total = 0
        self.rejected_conns = 0
        self.subs_active = 0
        self.rejected_subs = 0
        self.events_dropped = 0
        self.filters_clamped = 0

    def bump(self, name, delta=1):
        with self.lock:
            setattr(self, name, getattr(self, name) + delta)

    def snapshot(self):
        with self.lock:
            return {
                "conns_active": self.conns_active,
                "conns_total": self.conns_total,
                "rejected_conns": self.rejected_conns,
                "subs_active": self.subs_active,
                "rejected_subs": self.rejected_subs,
                "events_dropped": self.events_dropped,
                "filters_clamped": self.filters_clamped,
            }


# --------------------------------------------------------------------------
# 单个连接
# --------------------------------------------------------------------------
class _Conn:
    def __init__(self, client: socket.socket, upstream: socket.socket,
                 cfg: GuardConfig, stats: Stats):
        self.client = client
        self.upstream = upstream
        self.cfg = cfg
        self.stats = stats
        self.client_reader = FrameReader(client)
        self.upstream_reader = FrameReader(upstream)
        self.subs: dict[str, int] = {}       # sub_id -> 已转发事件数
        self.lock = threading.Lock()
        self.closed = threading.Event()

    # -- 发帧 --------------------------------------------------------------
    def send_client(self, payload, opcode=0x1):
        try:
            self.client.sendall(encode_frame(payload, opcode))
        except OSError:
            self.closed.set()

    def send_upstream(self, payload, opcode=0x1):
        # guard 对 relay 是**客户端**：按 RFC6455 必须掩码，否则 strict 实现
        # （axum/tungstenite）会直接以 protocol error 断开。
        try:
            self.upstream.sendall(encode_frame(payload, opcode, mask=True))
        except OSError:
            self.closed.set()

    def send_client_json(self, obj):
        self.send_client(json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def send_upstream_json(self, obj):
        self.send_upstream(json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    # -- 客户端 → relay ----------------------------------------------------
    def pump_client(self):
        asm = MessageAssembler()
        try:
            while not self.closed.is_set():
                fin, opcode, payload = self.client_reader.read_frame()
                if opcode == 0x8:
                    self.send_upstream(payload, 0x8)
                    break
                if opcode == 0x9:
                    self.send_client(payload, 0xA)
                    continue
                if opcode == 0xA:
                    continue
                data = asm.feed(fin, opcode, payload)
                if data is None:
                    continue
                if not self.handle_client_message(data):
                    continue
        except (OSError, ConnectionError):
            pass
        finally:
            self.closed.set()

    def handle_client_message(self, data: bytes) -> bool:
        """返回 False 表示这条消息被 guard 吞掉（不回 relay）。"""
        if not self.cfg.enabled:
            self.send_upstream(data)
            return True
        try:
            msg = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_upstream(data)       # 看不懂就原样透传，别替 relay 决策
            return True
        if not isinstance(msg, list) or not msg:
            self.send_upstream(data)
            return True

        verb = msg[0]
        if verb == "REQ":
            return self._on_req(msg)
        if verb == "CLOSE" and len(msg) > 1:
            self._drop_sub(str(msg[1]))
        self.send_upstream(data)
        return True

    def _on_req(self, msg) -> bool:
        sub_id = str(msg[1]) if len(msg) > 1 else ""
        filters = msg[2:]
        if len(filters) > self.cfg.max_filters:
            self.stats.bump("rejected_subs")
            self.send_client_json(["CLOSED", sub_id,
                                   "guard: too many filters (max %d)"
                                   % self.cfg.max_filters])
            return False
        with self.lock:
            if sub_id in self.subs:
                # 重复 sub id：relay 语义是覆盖，guard 这边按替换算
                self.stats.bump("subs_active", -1)
                del self.subs[sub_id]
            if len(self.subs) >= self.cfg.max_subs:
                over = True
            elif self.stats.snapshot()["subs_active"] >= self.cfg.max_subscriptions_total:
                over = True
            else:
                over = False
            if over:
                self.stats.bump("rejected_subs")
                self.send_client_json(["CLOSED", sub_id,
                                       "guard: too many subscriptions (max %d/conn, %d total)"
                                       % (self.cfg.max_subs,
                                          self.cfg.max_subscriptions_total)])
                return False
            self.subs[sub_id] = 0
            self.stats.bump("subs_active")

        clamped = []
        for flt in filters:
            if isinstance(flt, dict):
                flt = dict(flt)
                limit = flt.get("limit")
                if not isinstance(limit, int) or limit > self.cfg.max_events:
                    flt["limit"] = self.cfg.max_events
                    self.stats.bump("filters_clamped")
                clamped.append(flt)
            else:
                clamped.append(flt)
        self.send_upstream_json(["REQ", sub_id, *clamped])
        return True

    def _drop_sub(self, sub_id):
        with self.lock:
            if sub_id in self.subs:
                del self.subs[sub_id]
                self.stats.bump("subs_active", -1)

    # -- relay → 客户端 ----------------------------------------------------
    def pump_upstream(self):
        asm = MessageAssembler()
        try:
            while not self.closed.is_set():
                fin, opcode, payload = self.upstream_reader.read_frame()
                if opcode == 0x8:
                    self.send_client(payload, 0x8)
                    break
                if opcode == 0x9:
                    self.send_upstream(payload, 0xA)
                    continue
                if opcode == 0xA:
                    continue
                data = asm.feed(fin, opcode, payload)
                if data is None:
                    continue
                self.handle_relay_message(data)
        except (OSError, ConnectionError):
            pass
        finally:
            self.closed.set()

    def handle_relay_message(self, data: bytes):
        if not self.cfg.enabled:
            self.send_client(data)
            return
        try:
            msg = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_client(data)
            return
        if not isinstance(msg, list) or not msg:
            self.send_client(data)
            return

        verb = msg[0]
        if verb == "EVENT" and len(msg) > 2:
            sub_id = str(msg[1])
            with self.lock:
                if sub_id in self.subs:
                    self.subs[sub_id] += 1
                    over = self.subs[sub_id] > self.cfg.max_events
                else:
                    over = False
            if over:
                self.stats.bump("events_dropped")
                self.send_client_json(["CLOSED", sub_id,
                                       "guard: query event cap reached (%d)"
                                       % self.cfg.max_events])
                self.send_upstream_json(["CLOSE", sub_id])
                self._drop_sub(sub_id)
                return
        elif verb == "EOSE" and len(msg) > 1:
            self._drop_sub(str(msg[1]))
        elif verb == "CLOSED" and len(msg) > 1:
            self._drop_sub(str(msg[1]))
        self.send_client(data)

    def run(self):
        t = threading.Thread(target=self.pump_client, daemon=True)
        t.start()
        self.pump_upstream()
        t.join(timeout=2.0)
        for sock in (self.client, self.upstream):
            try:
                sock.close()
            except OSError:
                pass


# --------------------------------------------------------------------------
# 服务端
# --------------------------------------------------------------------------
def _read_http_head(sock: socket.socket, limit=65536) -> bytes:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("握手期间连接被关闭")
        buf.extend(chunk)
        if len(buf) > limit:
            raise ConnectionError("握手请求头过大")
    return bytes(buf)


def _header_value(head: bytes, name: str) -> str:
    text = head.decode("latin-1")
    for line in text.split("\r\n")[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        if k.strip().lower() == name.lower():
            return v.strip()
    return ""


class GuardServer:
    """监听 WS，按 GuardConfig 限流后转发到 upstream。"""

    def __init__(self, cfg: GuardConfig):
        self.cfg = cfg
        self.stats = Stats()
        self._sock = None
        self._stop = threading.Event()
        self.bound_port = None

    # -- 生命周期 ----------------------------------------------------------
    def bind(self):
        host, port = self.cfg.listen.rsplit(":", 1)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, int(port)))
        srv.listen(128)
        self._sock = srv
        self.bound_port = srv.getsockname()[1]
        return self.bound_port

    def serve_forever(self):
        if self._sock is None:
            self.bind()
        if self.cfg.stats_interval > 0:
            threading.Thread(target=self._stats_loop, daemon=True).start()
        sys.stderr.write("[relay-guard] listening on %s -> %s %s\n"
                         % (self.cfg.listen, self.cfg.upstream,
                            json.dumps(self.cfg.as_dict(), ensure_ascii=False)))
        sys.stderr.flush()
        while not self._stop.is_set():
            try:
                client, addr = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client, addr),
                             daemon=True).start()

    def stop(self):
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass

    def _stats_loop(self):
        while not self._stop.wait(self.cfg.stats_interval):
            line = {"ts": int(time.time()), "kind": "guard_stats"}
            line.update(self.stats.snapshot())
            sys.stderr.write(json.dumps(line, ensure_ascii=False) + "\n")
            sys.stderr.flush()

    # -- 每连接 ------------------------------------------------------------
    def _handle(self, client, addr):
        try:
            head = _read_http_head(client)
        except (OSError, ConnectionError):
            try:
                client.close()
            except OSError:
                pass
            return

        # 非 Upgrade 的普通请求：只提供 /_guard/stats 用于运维观测
        if _header_value(head, "Upgrade").lower() != "websocket":
            self._handle_plain_http(client, head)
            return

        if not self.cfg.enabled:
            self._proxy(client, head)
            return

        with self.stats.lock:
            over = self.stats.conns_active >= self.cfg.max_conns
        if over:
            self.stats.bump("rejected_conns")
            body = json.dumps({"error": "too_many_connections",
                               "limit": self.cfg.max_conns}).encode()
            client.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json\r\n"
                b"Retry-After: 5\r\n"
                b"Connection: close\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
            client.close()
            return

        self.stats.bump("conns_total")
        self.stats.bump("conns_active")
        try:
            upstream = socket.create_connection(
                self._upstream_addr(), timeout=10)
        except OSError:
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n"
                               b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.stats.bump("conns_active", -1)
            client.close()
            return
        try:
            upstream.sendall(head)
            resp = _read_http_head(upstream)
            client.sendall(resp)
            if b" 101 " not in resp.split(b"\r\n", 1)[0]:
                return
            conn = _Conn(client, upstream, self.cfg, self.stats)
            conn.run()
        except (OSError, ConnectionError):
            pass
        finally:
            self.stats.bump("conns_active", -1)
            for sock in (client, upstream):
                try:
                    sock.close()
                except OSError:
                    pass

    def _proxy(self, client, head):
        """GUARD_ENABLED=0：纯透传，不进任何计数。"""
        try:
            upstream = socket.create_connection(self._upstream_addr(), timeout=10)
            upstream.sendall(head)
            def pump(src, dst):
                try:
                    while True:
                        chunk = src.recv(65536)
                        if not chunk:
                            break
                        dst.sendall(chunk)
                except OSError:
                    pass
            t = threading.Thread(target=pump, args=(upstream, client), daemon=True)
            t.start()
            pump(client, upstream)
            t.join(timeout=2)
        except OSError:
            pass
        finally:
            for sock in (client, locals().get("upstream")):
                try:
                    sock.close()
                except (OSError, AttributeError):
                    pass

    def _handle_plain_http(self, client, head):
        path = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")[1]
        if path.split("?")[0] == "/_guard/stats":
            body = json.dumps({"ok": True, "config": self.cfg.as_dict(),
                               "stats": self.stats.snapshot()},
                              ensure_ascii=False).encode()
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                           b"Cache-Control: no-store\r\nContent-Length: "
                           + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n"
                           + body)
        else:
            client.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n"
                           b"Connection: close\r\n\r\n")
        client.close()

    def _upstream_addr(self):
        host, port = self.cfg.upstream.rsplit(":", 1)
        return (host, int(port))


def main(argv=None):
    p = argparse.ArgumentParser(description="relay 只读资源护栏（连接/订阅/查询上限）")
    p.add_argument("--listen", help="监听地址，默认 $GUARD_LISTEN 或 0.0.0.0:3100")
    p.add_argument("--upstream", help="relay 地址，默认 $GUARD_UPSTREAM 或 relay:3000")
    p.add_argument("--max-conns", type=int, help="连接上限，默认 $GUARD_MAX_CONNS 或 200")
    p.add_argument("--max-subs", type=int, help="单连接订阅上限，默认 8")
    p.add_argument("--max-events", type=int, help="单次查询事件上限，默认 500")
    p.add_argument("--disable", action="store_true", help="等价 GUARD_ENABLED=0（纯透传）")
    a = p.parse_args(argv)

    cfg = GuardConfig.from_env()
    if a.listen:
        cfg.listen = a.listen
    if a.upstream:
        cfg.upstream = a.upstream
    if a.max_conns:
        cfg.max_conns = a.max_conns
    if a.max_subs:
        cfg.max_subs = a.max_subs
    if a.max_events:
        cfg.max_events = a.max_events
    if a.disable:
        cfg.enabled = False
    GuardServer(cfg).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
