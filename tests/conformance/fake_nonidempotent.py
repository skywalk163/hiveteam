#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""反例：故意**不幂等**的假 MCP server（只给 `conformance --selftest` 用）。

真 server 会拒掉「同 payload 再交一次」，这里反过来：第二次照样报成功，
并把事件记成两条。套件必须能把它判失败——否则套件就是在自说自话。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

EVENTS = Path(sys.argv[1]) if len(sys.argv) > 1 else None
state = {"cards": 0, "submits": 0}


def handle(msg: dict) -> dict | None:
    rid = msg.get("id")
    method = msg.get("method") or ""
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "serverInfo": {"name": "fake-nonidempotent", "version": "0"}}}
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        names = ["hiveteam_whoami", "card_create", "card_claim", "card_submit"]
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"tools": [{"name": n, "description": "fake", "inputSchema": {}} for n in names]}}
    if method == "tools/call":
        name = (msg.get("params") or {}).get("name")
        if name == "card_create":
            state["cards"] += 1
            out = {"tid": "T-9001", "idempotent": False}
        elif name == "card_claim":
            out = {"tid": "T-9001", "lease_id": "fake-lease", "idempotent": False}
        elif name == "card_submit":
            state["submits"] += 1
            if EVENTS is not None:
                with EVENTS.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"tool": "card_submit", "card": "T-9001"},
                                        ensure_ascii=False) + "\n")
            out = {"tid": "T-9001", "idempotent": False}  # 故意：每次都当新提交
        else:
            out = {"agent": "fake", "pubkey": "0" * 64}
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"content": [{"type": "text", "text": json.dumps(out)}],
                           "isError": False, "structuredContent": out}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "不认" }}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            print(json.dumps({"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32700, "message": "不是 JSON"}}), flush=True)
            continue
        out = handle(msg)
        if out is not None:
            print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
