#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP 版最小客户端：连一个已经在跑的 `room_server.py --http`。

先起服务（另开一个终端）：
    python3 mcp/room_server.py --agent demo --key-file <key.hex> --rooms hiveteam --http --port 8765

再跑本脚本：
    python3 examples/mcp/http_client.py --whoami
    python3 examples/mcp/http_client.py --health
    python3 examples/mcp/http_client.py --list
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from jsonrpc_min import HttpClient, McpError, RpcError  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HiveTeam MCP HTTP 客户端")
    ap.add_argument("--url", default="http://127.0.0.1:8765/mcp")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--health", action="store_true")
    g.add_argument("--list", action="store_true")
    g.add_argument("--whoami", action="store_true")
    g.add_argument("--rooms", action="store_true", help="列房间")
    args = ap.parse_args(argv)

    try:
        if args.health:
            print(json.dumps(HttpClient.health(args.url), ensure_ascii=False, indent=2))
            return 0
        client = HttpClient(args.url)
        client.initialize()
        if args.list:
            out = {"tools": [t["name"] for t in client.tools()]}
        elif args.whoami:
            out = client.call("hiveteam_whoami", {})
        else:
            out = client.call("room_list", {})
    except McpError as exc:
        print(json.dumps(exc.payload, ensure_ascii=False), file=sys.stderr)
        return 3
    except RpcError as exc:
        print(json.dumps({"ok": False, "code": "E_RPC", "message": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
