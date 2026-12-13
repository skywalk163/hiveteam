# -*- coding: utf-8 -*-
"""T-0829：客户端接入包的契约。

判据（对应卡面「完成标准」）：
  ① `python3 scripts/mcp_demo.py --selftest` 与 `bash scripts/mcp_demo.sh --selftest` 同判据同退出码；
  ② 至少一种客户端配置完成真实握手与工具调用（stdio_client 建/领/交/读全链路）；
  ③ 三种配置片段都能被 `scripts/mcp_config_check.py` 判对错；
  ④ 五条错误路径各有结构化错误码、非零退出，没有静默成功；
  ⑤ examples/ 里搜不到真实 token、私钥、绝对家目录。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "examples" / "mcp"))

import jsonrpc_min  # noqa: E402
import room_core  # noqa: E402

DEMO = ROOT / "scripts" / "mcp_demo.py"
DEMO_SH = ROOT / "scripts" / "mcp_demo.sh"
CLIENT = ROOT / "examples" / "mcp" / "stdio_client.py"
HTTP_CLIENT = ROOT / "examples" / "mcp" / "http_client.py"
CONFIG_CHECK = ROOT / "scripts" / "mcp_config_check.py"

KEY_A = "0" * 63 + "7"
KEY_B = "0" * 63 + "9"


def hive_dir() -> Path:
    kernel, _ = room_core.load_kernel()
    if kernel is None:
        pytest.skip("hive_store 不可用（找不到 hive 协调仓）")
    return Path(kernel.__file__).parent


def env() -> dict:
    return dict(os.environ, HIVE_DIR=str(hive_dir()))


def make_key(tmp: Path, name: str, sk: str) -> Path:
    path = tmp / name
    path.write_text(sk, encoding="utf-8")
    return path


def run_client(args: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(CLIENT)] + args, cwd=str(ROOT),
                          text=True, capture_output=True, timeout=180, env=env(), **kw)


def worker_client(rooms_dir: Path, key: Path, *extra: str) -> list[str]:
    return ["--agent", "demo-worker", "--key-file", str(key), "--rooms", "hiveteam",
            "--rooms-dir", str(rooms_dir)] + list(extra)


# ---------------------------------------------------------------- ① demo 双入口
def test_demo_selftest_via_python():
    proc = subprocess.run([sys.executable, str(DEMO), "--selftest"], cwd=str(ROOT),
                          text=True, capture_output=True, timeout=180, env=env())
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "结论：PASS" in proc.stdout
    for step in ("① 握手", "② 建卡", "④ worker 领卡", "⑥ worker 交活", "⑧ 客户端读回", "⑨ 审计"):
        assert step in proc.stdout, "demo 少了一步：" + step
    assert "被拒 E_NO_LEASE" in proc.stdout and "被拒 E_CONFLICT" in proc.stdout


def test_demo_selftest_via_shell_same_exit_code():
    py = subprocess.run([sys.executable, str(DEMO), "--selftest"], cwd=str(ROOT),
                        text=True, capture_output=True, timeout=180, env=env())
    sh = subprocess.run(["bash", str(DEMO_SH), "--selftest"], cwd=str(ROOT),
                        text=True, capture_output=True, timeout=180, env=env())
    assert sh.returncode == py.returncode == 0
    assert "结论：PASS" in sh.stdout


# ---------------------------------------------------------------- ② 真实握手（stdio）
def test_stdio_client_full_roundtrip(tmp_path):
    rooms_dir = tmp_path / "rooms"
    key_a = make_key(tmp_path, "a.hex", KEY_A)
    key_b = make_key(tmp_path, "b.hex", KEY_B)

    created = run_client(["--agent", "demo-client", "--key-file", str(key_a),
                          "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir),
                          "--create", "客户端建的卡", "--body", "来自 examples/mcp/stdio_client.py"])
    assert created.returncode == 0, created.stderr
    tid = json.loads(created.stdout)["tid"]

    listed = run_client(["--agent", "demo-client", "--key-file", str(key_a),
                         "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir), "--list"])
    assert "card_approve" not in listed.stdout, "agent 端不该看到人类审批工具"

    claimed = run_client(worker_client(rooms_dir, key_b, "--claim", tid))
    assert claimed.returncode == 0, claimed.stderr
    lease = json.loads(claimed.stdout)["lease_id"]

    submitted = run_client(worker_client(rooms_dir, key_b, "--submit", tid,
                                         "--lease", lease, "--summary", "worker 交付"))
    assert submitted.returncode == 0, submitted.stderr
    assert json.loads(submitted.stdout)["card"]["status"] == "submitted"

    got = run_client(["--agent", "demo-client", "--key-file", str(key_a),
                      "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir), "--get", tid])
    assert got.returncode == 0, got.stderr
    card = json.loads(got.stdout)["card"]
    assert card["status"] == "submitted"
    assert card["result"]["payload"]["text"] == "worker 交付"

    audit = run_client(["--agent", "demo-client", "--key-file", str(key_a),
                        "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir), "--audit"])
    assert json.loads(audit.stdout)["rows"], "审计为空"


def test_jsonrpc_min_library_handshake(tmp_path):
    key = make_key(tmp_path, "a.hex", KEY_A)
    cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "lib-agent",
           "--key-file", str(key), "--rooms", "hiveteam", "--rooms-dir", str(tmp_path / "rooms")]
    with jsonrpc_min.StdioClient(cmd, cwd=str(ROOT), env={"HIVE_DIR": str(hive_dir())}) as client:
        init = client.initialize()
        assert init["protocolVersion"]
        assert [t["name"] for t in client.tools()][0] == "hiveteam_whoami"
        who = client.call("hiveteam_whoami", {})
        assert who["agent"] == "lib-agent" and who["kernel"] == "import"


def test_jsonrpc_min_raises_structured_error(tmp_path):
    key = make_key(tmp_path, "a.hex", KEY_A)
    cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "lib-agent",
           "--key-file", str(key), "--rooms", "hiveteam", "--rooms-dir", str(tmp_path / "rooms")]
    with jsonrpc_min.StdioClient(cmd, cwd=str(ROOT), env={"HIVE_DIR": str(hive_dir())}) as client:
        client.initialize()
        tid = client.call("card_create", {"room": "hiveteam", "title": "没租约"})["tid"]
        with pytest.raises(jsonrpc_min.McpError) as exc:
            client.call("card_submit", {"room": "hiveteam", "tid": tid, "summary": "硬来"})
        assert exc.value.code == "E_NO_LEASE"
        text = client.call_text("room_get", {"room": "hiveteam", "tid": tid})
        assert '"status": "ready"' in text.replace(" ", " ") or "ready" in text


def test_http_client_against_running_server(tmp_path):
    key = make_key(tmp_path, "a.hex", KEY_A)
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "http-agent",
         "--key-file", str(key), "--rooms", "hiveteam", "--rooms-dir", str(tmp_path / "rooms"),
         "--http", "--port", "0"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env())
    try:
        info = json.loads(proc.stdout.readline())
        url = "http://127.0.0.1:%d/mcp" % info["port"]
        assert jsonrpc_min.HttpClient.health(url)["ok"] is True
        cli = subprocess.run([sys.executable, str(HTTP_CLIENT), "--url", url, "--whoami"],
                             cwd=str(ROOT), text=True, capture_output=True, timeout=60, env=env())
        assert cli.returncode == 0, cli.stderr
        assert json.loads(cli.stdout)["agent"] == "http-agent"
    finally:
        proc.kill()
        proc.wait(timeout=5)


# ---------------------------------------------------------------- ③ 配置片段
def test_three_configs_pass_check():
    files = sorted((ROOT / "examples" / "mcp" / "config").glob("*.json"))
    assert len(files) == 3, "三种客户端配置片段要齐：%s" % [f.name for f in files]
    proc = subprocess.run([sys.executable, str(CONFIG_CHECK)] + [str(f) for f in files],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "结论：PASS（3/3 通过）" in proc.stdout


def test_config_check_catches_bad_configs(tmp_path):
    good = json.loads((ROOT / "examples" / "mcp" / "config" / "claude_desktop.json").read_text(encoding="utf-8"))
    bad_abs = json.loads(json.dumps(good))
    bad_abs["mcpServers"]["hiveteam"]["args"][0] = "/Users/someone/hiveteam/mcp/room_server.py"
    bad_abs["mcpServers"]["hiveteam"]["args"][3] = KEY_A  # 真实密钥
    p1 = tmp_path / "bad.json"
    p1.write_text(json.dumps(bad_abs), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(CONFIG_CHECK), str(p1)],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=60)
    assert proc.returncode == 1
    assert "R4" in proc.stdout and "R5" in proc.stdout

    p2 = tmp_path / "bad2.json"
    p2.write_text(json.dumps({"mcpServers": {"x": {"command": "python3"}}}), encoding="utf-8")
    proc2 = subprocess.run([sys.executable, str(CONFIG_CHECK), str(p2)],
                           cwd=str(ROOT), text=True, capture_output=True, timeout=60)
    assert proc2.returncode == 1 and "R2" in proc2.stdout


def test_config_check_json_mode():
    files = [str(f) for f in sorted((ROOT / "examples" / "mcp" / "config").glob("*.json"))]
    proc = subprocess.run([sys.executable, str(CONFIG_CHECK), "--json"] + files, cwd=str(ROOT),
                          text=True, capture_output=True, timeout=60)
    doc = json.loads(proc.stdout)
    assert doc["ok"] is True and len(doc["files"]) == 3


# ---------------------------------------------------------------- ④ 五条错误路径
def test_error_token_invalid(tmp_path):
    rooms_dir = tmp_path / "rooms"
    key = make_key(tmp_path, "a.hex", KEY_A)
    tokens = tmp_path / "tokens.json"
    tokens.write_text(json.dumps({"tokens": [{"token": "tok-good", "agent": "*",
                                              "rooms": ["*"], "scopes": ["*"]}]}), encoding="utf-8")
    cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "a-agent",
           "--key-file", str(key), "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir),
           "--token-file", str(tokens), "--token", "tok-bogus"]
    proc = subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True, timeout=90,
                          input="", env=env())
    assert proc.returncode == 2
    assert json.loads(proc.stderr.strip().splitlines()[-1])["code"] == "E_TOKEN_INVALID"


def test_error_relay_unavailable(tmp_path):
    key = make_key(tmp_path, "a.hex", KEY_A)
    cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "a-agent",
           "--key-file", str(key), "--rooms", "hiveteam", "--rooms-dir", str(tmp_path / "rooms"),
           "--hive-dir", str(tmp_path / "no-such-hive")]
    proc = subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True, timeout=90,
                          input="", env={"HIVE_DIR": ""})
    assert proc.returncode == 2
    err = json.loads(proc.stderr.strip().splitlines()[-1])
    assert err["code"] == "E_RELAY_UNAVAILABLE" and "hive_store" in err["hint"]


def test_error_contract_violation(tmp_path):
    rooms_dir = tmp_path / "rooms"
    key_a = make_key(tmp_path, "a.hex", KEY_A)
    key_b = make_key(tmp_path, "b.hex", KEY_B)
    tid = json.loads(run_client(["--agent", "demo-client", "--key-file", str(key_a),
                                 "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir),
                                 "--create", "证据卡"]).stdout)["tid"]
    lease = json.loads(run_client(worker_client(rooms_dir, key_b, "--claim", tid)).stdout)["lease_id"]
    # 绝对路径的 ref 触发契约违规：走一遍 room_core 的 HTTP 无关层，避免 CLI 没暴露 evidence
    sys.path.insert(0, str(ROOT / "mcp"))
    ident = room_core.Identity("demo-worker", KEY_B, host="test")
    svc = room_core.RoomService(rooms_dir, ident, ["hiveteam"], quota=room_core.Quota(10_000, 10_000))
    with pytest.raises(room_core.ToolError) as exc:
        svc.call("card_evidence", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                   "kind": "file", "ref": "/Users/x/out.log"})
    assert exc.value.code == "E_CONTRACT_VIOLATION"
    ok = svc.call("card_evidence", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                    "kind": "file", "ref": "docs/x.md"})
    assert ok["evidence"]["ref"] == "docs/x.md"


def test_error_lease_expired(tmp_path):
    rooms_dir = tmp_path / "rooms"
    key_a = make_key(tmp_path, "a.hex", KEY_A)
    key_b = make_key(tmp_path, "b.hex", KEY_B)
    tid = json.loads(run_client(["--agent", "demo-client", "--key-file", str(key_a),
                                 "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir),
                                 "--create", "过期租约"]).stdout)["tid"]
    lease = json.loads(run_client(worker_client(rooms_dir, key_b, "--claim", tid)).stdout)["lease_id"]
    db = rooms_dir / "rooms" / "hiveteam" / "store.db"
    with sqlite3.connect(str(db)) as conn:  # 直接把租约拨到过去，模拟「忘了续」
        conn.execute("UPDATE claims SET lease_until=? WHERE task_id=?", (time.time() - 60, tid))
        conn.commit()
    proc = run_client(worker_client(rooms_dir, key_b, "--submit", tid,
                                    "--lease", lease, "--summary", "过期了还交"))
    assert proc.returncode == 3, proc.stderr
    err = json.loads(proc.stderr)
    assert err["code"] == "E_NO_LEASE"
    assert "过期" in err["message"]
    got = json.loads(run_client(["--agent", "demo-client", "--key-file", str(key_a),
                                 "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir),
                                 "--get", tid]).stdout)["card"]
    assert got["status"] == "ready", "过期租约的提交不该把卡推进"
    assert got["result"] is None


def test_error_duplicate_submit_conflict(tmp_path):
    rooms_dir = tmp_path / "rooms"
    key_a = make_key(tmp_path, "a.hex", KEY_A)
    key_b = make_key(tmp_path, "b.hex", KEY_B)
    tid = json.loads(run_client(["--agent", "demo-client", "--key-file", str(key_a),
                                 "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir),
                                 "--create", "重复提交"]).stdout)["tid"]
    lease = json.loads(run_client(worker_client(rooms_dir, key_b, "--claim", tid)).stdout)["lease_id"]
    assert run_client(worker_client(rooms_dir, key_b, "--submit", tid,
                                    "--lease", lease, "--summary", "第一份")).returncode == 0
    dup = run_client(worker_client(rooms_dir, key_b, "--submit", tid,
                                   "--lease", lease, "--summary", "第二份"))
    assert dup.returncode == 3, dup.stderr
    assert json.loads(dup.stderr)["code"] == "E_CONFLICT"


# ---------------------------------------------------------------- ⑤ 不落敏感信息
def test_examples_have_no_secrets_or_absolute_paths():
    allowed = {".json", ".py", ".md", ".sh"}
    for path in sorted((ROOT / "examples" / "mcp").rglob("*")):
        if not path.is_file() or path.suffix not in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        assert "/Users/" not in text, "%s 写了绝对家目录" % path.name
        assert not re.search(r"nsec1[0-9a-z]{10,}", text, re.I), "%s 出现 nsec" % path.name
        assert not re.search(r"\b[0-9a-fA-F]{64}\b", text), "%s 出现 64 位 hex（疑似私钥）" % path.name
        assert not re.search(r"\b[A-Za-z0-9_\-]{32,}\b", text), "%s 出现疑似真实 token" % path.name
