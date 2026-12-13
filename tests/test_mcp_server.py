# -*- coding: utf-8 -*-
"""T-0828：MCP 房间服务的行为契约。

钉的是卡片判据，不是覆盖率：
  ① tools/list 与 room_tools.json 一一对应（不多不少，human-only 不出现）；
  ② 跨 agent 领卡 / 提交被拒；租约过期 / lease_id 不符报 E_NO_LEASE；
  ③ 重复建卡幂等；重复提交不同内容 → E_CONFLICT；
  ④ relay/内核不可用 → 结构化错误，不返回空数据冒充正常；
  ⑤ 每个写操作的事件签名可验，篡改可检出；审计能还原一次完整调用；
  ⑥ 审计与事件里不出现 token / 私钥 / 绝对家目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))

import nostr_sign as ns  # noqa: E402
import room_core  # noqa: E402
import room_server  # noqa: E402
from room_core import Identity, Quota, RoomService, ToolError, load_kernel, load_token  # noqa: E402

SPEC = json.loads((ROOT / "mcp" / "room_tools.json").read_text(encoding="utf-8"))
AGENT_TOOLS = [t["name"] for t in SPEC["tools"] if t["group"] == "agent"]

SK_A = hashlib.sha256(b"agent-a").hexdigest()
SK_B = hashlib.sha256(b"agent-b").hexdigest()
SK_H = hashlib.sha256(b"human").hexdigest()


def make_service(tmp_path, sk=SK_A, agent="agent-a", role="agent", token=None, quota=None,
                 rooms=("hiveteam",)):
    ident = Identity(agent, sk, role=role, host="test")
    return RoomService(tmp_path, ident, list(rooms), token=token,
                       quota=quota or Quota(10_000, 10_000))


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture()
def svc(tmp_path):
    return make_service(tmp_path)


@pytest.fixture()
def room_dir(svc):
        return svc._room_dir("hiveteam")


# ---------------------------------------------------------------- ① 工具集
def test_jsonrpc_tools_list_matches_spec(svc):
    rpc = room_server.JsonRpc(svc)
    out = rpc.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = [t["name"] for t in out["result"]["tools"]]
    assert names == AGENT_TOOLS, "tools/list 与清单不一致"
    assert "card_approve" not in names, "human-only 工具出现在 agent 的 tools/list 里"
    spec_by_name = {t["name"]: t for t in SPEC["tools"]}
    for tool in out["result"]["tools"]:
        assert tool["inputSchema"] == spec_by_name[tool["name"]]["input_schema"]


def test_human_role_sees_approve(svc, tmp_path):
    human = make_service(tmp_path, sk=SK_H, agent="skywalk", role="human")
    assert "card_approve" in human.available_tools()
    assert "card_approve" not in svc.available_tools()


def test_initialize_and_ping(svc):
    rpc = room_server.JsonRpc(svc)
    init = rpc.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})["result"]
    assert init["serverInfo"]["name"] == "hiveteam-room"
    assert init["capabilities"]["tools"]["listChanged"] is False
    assert rpc.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}
    assert rpc.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    bad = rpc.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})
    assert bad["error"]["code"] == -32601


# ---------------------------------------------------------------- ② 身份与租约边界
def test_other_agent_cannot_claim_held_card(svc, tmp_path):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "被占的卡"})["tid"]
    svc.call("card_claim", {"room": "hiveteam", "tid": tid, "lease_minutes": 10})
    other = make_service(tmp_path, sk=SK_B, agent="agent-b")
    with pytest.raises(ToolError) as exc:
        other.call("card_claim", {"room": "hiveteam", "tid": tid})
    assert exc.value.code == "E_LEASE_HELD"


def test_other_agent_cannot_submit_someone_elses_card(svc, tmp_path):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "别人的卡"})["tid"]
    claim = svc.call("card_claim", {"room": "hiveteam", "tid": tid})
    other = make_service(tmp_path, sk=SK_B, agent="agent-b")
    with pytest.raises(ToolError) as exc:
        other.call("card_submit", {"room": "hiveteam", "tid": tid,
                                   "lease_id": claim["lease_id"], "summary": "替别人交活"})
    assert exc.value.code == "E_LEASE_HELD"
    # 别人的卡状态没变
    assert svc.call("room_get", {"room": "hiveteam", "tid": tid})["card"]["status"] == "claimed"


def test_no_lease_submit_is_refused_not_faked(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "没租约"})["tid"]
    with pytest.raises(ToolError) as exc:
        svc.call("card_submit", {"room": "hiveteam", "tid": tid, "summary": "无租约交活"})
    assert exc.value.code == "E_NO_LEASE"
    assert svc.call("room_get", {"room": "hiveteam", "tid": tid})["card"]["status"] == "ready"
    assert svc.store("hiveteam").result_info(tid) is None, "无租约提交竟然写了结果"


def test_wrong_lease_id_is_refused(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "租约对不上"})["tid"]
    svc.call("card_claim", {"room": "hiveteam", "tid": tid})
    with pytest.raises(ToolError) as exc:
        svc.call("card_submit", {"room": "hiveteam", "tid": tid,
                                 "lease_id": "0" * 32, "summary": "假租约"})
    assert exc.value.code == "E_NO_LEASE"


def test_old_process_cannot_act_as_new_identity(svc, tmp_path):
    """请求里塞 agent/pubkey 都改不动进程身份（伪造 actor 无效）。"""
    out = svc.call("card_create", {"room": "hiveteam", "title": "伪造身份", "agent": "agent-b",
                                   "pubkey": "f" * 64})
    assert out["card"]["owner"] == "" or out["card"]["owner"] == "agent-a"
    who = svc.call("hiveteam_whoami", {})
    assert who["agent"] == "agent-a"
    events = read_jsonl(svc._room_dir("hiveteam") / "events.jsonl")
    assert events[-1]["pubkey"] == svc.identity.pubkey != "f" * 64


def test_agent_mismatch_token_rejected(tmp_path):
    book = {"tokens": [{"token": "tok-a", "agent": "agent-z", "rooms": ["*"], "scopes": ["*"]}]}
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps(book), encoding="utf-8")
    with pytest.raises(ToolError) as exc:
        load_token(str(path), "tok-a", agents=["agent-a"])
    assert exc.value.code == "E_TOKEN_INVALID"


# ---------------------------------------------------------------- ③ 幂等 / 冲突
def test_duplicate_card_create_is_idempotent(svc):
    a = svc.call("card_create", {"room": "hiveteam", "title": "同一张"})
    b = svc.call("card_create", {"room": "hiveteam", "title": "同一张"})
    assert a["tid"] == b["tid"] and b["idempotent"] is True
    c = svc.call("card_create", {"room": "hiveteam", "title": "另一张"})
    assert c["tid"] != a["tid"] and c["idempotent"] is False


def test_same_submit_twice_is_idempotent_different_is_conflict(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "重复提交"})["tid"]
    lease = svc.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
    first = svc.call("card_submit", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                     "summary": "结果一", "head": "abc"})
    assert first["card"]["status"] == "submitted"
    again = svc.call("card_submit", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                     "summary": "结果一", "head": "abc"})
    assert again["idempotent"] is True
    with pytest.raises(ToolError) as exc:
        svc.call("card_submit", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                 "summary": "换一份结果"})
    assert exc.value.code == "E_CONFLICT"


def test_block_requires_lease_and_records_reason(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "要阻塞"})["tid"]
    with pytest.raises(ToolError) as exc:
        svc.call("card_block", {"room": "hiveteam", "tid": tid, "reason": "没租约也阻塞"})
    assert exc.value.code == "E_NO_LEASE"
    lease = svc.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
    out = svc.call("card_block", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                  "reason": "缺 relay 地址"})
    assert out["card"]["status"] == "blocked"
    assert out["card"]["blocked_reason"] == "缺 relay 地址"


def test_evidence_rejects_absolute_path(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "证据"})["tid"]
    lease = svc.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
    with pytest.raises(ToolError) as exc:
        svc.call("card_evidence", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                   "kind": "file", "ref": "/Users/someone/out.log"})
    assert exc.value.code == "E_CONTRACT_VIOLATION"
    ok = svc.call("card_evidence", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                    "kind": "file", "ref": "docs/走查记录.md"})
    assert ok["evidence"]["sha256"]
    assert svc.call("room_get", {"room": "hiveteam", "tid": tid})["card"]["evidence"][0]["ref"] \
        == "docs/走查记录.md"


def test_card_await_cursor_advances(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "等变化"})["tid"]
    base = svc.call("audit_tail", {"room": "hiveteam"})["cursor"]
    svc.call("card_claim", {"room": "hiveteam", "tid": tid})
    out = svc.call("card_await", {"room": "hiveteam", "tid": tid, "cursor": base, "timeout_ms": 500})
    assert out["changed"] is True and out["cursor"] > base
    idle = svc.call("card_await", {"room": "hiveteam", "tid": tid, "cursor": out["cursor"],
                                   "timeout_ms": 100})
    assert idle["changed"] is False and idle["cursor"] == out["cursor"]


# ---------------------------------------------------------------- ④ 不可用 → 结构化错误
def test_missing_kernel_refuses_to_start(tmp_path, monkeypatch):
    monkeypatch.setattr(room_core, "load_kernel", lambda *a, **kw: (None, "找不到 hive_store.py"))
    with pytest.raises(ToolError) as exc:
        RoomService(tmp_path, Identity("agent-a", SK_A), ["hiveteam"], kernel=None,
                    quota=Quota(1000, 1000))
    assert exc.value.code == "E_RELAY_UNAVAILABLE"
    assert "hive_store" in exc.value.hint


def test_store_failure_is_error_not_empty_list(svc, monkeypatch):
    rpc = room_server.JsonRpc(svc)
    svc.emit_event("hiveteam", "card_create", "T-1001", {"x": 1})  # 让房间目录先存在

    def boom(*a, **kw):
        raise svc.kernel.StoreError("relay 断了", code="E_RELAY_UNAVAILABLE")

    monkeypatch.setattr(svc.kernel, "Store", boom)
    svc._stores.clear()
    out = rpc.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                      "params": {"name": "room_list", "arguments": {}}})
    assert out["result"]["isError"] is True
    assert out["result"]["structuredContent"]["code"] == "E_RELAY_UNAVAILABLE"
    assert "rooms" not in out["result"]["structuredContent"], "别用空列表冒充没数据"


def test_cli_fallback_writes_are_refused():
    kernel, _ = load_kernel()
    hive_dir = Path(kernel.__file__).parent
    fb = room_server.CliFallbackKernel(str(hive_dir))
    store = fb.Store()
    with pytest.raises(ToolError) as exc:
        store.claim("T-1", "a", 1, 5)
    assert exc.value.code == "E_RELAY_UNAVAILABLE"
    assert "不是空数据" in exc.value.hint


# ---------------------------------------------------------------- ⑤ 签名与审计
def test_every_write_event_signature_verifies(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "签名"})["tid"]
    lease = svc.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
    svc.call("card_evidence", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                               "kind": "note", "ref": "note-1"})
    svc.call("card_submit", {"room": "hiveteam", "tid": tid, "lease_id": lease, "summary": "交了"})
    events = read_jsonl(svc._room_dir("hiveteam") / "events.jsonl")
    assert len(events) == 4, "写操作数与事件数不一致"
    for ev in events:
        assert ev["kind"] == 45001
        assert ns.verify_hex(ev["pubkey"], ns.event_hash(ev), ev["sig"]), ev["id"]


def test_tampered_event_fails_verification(svc):
    svc.call("card_create", {"room": "hiveteam", "title": "篡改"})
    ev = read_jsonl(svc._room_dir("hiveteam") / "events.jsonl")[-1]
    assert ns.verify_hex(ev["pubkey"], ns.event_hash(ev), ev["sig"])
    bad = dict(ev, content="0" * 64)
    assert not ns.verify_hex(bad["pubkey"], ns.event_hash(bad), bad["sig"])


def test_audit_reconstructs_one_call(svc):
    params = {"room": "hiveteam", "title": "审计还原", "body": "正文"}
    out = svc.call("card_create", params)
    rows = read_jsonl(svc._room_dir("hiveteam") / "audit.jsonl")
    row = [r for r in rows if r["tool"] == "card_create"][-1]
    assert row["actor"] == "agent-a"
    assert row["pubkey"] == svc.identity.pubkey
    assert row["card"] == out["tid"]
    assert row["event_id"] == out["event_id"]
    assert row["params_sha256"] == room_core.sha256_text(
        json.dumps(params, ensure_ascii=False, sort_keys=True))
    events = {e["id"]: e for e in read_jsonl(svc._room_dir("hiveteam") / "events.jsonl")}
    assert row["event_id"] in events
    tail = svc.call("audit_tail", {"room": "hiveteam", "limit": 5})
    assert tail["rows"][-1]["event"]["id"] == out["event_id"]
    assert ns.verify_hex(tail["rows"][-1]["event"]["pubkey"],
                         ns.event_hash(events[out["event_id"]]),
                         tail["rows"][-1]["event"]["sig"])


def test_failed_call_is_audited_with_code(svc):
    tid = svc.call("card_create", {"room": "hiveteam", "title": "失败也留痕"})["tid"]
    with pytest.raises(ToolError):
        svc.call("card_submit", {"room": "hiveteam", "tid": tid, "summary": "无租约"})
    rows = read_jsonl(svc._room_dir("hiveteam") / "audit.jsonl")
    assert rows[-1]["tool"] == "card_submit" and rows[-1]["ok"] is False
    assert rows[-1]["code"] == "E_NO_LEASE"


# ---------------------------------------------------------------- ⑥ 不落敏感信息
def test_audit_and_events_never_contain_secrets_or_home_paths(svc):
    secret = "SECRET123"
    svc.call("card_create", {"room": "hiveteam", "title": "敏感",
                             "body": "token=%s nsec1xyz" % secret, "token": secret})
    for name in ("audit.jsonl", "events.jsonl"):
        raw = (svc._room_dir("hiveteam") / name).read_text(encoding="utf-8")
        assert secret not in raw, name + " 泄露了 token"
        assert "nsec1xyz" not in raw, name + " 泄露了私钥"
        assert "/Users/" not in raw, name + " 写了绝对家目录"
        assert str(svc.rooms_dir) not in raw


# ---------------------------------------------------------------- 鉴权与配额
def test_token_checks(tmp_path):
    with pytest.raises(ToolError) as exc:
        load_token(None, "")
    assert exc.value.code == "E_AUTH_MISSING"

    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"tokens": [
        {"token": "tok-ok", "agent": "*", "rooms": ["hiveteam"], "scopes": ["room:read"]},
        {"token": "tok-exp", "agent": "*", "rooms": ["*"], "scopes": ["*"], "expires_at": 1},
    ]}), encoding="utf-8")
    book = load_token(str(path), "tok-ok")
    book.check("room:read", "hiveteam")
    with pytest.raises(ToolError) as exc:
        book.check("card:claim", "hiveteam")
    assert exc.value.code == "E_SCOPE_DENIED" and exc.value.extra["need_scope"] == "card:claim"
    with pytest.raises(ToolError) as exc:
        book.check("room:read", "other-room")
    assert exc.value.code == "E_ROOM_DENIED"
    with pytest.raises(ToolError) as exc:
        load_token(str(path), "tok-exp")
    assert exc.value.code == "E_TOKEN_INVALID"
    assert load_token(None, "any-token").record["token"] == "any-token"


def test_token_is_enforced_by_service(tmp_path):
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps({"tokens": [
        {"token": "tok-read", "agent": "*", "rooms": ["hiveteam"], "scopes": ["room:read"]}]}),
        encoding="utf-8")
    svc = make_service(tmp_path / "rooms", token=load_token(str(path), "tok-read"))
    assert svc.call("room_list", {})["rooms"][0]["room"] == "hiveteam"
    with pytest.raises(ToolError) as exc:
        svc.call("card_create", {"room": "hiveteam", "title": "没 scope"})
    assert exc.value.code == "E_SCOPE_DENIED"


def test_quota_is_counted_per_pubkey(tmp_path):
    svc = make_service(tmp_path, quota=Quota(per_minute=10, writes_per_minute=2))
    svc.call("card_create", {"room": "hiveteam", "title": "一"})
    svc.call("card_create", {"room": "hiveteam", "title": "二"})
    with pytest.raises(ToolError) as exc:
        svc.call("card_create", {"room": "hiveteam", "title": "三"})
    assert exc.value.code == "E_QUOTA_EXCEEDED" and exc.value.extra["retry_after_s"] == 60


# ---------------------------------------------------------------- 人类审批
def test_approve_is_human_only(tmp_path):
    svc = make_service(tmp_path)
    tid = svc.call("card_create", {"room": "hiveteam", "title": "要审批"})["tid"]
    with pytest.raises(ToolError) as exc:
        svc.call("card_approve", {"room": "hiveteam", "tid": tid, "decision": "accept"})
    assert exc.value.code == "E_HUMAN_ONLY"

    human = make_service(tmp_path, sk=SK_H, agent="skywalk", role="human")
    out = human.call("card_approve", {"room": "hiveteam", "tid": tid,
                                      "decision": "accept", "reason": "看过了"})
    assert out["card"]["status"] == "done"
    assert out["role"] == "human"


# ---------------------------------------------------------------- 签名算法本身
def test_bip340_vectors_and_roundtrip():
    sk = "0" * 63 + "3"
    assert ns.pubkey_hex(sk).lower() == \
        "f9308a019258c31049344f85f89d5229b531c845836f99b08601f113bce036f9"
    msg = hashlib.sha256(b"hiveteam").digest()
    sig = ns.sign_hex(sk, msg)
    assert len(sig) == 128
    assert ns.verify_hex(ns.pubkey_hex(sk), msg, sig)
    assert not ns.verify_hex(ns.pubkey_hex(sk), hashlib.sha256(b"other").digest(), sig)
    # 确定性：同一密钥同一消息，签名一致
    assert sig == ns.sign_hex(sk, msg)


def test_sign_matches_d6_reference_implementation():
    """与仓内既有实现交叉校验（d6 顶部依赖 websockets，注入假模块后 load）。"""
    ref_path = ROOT / "scripts" / "d6_nip42_auth.py"
    if not ref_path.exists():
        pytest.skip("d6 参考实现不在本 worktree")
    import types
    fake = types.ModuleType("websockets")
    fake.connect = None
    sys.modules.setdefault("websockets", fake)
    import importlib.util
    spec = importlib.util.spec_from_file_location("d6_ref", ref_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sk = "0" * 63 + "5"
    msg = hashlib.sha256(b"cross-check").digest()
    mine = ns.sign_hex(sk, msg)
    theirs = mod.bip340_sign(sk, msg)
    assert mine == theirs, "两套 BIP340 实现不一致"
    assert ns.verify_hex(mod.pubkey_hex(sk), msg, theirs)


# ---------------------------------------------------------------- transport
def test_stdio_end_to_end(tmp_path):
    key_file = tmp_path / "key.hex"
    key_file.write_text(SK_A, encoding="utf-8")
    rooms_dir = tmp_path / "mcp-rooms"
    env = dict(os.environ, HIVE_DIR=str(Path(room_core.load_kernel()[0].__file__).parent))
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "stdio-agent",
         "--key-file", str(key_file), "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir)],
        cwd=str(ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env)
    try:
        def send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        def notify(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        init = send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init["result"]["serverInfo"]["name"] == "hiveteam-room"
        notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert [t["name"] for t in listed["result"]["tools"]] == AGENT_TOOLS
        called = send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "hiveteam_whoami", "arguments": {}}})
        assert called["result"]["structuredContent"]["agent"] == "stdio-agent"
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_stdio_refuses_to_start_without_identity(tmp_path):
    proc = subprocess.run([sys.executable, str(ROOT / "mcp" / "room_server.py"),
                           "--rooms", "hiveteam", "--rooms-dir", str(tmp_path)],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=60,
                          input="")
    assert proc.returncode == 2
    err = json.loads(proc.stderr.strip().splitlines()[-1])
    assert err["code"] == "E_AUTH_MISSING"


def test_http_transport_optional(tmp_path):
    key_file = tmp_path / "key.hex"
    key_file.write_text(SK_A, encoding="utf-8")
    env = dict(os.environ, HIVE_DIR=str(Path(room_core.load_kernel()[0].__file__).parent))
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "http-agent",
         "--key-file", str(key_file), "--rooms", "hiveteam",
         "--rooms-dir", str(tmp_path / "rooms"), "--http", "--port", "0"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
    try:
        line = proc.stdout.readline()
        info = json.loads(line)
        assert info["transport"] == "http"
        import urllib.request
        req = urllib.request.Request(
            "http://127.0.0.1:%d/mcp" % info["port"],
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            headers={"content-type": "application/json"})
        body = json.loads(urllib.request.urlopen(req, timeout=15).read())
        assert [t["name"] for t in body["result"]["tools"]] == AGENT_TOOLS
        health = json.loads(urllib.request.urlopen(
            "http://127.0.0.1:%d/healthz" % info["port"], timeout=10).read())
        assert health["ok"] is True
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_selftest_exits_zero():
    proc = subprocess.run([sys.executable, str(ROOT / "mcp" / "room_server.py"), "--selftest"],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "结论：PASS" in proc.stdout
    assert "agent 可见 10 个" in proc.stdout and "human-only 1 个" in proc.stdout
    assert "mcpServers" in proc.stdout
