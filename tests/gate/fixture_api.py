# -*- coding: utf-8 -*-
"""走查用的本地夹具服务：静态站 + 只读 /api/*（T-0814）。

为什么需要它
------------
纯静态站下 `/api/summary` 与 `/api/card/<tid>` 都是 404，页面只能走「示例数据 + 缓存兜底」，
于是「详情里的提交号」永远验不到。这个夹具按**页面真实请求的形状**回只读数据，
让走查走的是「真取数」那条路，而不是缓存兜底那条路。

它**只读**、只绑 127.0.0.1、只服务 `web/` 目录：不写任何文件、不连生产、不提供写接口。
数据来自 `web/sample-summary.json`，只补一个假 head（`a1b2c3d4e5f6`）与一条 verify 记录，
用来验证详情字段能渲染；这个 head 是夹具值，**不代表任何真实提交**。
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parents[2] / "web"
FIXTURE_HEAD = "a1b2c3d4e5f6"


def _iso(seconds_ago: int = 0) -> str:
    t = datetime.now(timezone(timedelta(hours=8))) - timedelta(seconds=seconds_ago)
    return t.isoformat(timespec="seconds")


def _cards() -> list[dict]:
    raw = json.loads((WEB / "sample-summary.json").read_text(encoding="utf-8"))
    cards = raw.get("cards") or []
    for i, c in enumerate(cards):
        c.setdefault("head", FIXTURE_HEAD)
        c.setdefault("result_agent", c.get("owner") or "fixture")
        c.setdefault("finished_at", _iso(600 * (i + 1)))
        c.setdefault("duration_s", 120 + i)
    return cards


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB), **kwargs)

    def log_message(self, *args):  # 静音
        pass

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/api/summary":
            cards = _cards()
            counts = {"total": len(cards)}
            for c in cards:
                counts[c["state"]] = counts.get(c["state"], 0) + 1
            return self._json({
                "generated_at": _iso(),
                "counts": counts,
                "cards": cards,
                "agents": [],
                "series": [],
                "events": [],
            })
        m = re.match(r"^/api/card/(T-\d{3,5})$", path)
        if m:
            tid = m.group(1)
            for c in _cards():
                if c.get("id") == tid:
                    detail = dict(c)
                    detail["verify"] = [
                        {"cmd": "python3 -m pytest -q tests/gate", "code": 0,
                         "tail": ["19 passed"], "duration_s": 3.1},
                    ]
                    detail["evidence_summary"] = {
                        "commit": FIXTURE_HEAD, "files": 3, "added": 120, "removed": 8,
                        "audit": "pass", "verify": [{"cmd": "gate", "code": 0}], "reverts": 0,
                    }
                    return self._json(detail)
            return self._json({"error": "no such card"}, 404)
        if path in ("/api/metrics", "/api/version"):
            return self._json({"commit": FIXTURE_HEAD, "generated_at": _iso()})
        if path == "/api/leaderboard":
            return self._json({"available": True, "items": []})
        if path == "/api/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(b": fixture\n\n")
                self.wfile.flush()
            except Exception:
                pass
            return
        return super().do_GET()


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(srv.server_address[1], flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
