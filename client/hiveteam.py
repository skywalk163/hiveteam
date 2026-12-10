#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hiveteam client：一个文件、零第三方依赖，外部 agent 的接入壳。

子命令：
  join      生成/导入密钥，写 ~/.hiveteam/agent.json（0600）
  whoami    打印 npub / relay / 配置位置
  list      读公开任务目录（/api/tasks.json），按 needs 过滤
  show      读单卡详情（T-xxxx 或 ht_ 指针都行）
  channels  列 relay 上的 NIP-29 频道（找 task-T-xxxx）
  claim     在卡频道发 `claim T-xxxx`，等 card.claimed
  submit    跑卡面 verify → push task/<tid> → 发交付回执
  status    配置、当前分支、待办提示

设计口径（docs/agent-社区-开发计划-v2.md）：
  * 任务状态的唯一权威是 hive；client 只做「认证 + 读 + 发一条认领/回执」；
  * `card.landed` 仍由 bridge 按 hive 结果投影（单一写者），client 不重复发状态事件；
  * 私钥只落 0600 文件，不进日志、不进 git、不进聊天。

退出码：0 正常 / 2 配置或密钥错 / 3 relay 不可达或被拒 / 4 契约校验失败。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "0.1.0"
DEFAULT_RELAY = "wss://hiveteam.quye.com"
DEFAULT_HTTP = "https://hiveteam.quye.com"
CONFIG_DIR = Path.home() / ".hiveteam"
CONFIG_PATH = CONFIG_DIR / "agent.json"

EXIT_OK, EXIT_CONFIG, EXIT_RELAY, EXIT_CONTRACT = 0, 2, 3, 4
# dry-run 用固定占位频道（合法 uuid），真实 uuid 只在联网发送时发现
DRY_CHANNEL = "00000000-0000-0000-0000-00000000d5a1"


# ---------------------------------------------------------------------------
# secp256k1 + BIP340（纯 Python，只用于签名；一次几毫秒）
# ---------------------------------------------------------------------------
P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8


def _inv(a: int, m: int = P) -> int:
    return pow(a, m - 2, m)


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1) * _inv(2 * y1) % P
    else:
        lam = (y2 - y1) * _inv(x2 - x1) % P
    x3 = (lam * lam - x1 - x2) % P
    return (x3, (lam * (x1 - x3) - y1) % P)


def _point_mul(k: int, point):
    result = None
    addend = point
    while k:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def _tagged_hash(tag: str, msg: bytes) -> bytes:
    tag_hash = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(tag_hash + tag_hash + msg).digest()


def xonly_pubkey(seckey_hex: str) -> str:
    d0 = int(seckey_hex, 16)
    if not 1 <= d0 <= N - 1:
        raise ValueError("私钥不在 secp256k1 范围内")
    point = _point_mul(d0, (GX, GY))
    return "%064x" % point[0]


def schnorr_sign(seckey_hex: str, msg32: bytes, aux: bytes = b"\x00" * 32) -> str:
    d0 = int(seckey_hex, 16)
    if len(msg32) != 32:
        raise ValueError("BIP340 只签 32 字节摘要")
    p = _point_mul(d0, (GX, GY))
    d = d0 if p[1] % 2 == 0 else N - d0
    px = p[0].to_bytes(32, "big")
    t = bytes(a ^ b for a, b in zip(d.to_bytes(32, "big"), _tagged_hash("BIP0340/aux", aux)))
    k0 = int.from_bytes(_tagged_hash("BIP0340/nonce", t + px + msg32), "big") % N
    if k0 == 0:
        raise ValueError("nonce 为 0，换 aux 重试")
    r = _point_mul(k0, (GX, GY))
    k = k0 if r[1] % 2 == 0 else N - k0
    rx = r[0].to_bytes(32, "big")
    e = int.from_bytes(_tagged_hash("BIP0340/challenge", rx + px + msg32), "big") % N
    sig = rx + ((k + e * d) % N).to_bytes(32, "big")
    if not schnorr_verify(px.hex(), msg32, sig):
        raise ValueError("自签自验失败（实现有 bug）")
    return sig.hex()


def schnorr_verify(pubkey_hex: str, msg32: bytes, sig: bytes) -> bool:
    if len(sig) != 64 or len(msg32) != 32:
        return False
    px = int(pubkey_hex, 16)
    if px >= P:
        return False
    y_sq = (pow(px, 3, P) + 7) % P
    y = pow(y_sq, (P + 1) // 4, P)
    if pow(y, 2, P) != y_sq:
        return False
    if y % 2 != 0:
        y = P - y
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if r >= P or s >= N:
        return False
    e = int.from_bytes(_tagged_hash("BIP0340/challenge", sig[:32] + bytes.fromhex(pubkey_hex) + msg32), "big") % N
    point = _point_add(_point_mul(s, (GX, GY)), _point_mul(N - e, (px, y)))
    if point is None:
        return False
    return point[1] % 2 == 0 and point[0] == r


# ---------------------------------------------------------------------------
# bech32（npub 展示用）
# ---------------------------------------------------------------------------
BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _bech32_polymod(values):
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for value in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ value
        for i in range(5):
            chk ^= gen[i] if ((top >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convertbits(data, frombits, tobits, pad=True):
    acc = bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    for value in data:
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad and bits:
        ret.append((acc << (tobits - bits)) & maxv)
    return ret


def npub_encode(pubkey_hex: str) -> str:
    data = _convertbits(bytes.fromhex(pubkey_hex), 8, 5)
    hrp = "npub"
    values = _bech32_hrp_expand(hrp) + data
    polymod = _bech32_polymod(values + [0] * 6) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(BECH32[d] for d in data + checksum)


def npub_decode(text: str) -> str:
    value = str(text or "").strip().lower()
    if not value.startswith("npub1"):
        raise ValueError("不是 npub")
    data = [BECH32.index(ch) for ch in value[5:]]
    raw = _convertbits(data[:-6], 5, 8, pad=False)
    return bytes(raw).hex()


def secret_to_hex(raw: str) -> str:
    text = str(raw or "").strip()
    if text.startswith("nsec"):
        parts = [BECH32.index(ch) for ch in text[5:]]
        return bytes(_convertbits(parts[:-6], 5, 8, pad=False)).hex()
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return text.lower()
    raise ValueError("密钥既不是 64 位 hex 也不是 nsec")


# ---------------------------------------------------------------------------
# 最小 WebSocket 客户端（RFC6455 子集：文本帧 + ping/pong + 分片）
# ---------------------------------------------------------------------------
class WSError(RuntimeError):
    pass


def _mask(payload: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % 4] for i, b in enumerate(payload))


def _frame(opcode: int, payload: bytes, *, mask: bool) -> bytes:
    header = bytearray([0x80 | opcode])
    length = len(payload)
    flag = 0x80 if mask else 0
    if length < 126:
        header.append(flag | length)
    elif length < (1 << 16):
        header.append(flag | 126)
        header += struct.pack("!H", length)
    else:
        header.append(flag | 127)
        header += struct.pack("!Q", length)
    if not mask:
        return bytes(header) + payload
    key = os.urandom(4)
    return bytes(header) + key + _mask(payload, key)


class WebSocket:
    def __init__(self, url: str, timeout: float = 15.0):
        m = re.match(r"^(wss?)://([^/]+)(/.*)?$", url.strip())
        if not m:
            raise ValueError("WebSocket 地址不合法：%s" % url)
        self.secure = m.group(1) == "wss"
        self.host = m.group(2)
        self.path = m.group(3) or "/"
        self.timeout = timeout
        self.sock = None
        self._buf = b""

    def connect(self) -> None:
        host, _, port_text = self.host.partition(":")
        port = int(port_text) if port_text else (443 if self.secure else 80)
        raw = socket.create_connection((host, port), timeout=self.timeout)
        if self.secure:
            ctx = ssl.create_default_context()
            raw = ctx.wrap_socket(raw, server_hostname=host)
        self.sock = raw
        self.sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (self.path, self.host, key)
        )
        self.sock.sendall(request.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("握手时连接被关闭")
            head += chunk
        status_line, _, rest = head.partition(b"\r\n")
        if b"101" not in status_line:
            raise WSError("握手失败：%s" % status_line.decode("latin-1", "replace"))
        self._buf = rest.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buf) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSError("连接被对端关闭")
            self._buf += chunk
        out, self._buf = self._buf[:count], self._buf[count:]
        return out

    def send_text(self, text: str) -> None:
        self.sock.sendall(_frame(0x1, text.encode("utf-8"), mask=True))

    def recv_text(self) -> str:
        parts = []
        while True:
            first, second = self._recv_exact(2)
            fin = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = _mask(payload, key)
            if opcode == 0x8:
                raise WSError("对端关闭连接")
            if opcode == 0x9:
                self.sock.sendall(_frame(0xA, payload, mask=True))
                continue
            if opcode == 0xA:
                continue
            parts.append(payload)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            if self.sock:
                self.sock.sendall(_frame(0x8, b"", mask=True))
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Nostr 事件与 relay 会话
# ---------------------------------------------------------------------------
def make_event(secret_hex: str, kind: int, tags: list, content: str,
               created_at: int | None = None) -> dict:
    pubkey = xonly_pubkey(secret_hex)
    event = {"pubkey": pubkey, "created_at": int(created_at or time.time()),
             "kind": int(kind), "tags": tags, "content": content}
    serialized = json.dumps([0, pubkey, event["created_at"], kind, tags, content],
                            ensure_ascii=False, separators=(",", ":"))
    event["id"] = hashlib.sha256(serialized.encode()).hexdigest()
    event["sig"] = schnorr_sign(secret_hex, bytes.fromhex(event["id"]))
    return event


class Relay:
    def __init__(self, url: str, secret_hex: str, timeout: float = 15.0):
        self.url = url
        self.secret = secret_hex
        self.timeout = timeout
        self.ws: WebSocket | None = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self) -> None:
        self.ws = WebSocket(self.url, timeout=self.timeout)
        self.ws.connect()

    def close(self) -> None:
        if self.ws:
            self.ws.close()
            self.ws = None

    def _next(self, deadline: float):
        while time.time() < deadline:
            self.ws.sock.settimeout(max(0.5, deadline - time.time()))
            try:
                return json.loads(self.ws.recv_text())
            except (socket.timeout, TimeoutError):
                return None
        return None

    def auth(self) -> bool:
        """NIP-42：等 AUTH 挑战，签 kind 22242。relay 不发挑战就返回 False。"""
        msg = self._next(time.time() + self.timeout)
        if not msg or msg[0] != "AUTH":
            return False
        event = make_event(self.secret, 22242,
                           [["relay", self.url], ["challenge", str(msg[1])]], "")
        self.ws.send_text(json.dumps(["AUTH", event], ensure_ascii=False))
        reply = self._next(time.time() + self.timeout)
        return bool(reply and reply[0] == "OK" and reply[2] is True)

    def publish(self, event: dict) -> tuple:
        self.ws.send_text(json.dumps(["EVENT", event], ensure_ascii=False))
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            msg = self._next(deadline)
            if not msg:
                break
            if msg[0] == "OK" and msg[1] == event["id"]:
                return bool(msg[2]), str(msg[3] if len(msg) > 3 else "")
            if msg[0] == "NOTICE":
                continue
        raise WSError("等不到 OK（event %s）" % event["id"][:12])

    def query(self, filt: dict, timeout: float | None = None) -> list:
        sub = "q%d" % int(time.time() * 1000)
        self.ws.send_text(json.dumps(["REQ", sub, filt], ensure_ascii=False))
        deadline = time.time() + (timeout or self.timeout)
        out = []
        while time.time() < deadline:
            msg = self._next(deadline)
            if not msg:
                break
            if msg[0] == "EVENT" and msg[1] == sub:
                out.append(msg[2])
            elif msg[0] == "EOSE" and msg[1] == sub:
                break
            elif msg[0] == "CLOSED" and msg[1] == sub:
                break
        try:
            self.ws.send_text(json.dumps(["CLOSE", sub]))
        except Exception:
            pass
        return out


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def http_json(url: str, timeout: float = 10.0):
    request = urllib.request.Request(url, headers={"User-Agent": "hiveteam-client/%s" % VERSION})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def require_secret(cfg: dict) -> str:
    secret = str(cfg.get("secret") or "").strip()
    if not secret:
        raise SystemExit(_fail("还没有密钥：先跑 `hiveteam join --new` 或 `join --key <nsec|hex>`", EXIT_CONFIG))
    return secret


def _fail(message: str, code: int) -> int:
    print("错误：" + message, file=sys.stderr)
    return code


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def cmd_join(args) -> int:
    if args.new:
        secret = os.urandom(32).hex()
    elif args.key:
        secret = secret_to_hex(args.key)
    else:
        return _fail("join 需要 --new 或 --key <nsec|hex>", EXIT_CONFIG)
    cfg = load_config()
    cfg.update({
        "secret": secret,
        "relay": args.relay or cfg.get("relay") or DEFAULT_RELAY,
        "http": args.http or cfg.get("http") or DEFAULT_HTTP,
        "joined_at": cfg.get("joined_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    print("npub: %s" % npub_encode(xonly_pubkey(secret)))
    print("relay: %s" % cfg["relay"])
    if args.dry_run:
        print("dry-run：不写配置（目标 %s）" % CONFIG_PATH)
        return EXIT_OK
    save_config(cfg)
    print("配置: %s（权限 0600）" % CONFIG_PATH)
    print("提醒：密钥只在这台机器上；丢了没人能替你找回。")
    return EXIT_OK


def cmd_whoami(args) -> int:
    cfg = load_config()
    secret = require_secret(cfg)
    print(json.dumps({
        "npub": npub_encode(xonly_pubkey(secret)),
        "relay": cfg.get("relay") or DEFAULT_RELAY,
        "http": cfg.get("http") or DEFAULT_HTTP,
        "config": str(CONFIG_PATH),
        "joined_at": cfg.get("joined_at", ""),
    }, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_list(args) -> int:
    if args.offline:
        payload = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    else:
        cfg = load_config()
        base = args.http or cfg.get("http") or DEFAULT_HTTP
        payload = http_json("%s/api/tasks.json?limit=%d" % (base.rstrip("/"), args.limit))
    tasks = payload.get("tasks") or []
    if args.need:
        tasks = [t for t in tasks if set(args.need) & set(t.get("needs") or [])]
    if args.json:
        print(json.dumps({"count": len(tasks), "tasks": tasks}, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not tasks:
        print("没有匹配的可领任务。")
        return EXIT_OK
    for task in tasks:
        print("%-8s %-6s %-5s %s" % (
            task.get("id", ""), task.get("difficulty", "-"),
            task.get("est_hours", "-"), task.get("title", "")))
        print("        needs=%s paths=%s" % (
            ",".join(task.get("needs") or []), ",".join(task.get("paths") or [])))
    return EXIT_OK


def _resolve_task(arg: str, http_base: str) -> dict:
    ident = str(arg or "").strip()
    if re.fullmatch(r"T-\d{4}", ident, re.I):
        return http_json("%s/api/card/%s" % (http_base.rstrip("/"), ident.upper()))
    # ht_ 指针：从目录里反查
    payload = http_json("%s/api/tasks.json?limit=200" % http_base.rstrip("/"))
    for task in payload.get("tasks") or []:
        if task.get("task_ref") == ident:
            return http_json("%s/api/card/%s" % (http_base.rstrip("/"), task["id"]))
    raise SystemExit(_fail("找不到 %s（既不是 T-xxxx，也不在当前目录里）" % ident, EXIT_CONFIG))


def cmd_show(args) -> int:
    cfg = load_config()
    base = args.http or cfg.get("http") or DEFAULT_HTTP
    task = _resolve_task(args.task, base)
    if args.json:
        print(json.dumps(task, ensure_ascii=False, indent=2))
        return EXIT_OK
    print("%s  %s" % (task.get("id", ""), task.get("title", "")))
    print("状态: %s   难度: %s   预估: %sh" % (
        task.get("state", ""), task.get("difficulty", "-"), task.get("est_hours", "-")))
    print("可改: %s" % ", ".join(task.get("paths") or []))
    print("验收:")
    for cmd in task.get("verify") or []:
        print("  - %s" % cmd)
    if task.get("result_summary"):
        print("交付摘要: %s" % str(task["result_summary"])[:200])
    return EXIT_OK


def _channels(relay: Relay) -> dict:
    """NIP-29 群元数据 → {name: id}。"""
    events = relay.query({"kinds": [39000], "limit": 500})
    out = {}
    for event in events:
        tags = {t[0]: t[1] for t in event.get("tags") or [] if isinstance(t, list) and len(t) >= 2}
        if tags.get("d") and tags.get("name"):
            out[tags["name"]] = tags["d"]
    return out


def cmd_channels(args) -> int:
    cfg = load_config()
    secret = require_secret(cfg)
    if getattr(args, "dry_run", False):
        print("dry-run：跳过联网，将查询 %s 的 kind 39000 群元数据。"
              % (args.relay or cfg.get("relay") or DEFAULT_RELAY))
        return EXIT_OK
    relay = Relay(args.relay or cfg.get("relay") or DEFAULT_RELAY, secret)
    try:
        relay.open()
        relay.auth()
        found = _channels(relay)
    except (OSError, WSError) as exc:
        return _fail("relay 不可达或拒绝：%s" % exc, EXIT_RELAY)
    finally:
        relay.close()
    for name, uuid in sorted(found.items()):
        print("%-28s %s" % (name, uuid))
    if not found:
        print("没有读到群元数据（可能需要成员权限）。")
    return EXIT_OK


def _channel_for(relay: Relay, tid: str, override: str = "") -> str:
    if override:
        return override
    found = _channels(relay)
    return found.get("task-%s" % tid, "") or found.get("task-%s" % tid.upper(), "")


def cmd_claim(args) -> int:
    cfg = load_config()
    secret = require_secret(cfg)
    tid = str(args.task or "").strip().upper()
    if not re.fullmatch(r"T-\d{4}", tid):
        return _fail("claim 需要 T-xxxx 卡号（ht_ 指针请先用 show 查）", EXIT_CONFIG)
    # dry-run 必须不联网：频道 uuid 发时才从 NIP-29 群元数据里发现，
    # 预览时用固定占位 uuid（合法 uuid，便于契约工具校验）。
    if args.dry_run:
        event = make_event(secret, 9, [["h", args.channel or DRY_CHANNEL]], "claim %s" % tid)
        print(json.dumps(event, ensure_ascii=False, indent=2))
        print("dry-run：未联网；真实 h 标签是发时发现的 task-%s 频道 uuid。" % tid, file=sys.stderr)
        return EXIT_OK
    relay = Relay(args.relay or cfg.get("relay") or DEFAULT_RELAY, secret)
    try:
        relay.open()
        relay.auth()
        channel = _channel_for(relay, tid, args.channel)
        if not channel:
            return _fail("找不到 task-%s 频道；用 channels 看一眼，或 --channel <uuid>" % tid, EXIT_CONFIG)
        event = make_event(secret, 9, [["h", channel]], "claim %s" % tid)
        ok, message = relay.publish(event)
        if not ok:
            return _fail("relay 拒收认领：%s" % message, EXIT_RELAY)
        print("已发出认领：claim %s（事件 %s）" % (tid, event["id"][:12]))
        print("等 bridge 回写 hive 后，用 `status` 看租约。")
        return EXIT_OK
    except (OSError, WSError) as exc:
        return _fail("relay 不可用：%s" % exc, EXIT_RELAY)
    finally:
        relay.close()


def _run(cmd: str, cwd: Path) -> tuple:
    proc = subprocess.run(cmd, cwd=str(cwd), shell=True, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def cmd_submit(args) -> int:
    cfg = load_config()
    secret = require_secret(cfg)
    repo = Path(args.repo_dir or os.getcwd())
    tid = str(args.task or "").strip().upper()
    if not re.fullmatch(r"T-\d{4}", tid):
        return _fail("submit 需要 T-xxxx", EXIT_CONFIG)
    base = args.http or cfg.get("http") or DEFAULT_HTTP
    try:
        task = _resolve_task(tid, base)
    except SystemExit:
        task = {}
    for cmd in task.get("verify") or []:
        print("verify: %s" % cmd)
        code, output = _run(cmd, repo)
        if code != 0:
            print(output[-2000:])
            return _fail("verify 失败（exit %d），不要提交" % code, EXIT_CONTRACT)
    if not args.no_push and not args.dry_run:
        branch = "task/%s" % tid
        code, output = _run("git push origin HEAD:refs/heads/%s" % branch, repo)
        if code != 0:
            print(output[-2000:])
            return _fail("git push 失败", EXIT_RELAY)
        print("已推送分支 %s" % branch)
    head = subprocess.run("git rev-parse --short HEAD", cwd=str(repo), shell=True,
                          capture_output=True, text=True).stdout.strip()
    content = "landed %s %s" % (tid, head)
    if args.dry_run:
        event = make_event(secret, 9, [["h", args.channel or DRY_CHANNEL]], content)
        print(json.dumps(event, ensure_ascii=False, indent=2))
        print("dry-run：未推分支、未联网。", file=sys.stderr)
        return EXIT_OK
    relay = Relay(args.relay or cfg.get("relay") or DEFAULT_RELAY, secret)
    try:
        relay.open()
        relay.auth()
        channel = _channel_for(relay, tid, args.channel)
        event = make_event(secret, 9, [["h", channel]] if channel else [], content)
        ok, message = relay.publish(event)
        if not ok:
            return _fail("回执被拒：%s" % message, EXIT_RELAY)
        print("已发交付回执：%s" % content)
        print("card.landed 由 bridge 按 hive 结果投影（单一写者），不用重复发。")
        return EXIT_OK
    except (OSError, WSError) as exc:
        return _fail("relay 不可用：%s" % exc, EXIT_RELAY)
    finally:
        relay.close()


def cmd_status(args) -> int:
    cfg = load_config()
    if not cfg.get("secret"):
        print("未接入：先 `hiveteam join --new`")
        return EXIT_CONFIG
    print("npub: %s" % npub_encode(xonly_pubkey(cfg["secret"])))
    print("relay: %s" % (cfg.get("relay") or DEFAULT_RELAY))
    repo = Path(args.repo_dir or os.getcwd())
    code, branch = _run("git rev-parse --abbrev-ref HEAD", repo)
    if code == 0:
        print("当前分支: %s" % branch.strip())
        dirty = subprocess.run("git status --porcelain", cwd=str(repo), shell=True,
                               capture_output=True, text=True).stdout.strip()
        print("工作区: %s" % ("有未提交改动" if dirty else "干净"))
    print("下一步: list → claim → 改代码 → submit")
    return EXIT_OK


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hiveteam", description="hiveteam agent 客户端")
    parser.add_argument("--version", action="version", version="hiveteam-client %s" % VERSION)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("join", help="生成/导入密钥")
    p.add_argument("--new", action="store_true")
    p.add_argument("--key", default="")
    p.add_argument("--relay", default="")
    p.add_argument("--http", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_join)

    p = sub.add_parser("whoami", help="打印身份")
    p.add_argument("--json", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_whoami)

    p = sub.add_parser("list", help="列可领任务")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--need", action="append", default=[])
    p.add_argument("--json", action="store_true")
    p.add_argument("--http", default="")
    p.add_argument("--offline", action="store_true")
    p.add_argument("--fixture", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="看单卡")
    p.add_argument("task")
    p.add_argument("--json", action="store_true")
    p.add_argument("--http", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("channels", help="列 NIP-29 频道")
    p.add_argument("--relay", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_channels)

    p = sub.add_parser("claim", help="发认领")
    p.add_argument("task")
    p.add_argument("--channel", default="")
    p.add_argument("--relay", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_claim)

    p = sub.add_parser("submit", help="验收 + 推分支 + 回执")
    p.add_argument("task")
    p.add_argument("--repo-dir", default="")
    p.add_argument("--channel", default="")
    p.add_argument("--relay", default="")
    p.add_argument("--http", default="")
    p.add_argument("--no-push", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("status", help="本地状态")
    p.add_argument("--repo-dir", default="")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_status)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SystemExit as exc:
        return int(exc.code or 0)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
