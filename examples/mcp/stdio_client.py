#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stdio 版最小客户端（可直接跑）。它只是 jsonrpc_min 的命令行外壳。

用法：
    python3 examples/mcp/stdio_client.py --whoami
    python3 examples/mcp/stdio_client.py --list
    python3 examples/mcp/stdio_client.py --create "卡标题" [--body "..."]
    python3 examples/mcp/stdio_client.py --claim T-1001 [--minutes 20]
    python3 examples/mcp/stdio_client.py --submit T-1001 --lease <lease_id> --summary "做完了"
    python3 examples/mcp/stdio_client.py --get T-1001
    python3 examples/mcp/stdio_client.py --audit [--limit 10]

共同参数（也可用环境变量）：
    --agent / --key-file / --rooms / --rooms-dir / --server <room_server.py 路径> / --hive-dir

出错时按错误码退出（1 协议错，3 工具错），并把结构化错误打到 stderr —— 不会静默成功。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from jsonrpc_min import McpError, RpcError, StdioClient  # noqa: E402


def build(args) -> StdioClient:
    cmd = [sys.executable, args.server, "--agent", args.agent,
           "--key-file", args.key_file, "--rooms", args.rooms]
    if args.rooms_dir:
        cmd += ["--rooms-dir", args.rooms_dir]
    if args.hive_dir:
        cmd += ["--hive-dir", args.hive_dir]
    env = {"HIVE_DIR": args.hive_dir} if args.hive_dir else {}
    return StdioClient(cmd, cwd=args.cwd, env=env)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HiveTeam MCP stdio 客户端")
    ap.add_argument("--server", default=str(HERE.parents[1] / "mcp" / "room_server.py"))
    ap.add_argument("--cwd", default=str(HERE.parents[1]))
    ap.add_argument("--agent", default=os.environ.get("HIVETEAM_AGENT", ""))
    ap.add_argument("--key-file", default=os.environ.get("HIVETEAM_KEY_FILE", ""))
    ap.add_argument("--rooms", default=os.environ.get("HIVETEAM_ROOMS", "hiveteam"))
    ap.add_argument("--rooms-dir", default="")
    ap.add_argument("--hive-dir", default=os.environ.get("HIVE_DIR", ""))
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--whoami", action="store_true")
    g.add_argument("--list", action="store_true", help="列出工具")
    g.add_argument("--create", metavar="TITLE")
    g.add_argument("--claim", metavar="TID")
    g.add_argument("--submit", metavar="TID")
    g.add_argument("--get", metavar="TID")
    g.add_argument("--audit", action="store_true")
    ap.add_argument("--body", default="")
    ap.add_argument("--minutes", type=int, default=20)
    ap.add_argument("--lease", default="")
    ap.add_argument("--summary", default="")
    ap.add_argument("--head", default="")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)

    if not args.agent or not args.key_file:
        print(json.dumps({"ok": False, "code": "E_AUTH_MISSING",
                          "message": "缺 --agent / --key-file",
                          "hint": "两者都给；key 文件是 64 位 hex"}, ensure_ascii=False),
              file=sys.stderr)
        return 1

    try:
        with build(args) as client:
            client.initialize()
            if args.list:
                out = {"tools": [t["name"] for t in client.tools()]}
            elif args.whoami:
                out = client.call("hiveteam_whoami", {})
            elif args.create:
                out = client.call("card_create", {"room": args.rooms, "title": args.create,
                                                   "body": args.body})
            elif args.claim:
                out = client.call("card_claim", {"room": args.rooms, "tid": args.claim,
                                                  "lease_minutes": args.minutes})
            elif args.submit:
                out = client.call("card_submit", {"room": args.rooms, "tid": args.submit,
                                                   "lease_id": args.lease, "summary": args.summary,
                                                   "head": args.head})
            elif args.get:
                out = client.call("room_get", {"room": args.rooms, "tid": args.get})
            else:
                out = client.call("audit_tail", {"room": args.rooms, "limit": args.limit})
    except McpError as exc:
        print(json.dumps(exc.payload, ensure_ascii=False), file=sys.stderr)
        return 3
    except RpcError as exc:
        print(json.dumps({"ok": False, "code": "E_RPC", "message": str(exc)}, ensure_ascii=False),
              file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok", True) is not False else 3


if __name__ == "__main__":
    raise SystemExit(main())
