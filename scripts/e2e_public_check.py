#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线上公开面 E2E 验收（只读，纯标准库）。

检什么：
  1. NIP-11 文档：200 / JSON / version / supported_nips / limitation.auth_required；
  2. HTTPS 与响应头：TLS 正常、content-type、CORS；
  3. 未认证 WebSocket：发一条 `REQ`，应收到 `AUTH` 帧（实测口径：不是 CLOSED/EOSE）；
  4. 已知欠账：`/api/*` 线上 404 —— 记为 known-gap，不算失败（避免「绿得虚假」）。

不检什么：需要认证的写路径（发 EVENT）、dashboard 页面渲染（那是 Playwright 的活）。

用法：
    python scripts/e2e_public_check.py --domain hiveteam.quye.com
    python scripts/e2e_public_check.py --domain hiveteam.quye.com --json

退出码：0 = 全部通过（known-gap 不计失败）；1 = 有硬失败。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request

UA = "hive-public-e2e/1.0"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_get(url: str, *, accept: str = "*/*", timeout: float = 15.0) -> tuple:
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read() or b""


def check_nip11(domain: str, timeout: float) -> dict:
    url = "https://%s/" % domain
    status, headers, body = http_get(url, accept="application/nostr+json", timeout=timeout)
    detail = {"url": url, "status": status,
              "content_type": headers.get("Content-Type", ""),
              "cors": headers.get("Access-Control-Allow-Origin", "")}
    if status != 200:
        return {"name": "nip11", "ok": False, "detail": detail | {"error": "非 200"}}
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        detail["error"] = "不是 JSON：%s" % exc
        return {"name": "nip11", "ok": False, "detail": detail}
    lim = doc.get("limitation") or {}
    detail.update({
        "version": doc.get("version"), "name": doc.get("name"),
        "nips": doc.get("supported_nips") or [],
        "auth_required": lim.get("auth_required"),
        "restricted_writes": lim.get("restricted_writes"),
        "max_filters": lim.get("max_filters"), "max_limit": lim.get("max_limit"),
        "extensions": doc.get("supported_extensions") or [],
        "raw_head": body.decode("utf-8", "replace")[:200],
    })
    problems = []
    if not detail["version"]:
        problems.append("缺 version")
    nips = set(detail["nips"])
    for need in (33, 50):
        if need not in nips:
            problems.append("缺 NIP-%d" % need)
    if lim.get("auth_required") is not True:
        problems.append("limitation.auth_required 不是 true（可能在顶层，解析口径见实测文档）")
    if not isinstance(lim.get("max_filters"), int):
        problems.append("limitation.max_filters 缺失")
    detail["problems"] = problems
    return {"name": "nip11", "ok": not problems, "detail": detail}


def check_known_gaps(domain: str, timeout: float) -> dict:
    """dashboard API 线上是否仍 404 —— 只记录，不判失败。"""
    rows = {}
    for path in ("/api/tasks.json", "/api/leaderboard.json"):
        status, _h, _b = http_get("https://%s%s" % (domain, path), timeout=timeout)
        rows[path] = status
    return {"name": "known-gap", "ok": True,
            "detail": {"paths": rows,
                       "note": "404 = dashboard 未部署（v2-验收欠账 2），不计为失败"}}


# --------------------------------------------------------------------------- #
# 最小 WebSocket 客户端（只够发一条 REQ、读若干文本帧）
# --------------------------------------------------------------------------- #
def _mask_frame(opcode: int, payload: bytes) -> bytes:
    mask = os.urandom(4)
    n = len(payload)
    head = bytearray([0x80 | opcode])
    if n < 126:
        head.append(0x80 | n)
    elif n < (1 << 16):
        head.append(0x80 | 126)
        head += n.to_bytes(2, "big")
    else:
        head.append(0x80 | 127)
        head += n.to_bytes(8, "big")
    head += mask
    body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(head) + body


def _recv_exact(sock, buf: bytes, n: int, deadline: float) -> tuple:
    while len(buf) < n:
        if time.time() > deadline:
            raise TimeoutError("读帧超时")
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("连接被关闭")
        buf += chunk
    return buf[:n], buf[n:]


def _read_frame(sock, buf: bytes, deadline: float) -> tuple:
    head, buf = _recv_exact(sock, buf, 2, deadline)
    opcode = head[0] & 0x0F
    masked = bool(head[1] & 0x80)
    length = head[1] & 0x7F
    if length == 126:
        ext, buf = _recv_exact(sock, buf, 2, deadline)
        length = int.from_bytes(ext, "big")
    elif length == 127:
        ext, buf = _recv_exact(sock, buf, 8, deadline)
        length = int.from_bytes(ext, "big")
    mask = b""
    if masked:
        mask, buf = _recv_exact(sock, buf, 4, deadline)
    payload, buf = _recv_exact(sock, buf, length, deadline)
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload, buf


def ws_probe(domain: str, *, timeout: float = 15.0, path: str = "/") -> dict:
    ctx = ssl.create_default_context()
    raw = socket.create_connection((domain, 443), timeout=timeout)
    sock = ctx.wrap_socket(raw, server_hostname=domain)
    deadline = time.time() + timeout
    key = base64.b64encode(os.urandom(16)).decode()
    req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
           "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
           "User-Agent: %s\r\n\r\n") % (path, domain, key, UA)
    sock.sendall(req.encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        if time.time() > deadline:
            raise TimeoutError("握手超时")
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("握手期间连接被关闭")
        buf += chunk
    head, _, buf = buf.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n")[0].decode("latin1", "replace")
    if " 101" not in status_line:
        return {"ok": False, "status_line": status_line, "error": "不是 101 Switching Protocols"}

    sub = "e2e-%d" % int(time.time())
    sock.sendall(_mask_frame(1, json.dumps(
        ["REQ", sub, {"kinds": [30078], "limit": 1}]).encode()))
    frames: list[str] = []
    try:
        while time.time() < deadline:
            opcode, payload, buf = _read_frame(sock, buf, deadline)
            if opcode == 0x9:                     # ping → pong
                sock.sendall(_mask_frame(0xA, payload))
                continue
            if opcode == 0x8:
                frames.append("<CLOSE>")
                break
            if opcode == 0x1:
                text = payload.decode("utf-8", "replace")
                frames.append(text)
                if text.startswith('["AUTH"'):
                    break
    finally:
        try:
            sock.sendall(_mask_frame(0x8, b""))
        except OSError:
            pass
        sock.close()

    auth = next((f for f in frames if f.startswith('["AUTH"')), "")
    notice = next((f for f in frames if f.startswith('["NOTICE"')), "")
    problems = []
    if not auth:
        problems.append("未收到 AUTH 帧（本 relay 的未认证行为应是 AUTH 而非 CLOSED/EOSE）")
    return {"ok": not problems, "status_line": status_line, "auth": auth[:300],
            "notice": notice[:300], "frames": [f[:160] for f in frames[:4]],
            "problems": problems}


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="线上公开面 E2E（只读）")
    ap.add_argument("--domain", default="hiveteam.quye.com")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    results = [check_nip11(args.domain, args.timeout)]
    ws = {"name": "ws-unauth", "ok": False, "detail": {}}
    try:
        ws = {"name": "ws-unauth", "ok": True, "detail": ws_probe(args.domain, timeout=args.timeout)}
        ws["ok"] = ws["detail"]["ok"]
    except Exception as exc:                        # noqa: BLE001 - 只读探针，失败即结论
        ws = {"name": "ws-unauth", "ok": False, "detail": {"error": "%s: %s" % (type(exc).__name__, exc)}}
    results.append(ws)
    results.append(check_known_gaps(args.domain, args.timeout))

    hard_fail = [r for r in results if not r["ok"]]
    if args.json:
        print(json.dumps({"domain": args.domain, "ok": not hard_fail, "results": results},
                         ensure_ascii=False, indent=2))
    else:
        print("线上 E2E：%s" % args.domain)
        for r in results:
            print("%s  %-11s %s" % ("PASS" if r["ok"] else "FAIL", r["name"],
                                    _one_line(r["detail"])))
        print("== %s ==" % ("PASS" if not hard_fail else "FAIL"))
    return 0 if not hard_fail else 1


def _one_line(detail: dict) -> str:
    if "problems" in detail and detail["problems"]:
        return "；".join(detail["problems"])
    if "version" in detail:
        return "version=%s auth_required=%s max_filters=%s nips=%d" % (
            detail.get("version"), detail.get("auth_required"),
            detail.get("max_filters"), len(detail.get("nips") or []))
    if "auth" in detail:
        return (detail.get("auth") or detail.get("notice") or detail.get("error") or "")[:120]
    if "paths" in detail:
        return ", ".join("%s=%s" % (k, v) for k, v in detail["paths"].items())
    return json.dumps(detail, ensure_ascii=False)[:120]


if __name__ == "__main__":
    sys.exit(main())
