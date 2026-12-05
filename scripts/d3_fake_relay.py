#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D3 smoke 用的最小 relay：只实现 POST /events。

- 收事件，按事件 id 去重：第一次返回 accepted=true，重复返回 `duplicate: …`（与真 relay 同语义）。
- 把收到的事件按行写进 --events-file，方便断言条数。
- 绑 0 端口，把真实端口写进 --port-file（避免固定端口被别的服务占用，见 D1 的 18443 事故）。

只用于 smoke，不校验签名、不做 NIP-98——它测的是 bridge 的幂等与顺序，不是 relay。
"""

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
SEEN = set()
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
        if self.path.split("?")[0] in ("/health", "/"):
            self._json(200, {"status": "ok", "events": len(SEEN)})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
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
            if not duplicate:
                SEEN.add(event_id)
                with open(ARGS.events_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "id": event_id,
                        "kind": event.get("kind"),
                        "created_at": event.get("created_at"),
                        "tags": event.get("tags"),
                        "content": event.get("content"),
                    }, ensure_ascii=False) + "\n")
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
