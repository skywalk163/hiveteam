#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D3 smoke / T-0806 集成测试用的最小 relay：POST /events + GET /events。

- 收事件，按事件 id 去重：第一次返回 accepted=true，重复返回 `duplicate: …`（与真 relay 同语义）。
- 把收到的事件按行写进 --events-file，方便断言条数。
- 绑 0 端口，把真实端口写进 --port-file（避免固定端口被别的服务占用，见 D1 的 18443 事故）。
- T-0806 起增加**只读** `GET /events`：返回内存里按接收顺序保存的完整事件，
  测试直接断言“收到了什么、顺序对不对”，不再靠数文件行数。
  `GET /stats` 返回 {received, duplicates, unique}，重复投递的计数也看得见。

只用于 smoke / 集成测试，不校验签名、不做 NIP-98——它测的是 bridge 的幂等与顺序，不是 relay。
"""

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
SEEN = set()
RECEIVED = []          # 按接收顺序保存完整事件（GET /events 的只读视图）
DUPLICATES = 0
ARGS = None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        pass

    def _json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/health", "/"):
            with LOCK:
                self._json(200, {"status": "ok", "events": len(SEEN),
                                 "duplicates": DUPLICATES})
            return
        if path == "/events":
            # 只读：按接收顺序返回完整事件，测试用它断言顺序与内容
            with LOCK:
                events = list(RECEIVED)
            self._json(200, {"count": len(events), "events": events})
            return
        if path == "/stats":
            with LOCK:
                self._json(200, {"received": len(RECEIVED), "duplicates": DUPLICATES,
                                 "unique": len(SEEN)})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        global DUPLICATES
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length)
        if self.path.split("?")[0].rstrip("/") != "/events":
            self._json(404, {"error": "not found"})
            return
        try:
            event = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._json(400, {"error": "bad json"})
            return
        event_id = str(event.get("id") or "")
        if len(event_id) != 64:
            self._json(400, {"error": "missing id"})
            return
        with LOCK:
            duplicate = event_id in SEEN
            if duplicate:
                DUPLICATES += 1
            else:
                SEEN.add(event_id)
                RECEIVED.append(event)
                # 存**完整**事件（含 pubkey/sig），否则下游无法验签——
                # T-0651 验收要用 D2 的 verifier 复核 D3 的签名，缺字段就验不了。
                with open(ARGS.events_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        message = "duplicate: already have this event" if duplicate else ""
        self._json(200, {"event_id": event_id, "accepted": True, "message": message})


def main():
    global ARGS
    parser = argparse.ArgumentParser()
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--events-file", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    ARGS = parser.parse_args()

    open(ARGS.events_file, "a", encoding="utf-8").close()
    server = ThreadingHTTPServer((ARGS.host, 0), Handler)
    port = server.server_address[1]
    tmp = ARGS.port_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("%d\n" % port)
    os.replace(tmp, ARGS.port_file)
    sys.stderr.write("[fake-relay] listening on %s:%d\n" % (ARGS.host, port))
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
