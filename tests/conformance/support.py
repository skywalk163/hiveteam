# -*- coding: utf-8 -*-
"""Conformance Kit 的公共脚手架：临时仓库 / 临时房间库 / 演示密钥 / 起停 server。

口径：**全程离线**——临时目录、确定性演示密钥（sha256 派生，非生产），不连任何外部服务。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "examples" / "mcp"))
sys.path.insert(0, str(ROOT / "scripts"))

import jsonrpc_min  # noqa: E402
import room_core  # noqa: E402

KEY_SK = "0" * 63 + "5"


def hive_dir() -> Path:
    kernel, _ = room_core.load_kernel()
    if kernel is None:
        raise RuntimeError("hive_store 不可用：conformance 必须在仓库根或有 HIVE_DIR 的位置跑")
    return Path(kernel.__file__).parent


def demo_key(label: str) -> str:
    digest = hashlib.sha256(("hiveteam-conformance-" + label).encode()).hexdigest()
    return digit_to_valid_sk(digest)


def digit_to_valid_sk(digest: str) -> str:
    import hashlib as _h
    while True:
        if int(digest, 16) == 0:
            digest = "0" * 63 + "1"
        # 演示密钥只求稳定，不追求密码学强度边界
        return digest[:64]


class Env:
    """一次套件运行用到的全部临时物：仓库、房间库、密钥、产物目录。"""

    def __init__(self, tmp: Path):
        self.tmp = Path(tmp)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("# conformance demo repo\n", encoding="utf-8")
        self._git("-c", "user.name=conformance", "-c", "user.email=c@c", "add", "-A")
        self._git("-c", "user.name=conformance", "-c", "user.email=c@c", "commit", "-q", "-m", "init")
        self.rooms = self.tmp / "rooms"
        self.artifacts = self.tmp / "artifacts"
        self.wt = self.tmp / "wt"
        self.key_a = self.tmp / "a.hex"
        self.key_b = self.tmp / "b.hex"
        self.key_a.write_text(demo_key("a"), encoding="utf-8")
        self.key_b.write_text(demo_key("b"), encoding="utf-8")
        self.hive = hive_dir()

    def _git(self, *args: str):
        return subprocess.run(["git"] + list(args), cwd=str(self.repo), text=True,
                              capture_output=True, timeout=60, check=True)

    # ---- server
    def server_cmd(self, agent: str = "conf-client", key: Path | None = None,
                   rooms: str = "hiveteam", extra: list[str] | None = None) -> list[str]:
        cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", agent,
               "--key-file", str(key or self.key_a), "--rooms", rooms,
               "--rooms-dir", str(self.rooms), "--hive-dir", str(self.hive)]
        return cmd + list(extra or [])

    def client(self, agent: str = "conf-client", key: Path | None = None,
               rooms: str = "hiveteam", extra: list[str] | None = None):
        return jsonrpc_min.StdioClient(self.server_cmd(agent, key, rooms, extra),
                                       cwd=str(ROOT), env={"HIVE_DIR": str(self.hive)})

    # ---- 常用动作
    def create_card(self, client, title: str, body: str = "") -> str:
        return client.call("card_create", {"room": "hiveteam", "title": title, "body": body})["tid"]

    def card(self, client, tid: str) -> dict:
        return client.call("room_get", {"room": "hiveteam", "tid": tid})["card"]

    # ---- CLI
    def join_args(self, *extra: str, adapter: str = "fake", agent: str = "conf-cli") -> list[str]:
        return [sys.executable, str(ROOT / "cli" / "join.py"), "--adapter", adapter,
                "--agent", agent, "--key-file", str(self.key_a), "--rooms", "hiveteam",
                "--rooms-dir", str(self.rooms), "--repo", str(self.repo),
                "--worktree-dir", str(self.wt), "--artifacts-dir", str(self.artifacts),
                "--hive-dir", str(self.hive)] + list(extra)

    def run_join(self, *extra: str, adapter: str = "fake", agent: str = "conf-cli",
                 env_extra: dict | None = None, timeout: int = 240):
        env = dict(os.environ, HIVE_DIR=str(self.hive), PATH=os.environ.get("PATH", "/usr/bin:/bin"))
        env.update(env_extra or {})
        return subprocess.run(self.join_args(*extra, adapter=adapter, agent=agent),
                              cwd=str(ROOT), text=True,
                              capture_output=True, timeout=timeout, env=env)

    def audit_rows(self, room: str = "hiveteam") -> list[dict]:
        path = self.rooms / "rooms" / room / "audit.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]

    def events(self, room: str = "hiveteam") -> list[dict]:
        path = self.rooms / "rooms" / room / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def last_json_line(text: str) -> dict:
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return {}


def wait_for_marker(path: Path, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            return True
        time.sleep(0.02)
    return False
