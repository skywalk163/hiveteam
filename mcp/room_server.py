#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HiveTeam MCP 房间服务（stdio 优先，HTTP 可选）。

一个进程 = 一个 agent 身份。工具集与 `mcp/room_tools.json` 一一对应，
不多不少——`--selftest` 会把两边对齐后打印出来。

用法：
    python3 mcp/room_server.py --agent trae-mac --key-file ~/.hive/keys/trae-mac.hex --rooms hiveteam
    python3 mcp/room_server.py --selftest
    python3 mcp/room_server.py ... --http --port 8765        # 可选：POST /mcp

环境变量（等价于参数，参数优先）：
    HIVETEAM_AGENT / HIVETEAM_KEY_FILE / HIVETEAM_TOKEN / HIVETEAM_ROOMS / HIVE_DIR

内核：`import hive_store`（T-0827 判定）。找不到就拒绝启动；`--allow-cli-fallback`
是显式标注的退路，且只支撑只读工具，写操作一律 `E_RELAY_UNAVAILABLE`。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import room_core  # noqa: E402
from room_core import Identity, Quota, RoomService, ToolError, load_kernel, load_spec, load_token  # noqa: E402

SERVER_NAME = "hiveteam-room"
SERVER_VERSION = "0.1"
PROTOCOL_VERSION = "2024-11-05"


# --------------------------------------------------------------------- 身份
def read_key_file(path: str) -> str:
    """密钥文件：纯 64 位 hex，或 {"sk": "<hex>"}。只读不写，权限自负。"""
    text = Path(path).expanduser().read_text(encoding="utf-8").strip()
    if text.startswith("{"):
        data = json.loads(text)
        text = str(data.get("sk") or data.get("privkey") or data.get("nsec") or "").strip()
    if text.startswith("nsec"):
        raise ToolError("E_BAD_INPUT", "key-file 只收 hex", "先把 nsec 转成 hex，别把 nsec 贴进配置")
    return text


def build_identity(args) -> Identity:
    agent = args.agent or os.environ.get("HIVETEAM_AGENT") or ""
    key_file = args.key_file or os.environ.get("HIVETEAM_KEY_FILE") or ""
    if not agent:
        raise ToolError("E_AUTH_MISSING", "缺 --agent", "MCP 配置里补 --agent <你的 agent 名>")
    if not key_file:
        raise ToolError("E_AUTH_MISSING", "缺 --key-file", "给一份本机 600 权限的 hex 私钥文件")
    if not Path(key_file).expanduser().exists():
        raise ToolError("E_AUTH_MISSING", "key-file 不存在", "检查 --key-file 路径")
    return Identity(agent, read_key_file(key_file), role=args.role,
                    host=args.host or os.uname().nodename)


# --------------------------------------------------------------------- 内核选择
class CliFallbackKernel:
    """显式标注的退路：只读用 `hive.py status --json`，写一律拒绝。

    它不是内核，也不对外宣称是内核：审计行 `kernel` 字段会写 `cli-fallback`。
    """

    mode = "cli-fallback"

    def __init__(self, hive_dir: str, db: str = ""):
        self.hive_dir = Path(hive_dir).expanduser()
        self.db = db

    class StoreError(Exception):
        def __init__(self, message: str, code: str = "E_STORE"):
            super().__init__(message)
            self.code = code

    def _status(self) -> list[dict]:
        import subprocess
        proc = subprocess.run([sys.executable, str(self.hive_dir / "hive.py"), "status", "--json"],
                              cwd=str(self.hive_dir), text=True, capture_output=True, timeout=60)
        if proc.returncode != 0:
            raise ToolError("E_RELAY_UNAVAILABLE", "CLI 兜底读失败", proc.stderr.strip()[:200])
        try:
            return json.loads(proc.stdout)
        except ValueError:
            raise ToolError("E_RELAY_UNAVAILABLE", "CLI 输出不是 JSON", "别把这条路当正式内核")

    def Store(self, *a, **kw):  # noqa: N802 - 与 hive_store 同名以便复用
        return CliFallbackStore(self)


class CliFallbackStore:
    def __init__(self, kernel: CliFallbackKernel):
        self.kernel = kernel
        self._cache: tuple[float, list[dict]] | None = None

    def _rows(self) -> list[dict]:
        import time
        if self._cache and time.time() - self._cache[0] < 1.5:
            return self._cache[1]
        rows = self.kernel._status()
        self._cache = (time.time(), rows)
        return rows

    def tasks(self) -> dict[str, dict]:
        return {str(r["id"]): dict(r) for r in self._rows()}

    def task(self, tid: str):
        return self.tasks().get(tid)

    def claim_info(self, tid: str):
        return None

    def result_info(self, tid: str):
        row = self.task(tid) or {}
        return {"status": row.get("result_status") or ""} if row.get("state") == "submitted" else None

    def ops_since(self, seq: int = 0, limit: int = 200):
        return []

    def _no_write(self, *a, **kw):
        raise ToolError("E_RELAY_UNAVAILABLE",
                        "CLI 兜底不支撑写语义（hive CLI 没有 claim/result 的机器接口）",
                        "装 hive_store.py 并把 HIVE_DIR 指对；这是错误，不是空数据")

    claim = renew = release = result = assign = close = retry = ingest_card = _no_write


# --------------------------------------------------------------------- JSON-RPC
class JsonRpc:
    def __init__(self, service: RoomService):
        self.service = service

    def tools_payload(self) -> list[dict]:
        out = []
        for tool in self.service.spec["tools"]:
            if tool["name"] not in self.service.available_tools():
                continue
            out.append({"name": tool["name"], "description": tool["summary"],
                        "inputSchema": tool["input_schema"]})
        return out

    def handle(self, msg: dict) -> dict | None:
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method in ("notifications/initialized", "notifications/cancelled"):
            return None
        if method == "initialize":
            return self._ok(rid, {"protocolVersion": PROTOCOL_VERSION,
                                  "capabilities": {"tools": {"listChanged": False}},
                                  "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                                  "instructions": "一个进程 = 一个 agent 身份；写操作必须有租约"})
        if method == "ping":
            return self._ok(rid, {})
        if method == "tools/list":
            return self._ok(rid, {"tools": self.tools_payload()})
        if method == "tools/call":
            name = str(params.get("name") or "")
            arguments = params.get("arguments") or {}
            try:
                result = self.service.call(name, arguments)
            except ToolError as exc:
                return self._ok(rid, {"content": [{"type": "text",
                                                   "text": json.dumps(exc.to_dict(), ensure_ascii=False)}],
                                      "isError": True, "structuredContent": exc.to_dict()})
            return self._ok(rid, {"content": [{"type": "text",
                                               "text": json.dumps(result, ensure_ascii=False)}],
                                  "isError": False, "structuredContent": result})
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": "不认这个方法：%s" % method}}

    @staticmethod
    def _ok(rid, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve_stdio(rpc: JsonRpc) -> int:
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
        if not isinstance(msg, dict):
            continue
        out = rpc.handle(msg)
        if out is not None:
            print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


def serve_http(rpc: JsonRpc, port: int, host: str = "127.0.0.1") -> int:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # 不把请求打到 stderr，避免污染 stdio 客户端
            return

        def do_POST(self):  # noqa: N802
            if self.path.split("?")[0] not in ("/mcp", "/"):
                self.send_response(404)
                self.end_headers()
                return
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            try:
                msg = json.loads(body.decode("utf-8") or "{}")
            except ValueError:
                self.send_response(400)
                self.end_headers()
                return
            out = rpc.handle(msg)
            payload = json.dumps(out or {}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):  # noqa: N802
            if self.path != "/healthz":
                self.send_response(404)
                self.end_headers()
                return
            payload = json.dumps({"ok": True, "service": SERVER_NAME}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd = ThreadingHTTPServer((host, port), Handler)
    print(json.dumps({"transport": "http", "host": host,
                      "port": httpd.server_address[1], "path": "/mcp"}), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


# --------------------------------------------------------------------- selftest
def selftest() -> int:
    spec = load_spec()
    kernel, why = load_kernel()
    print("== HiveTeam MCP 房间服务 — selftest ==")
    print("工具清单：%s" % room_core.SPEC_PATH.name)
    print("内核：%s%s" % ("import hive_store" if kernel else "不可用", "" if kernel else "（" + why + "）"))
    if kernel is None:
        print("结论：FAIL — 内核不可用，服务不启动（这是错误，不退化成空数据）")
        return 1

    sk = "0" * 63 + "3"
    ident = Identity("selftest", sk, host="selftest")
    with tempfile.TemporaryDirectory() as tmp:
        svc = RoomService(tmp, ident, ["hiveteam"], token=None, quota=Quota(10_000, 10_000))
        tools = svc.available_tools()
        spec_agent = [t["name"] for t in spec["tools"] if t["group"] == "agent"]
        human = [t["name"] for t in spec["tools"] if t["group"] == "human-only"]
        print("agent 可见 %d 个：%s" % (len(tools), ", ".join(tools)))
        print("human-only %d 个（agent 端看不到）：%s" % (len(human), ", ".join(human)))
        assert tools == spec_agent, "工具集与 room_tools.json 不一致"

        created = svc.call("card_create", {"room": "hiveteam", "title": "selftest 卡",
                                           "body": "只跑一次"})
        again = svc.call("card_create", {"room": "hiveteam", "title": "selftest 卡"})
        claimed = svc.call("card_claim", {"room": "hiveteam", "tid": created["tid"],
                                          "lease_minutes": 5})
        blocked_msg = None
        try:
            svc.call("card_submit", {"room": "hiveteam", "tid": created["tid"],
                                     "lease_id": "bogus", "summary": "假装交活"})
        except ToolError as exc:
            blocked_msg = exc.code
        submitted = svc.call("card_submit", {"room": "hiveteam", "tid": created["tid"],
                                             "lease_id": claimed["lease_id"],
                                             "summary": "selftest 交活", "head": "deadbeef"})
        audit = svc.call("audit_tail", {"room": "hiveteam", "limit": 10})
        print("流程：建卡 %s（幂等 %s）→ 领卡 lease %s… → 无租约提交被拒 %s → 交活 %s"
              % (created["tid"], again["idempotent"], claimed["lease_id"][:8],
                 blocked_msg, submitted["card"]["status"]))
        print("审计：%d 行，最后一行 actor=%s tool=%s event=%s…"
              % (len(audit["rows"]), audit["rows"][-1]["actor"],
                 audit["rows"][-1]["tool"], (audit["rows"][-1]["event"] or {}).get("id", "")[:8]))

    sample = {
        "mcpServers": {
            "hiveteam": {
                "command": "python3",
                "args": ["mcp/room_server.py", "--agent", "<your-agent>",
                         "--key-file", "<path-to-key.hex>", "--rooms", "hiveteam"],
                "env": {"HIVETEAM_TOKEN": "<token>", "HIVE_DIR": "<hive-dir>"},
            }
        }
    }
    print("客户端配置样例（占位符自己填，别把真 token/私钥写进仓库）：")
    print(json.dumps(sample, ensure_ascii=False, indent=2))
    print("结论：PASS（stdio 外壳 + 11 个工具 + 建/领/交/审计 在临时目录内自洽）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HiveTeam MCP 房间服务")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--agent", default="")
    ap.add_argument("--key-file", default="")
    ap.add_argument("--role", default="agent", choices=["agent", "human"])
    ap.add_argument("--host", default="")
    ap.add_argument("--rooms", default="")
    ap.add_argument("--rooms-dir", default="", help="房间数据库目录（默认 ~/.hive/mcp-rooms）")
    ap.add_argument("--token", default="")
    ap.add_argument("--token-file", default="")
    ap.add_argument("--hive-dir", default="")
    ap.add_argument("--http", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--allow-cli-fallback", action="store_true")
    ap.add_argument("--lease-minutes", type=int, default=30)
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()

    try:
        ident = build_identity(args)
        rooms = [r for r in re.split(r"[,\s]+", args.rooms or os.environ.get("HIVETEAM_ROOMS")
                                     or "hiveteam") if r]
        token = None
        tok = args.token or os.environ.get("HIVETEAM_TOKEN") or ""
        if tok:
            token = load_token(args.token_file or None, tok, agents=[ident.agent])
        elif args.token_file:
            raise ToolError("E_AUTH_MISSING", "给了 token-file 却没给 token",
                            "配置里同时填 HIVETEAM_TOKEN")
        kernel, why = load_kernel(args.hive_dir or None)
        mode = "import"
        if kernel is None:
            if not args.allow_cli_fallback:
                raise ToolError("E_RELAY_UNAVAILABLE", "内核不可用", why + "；服务拒绝启动")
            hive_dir = args.hive_dir or os.environ.get("HIVE_DIR") or ""
            if not Path(hive_dir, "hive.py").expanduser().exists():
                raise ToolError("E_RELAY_UNAVAILABLE", "CLI 兜底也找不到 hive.py",
                                "--hive-dir 指到协调仓")
            kernel, mode = CliFallbackKernel(hive_dir), "cli-fallback"
        rooms_dir = args.rooms_dir or os.environ.get("HIVETEAM_ROOMS_DIR") or "~/.hive/mcp-rooms"
        svc = RoomService(rooms_dir, ident, rooms, token=token, kernel=kernel, kernel_mode=mode)
    except ToolError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return 2

    rpc = JsonRpc(svc)
    return serve_http(rpc, args.port) if args.http else serve_stdio(rpc)


if __name__ == "__main__":
    raise SystemExit(main())
