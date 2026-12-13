#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""最小 MCP 客户端（零第三方依赖）。给「没看过这个仓库的人」当起点。

只做 MCP 的最小子集：initialize → tools/list → tools/call，走换行分隔的 JSON-RPC。
上层的 `stdio_client.py` / `http_client.py` 都基于它；`scripts/mcp_demo.py` 也用它。

用法（库）：
    from jsonrpc_min import StdioClient, McpError
    with StdioClient(["python3", "mcp/room_server.py", "--agent", "a", "--key-file", "k.hex"]) as c:
        print(c.tools())
        print(c.call("hiveteam_whoami", {}))
"""

from __future__ import annotations

import json
import subprocess
import urllib.request


class McpError(Exception):
    """工具层错误：code 是机器可读的（见 room_tools.json 的 errors 表）。"""

    def __init__(self, payload: dict):
        self.payload = dict(payload or {})
        self.code = str(self.payload.get("code") or "E_UNKNOWN")
        self.hint = str(self.payload.get("hint") or "")
        super().__init__("%s：%s（%s）" % (self.code, self.payload.get("message") or "", self.hint))


class RpcError(Exception):
    """协议层错误（-32601 之类），跟工具错误分开，别混成一个。"""


class BaseClient:
    protocol_version = "2024-11-05"

    def __init__(self, client_name: str = "jsonrpc-min"):
        self.client_name = client_name
        self._next_id = 1
        self.server_info: dict = {}

    # 子类实现
    def _send(self, msg: dict) -> None:
        raise NotImplementedError

    def _recv(self) -> dict:
        raise NotImplementedError

    # 协议
    def _req(self, method: str, params: dict | None = None) -> dict:
        rid = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        msg = self._recv()
        if msg.get("error"):
            err = msg["error"]
            raise RpcError("%s（%s）" % (err.get("message"), err.get("code")))
        if msg.get("id") not in (rid, None):
            raise RpcError("响应 id 与请求不对应：%r != %r" % (msg.get("id"), rid))
        return msg.get("result") or {}

    def _notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def initialize(self) -> dict:
        out = self._req("initialize", {"protocolVersion": self.protocol_version,
                                       "capabilities": {},
                                       "clientInfo": {"name": self.client_name, "version": "0.1"}})
        self.server_info = out.get("serverInfo") or {}
        self._notify("notifications/initialized")
        return out

    def tools(self) -> list[dict]:
        return (self._req("tools/list") or {}).get("tools") or []

    def call(self, name: str, arguments: dict | None = None) -> dict:
        out = self._req("tools/call", {"name": name, "arguments": arguments or {}})
        if out.get("isError"):
            raise McpError(out.get("structuredContent") or {})
        return out.get("structuredContent") or {}

    def call_text(self, name: str, arguments: dict | None = None) -> str:
        out = self._req("tools/call", {"name": name, "arguments": arguments or {}})
        blocks = out.get("content") or []
        return blocks[0].get("text") if blocks else ""


class StdioClient(BaseClient):
    """起一个本地进程当 MCP server（stdio）。"""

    def __init__(self, command: list[str], cwd: str | None = None, env: dict | None = None,
                 client_name: str = "jsonrpc-min"):
        super().__init__(client_name)
        self.command = list(command)
        self.cwd = cwd
        self.env = env
        self.proc: subprocess.Popen | None = None

    def start(self) -> "StdioClient":
        import os
        self.proc = subprocess.Popen(self.command, cwd=self.cwd, env=dict(os.environ, **(self.env or {})),
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        return self

    def __enter__(self) -> "StdioClient":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def _send(self, msg: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _recv(self) -> dict:
        assert self.proc and self.proc.stdout
        line = self.proc.stdout.readline()
        if not line:
            err = (self.proc.stderr.read() if self.proc.stderr else "") or ""
            raise RpcError("server 提前退出：" + err.strip()[:300])
        return json.loads(line)

    def close(self) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        self.proc.kill()
        self.proc.wait(timeout=5)


class HttpClient(BaseClient):
    """打一个已经在跑的 `--http` 服务（POST /mcp）。"""

    def __init__(self, url: str = "http://127.0.0.1:8765/mcp", timeout: float = 15.0,
                 client_name: str = "jsonrpc-min-http"):
        super().__init__(client_name)
        self.url = url
        self.timeout = timeout
        self._pending: list[dict] = []

    def _send(self, msg: dict) -> None:
        req = urllib.request.Request(self.url, data=json.dumps(msg, ensure_ascii=False).encode(),
                                     headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = resp.read().decode()
        if "id" in msg:  # 通知帧服务端不回体，别把它塞进队列
            self._pending.append(json.loads(body or "{}"))

    def _recv(self) -> dict:
        return self._pending.pop(0)

    @staticmethod
    def health(url: str) -> dict:
        base = url.rsplit("/", 1)[0]
        with urllib.request.urlopen(base + "/healthz", timeout=10) as resp:
            return json.loads(resp.read().decode())
