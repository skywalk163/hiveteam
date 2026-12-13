# -*- coding: utf-8 -*-
"""T-0806 全链路集成测试：契约 → bridge 投影 → 假 relay → 顺序/幂等/审计镜像。

这条用例补的是「没有一条随时能跑的端到端门禁」：`scripts/d14_e2e.sh` 要真 relay
与 `buzz` 二进制，`d3_smoke.sh` 只是脚本级 smoke。这里全部离线：

  * 真起 `scripts/d3_fake_relay.py`（0 端口，端口号从 --port-file 读），
    事件通过真实 HTTP POST 进 relay；
  * 真跑 bridge 的 `run_cycle`（真契约校验、真账本幂等、真审计镜像），
    只把「Buzz CLI 才能做的事」（建频道/读反应/读认领）换成内存桩；
  * 断言直接读 relay 的只读 `GET /events`，看「收到了什么、顺序对不对」，
    不再数文件行数。

跑法：

    python3 -m pytest -q tests/test_pipeline_e2e.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELAY = ROOT / "scripts" / "d3_fake_relay.py"
sys.path.insert(0, str(ROOT / "bridge"))

import hive_buzz_bridge as bridge  # noqa: E402

SECRET = "11" * 32
PUBKEY = bridge.pubkey_from_secret(SECRET)
AGENT_SECRET = "22" * 32
AGENT_PUBKEY = bridge.pubkey_from_secret(AGENT_SECRET)
BRIDGE_SECRET = "33" * 32
BRIDGE_PUBKEY = bridge.pubkey_from_secret(BRIDGE_SECRET)
SIGNERS = {
    bridge.ROLE_HUMAN: {"secret": SECRET, "pubkey": PUBKEY},
    bridge.ROLE_AGENT: {"secret": AGENT_SECRET, "pubkey": AGENT_PUBKEY},
    bridge.ROLE_BRIDGE: {"secret": BRIDGE_SECRET, "pubkey": BRIDGE_PUBKEY},
}
CHANNEL = "11111111-2222-4333-8444-555555555555"
AUDIT_CHANNEL = "99999999-8888-4777-8666-555555555555"
TID = "T-9001"

CARD_TMPL = """---
id: {tid}
title: 全链路集成测试卡
repo: hiveteam
state: {state}
owner: null
agent: null
fresh: false
project: hiveteam
series: e2e-series
priority: {priority}
needs:
  - code
paths:
  - scripts
verify:
  - python3 -m pytest -q tests/test_pipeline_e2e.py
depends_on:
timeout_minutes: 60
created: 2026-12-12T22:50:56+08:00
---

# 全链路集成测试卡
"""

RESULT = {
    "task": TID,
    "branch": "task/%s" % TID,
    "head": "c" * 40,
    "status": "done",
    "finished_at": "2026-12-12T23:30:00+08:00",
    "verify": [{"cmd": "python3 -m pytest -q tests/test_pipeline_e2e.py", "code": 0}],
}


# --------------------------------------------------------------------------
# 基础设施
# --------------------------------------------------------------------------
def _http_json(url, payload=None, timeout=10):
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 只用 127.0.0.1
        return json.loads(resp.read().decode("utf-8"))


def _wait_until(predicate, timeout=10.0, interval=0.05, what="条件"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("等待超时：%s" % what)


@pytest.fixture()
def relay(tmp_path):
    """真起一个假 relay（0 端口），yield 基地址，结束时收干净。"""
    port_file = tmp_path / "relay.port"
    events_file = tmp_path / "relay.events.jsonl"
    proc = subprocess.Popen(
        [sys.executable, str(RELAY), "--port-file", str(port_file),
         "--events-file", str(events_file)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_until(lambda: port_file.is_file() and port_file.read_text().strip(),
                    what="fake relay 端口文件")
        port = int(port_file.read_text().strip())
        base = "http://127.0.0.1:%d" % port
        _wait_until(lambda: _health(base), what="fake relay /health")
        yield SimpleNamespace(base=base, port=port, events_file=events_file, proc=proc)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:  # serve_forever 不处理 SIGTERM，兜底 kill
            proc.kill()
            proc.wait(timeout=5)


def _health(base):
    try:
        return _http_json(base + "/health").get("status") == "ok"
    except (urllib.error.URLError, OSError, ValueError):
        return False


def relay_events(base):
    return _http_json(base + "/events")["events"]


def relay_stats(base):
    return _http_json(base + "/stats")


class RelayPublisher:
    """把 bridge 的事件模板真发到假 relay（HTTP），行为与 Buzz CLI 的 accepted/duplicate 对齐。"""

    def __init__(self, base):
        self.base = base
        self.pubkey = BRIDGE_PUBKEY
        self.signers = SIGNERS
        self.sent = []

    def publish(self, template, role=bridge.ROLE_BRIDGE):
        # bridge 的模板不带 id（真发布时由 buzz CLI 算），这里按 NIP-01 口径补上
        event_id = str(template.get("id") or bridge.canonical_id(
            SIGNERS[role]["pubkey"], template.get("created_at"), template.get("kind"),
            template.get("tags"), template.get("content")))
        payload = {
            "id": event_id,
            "pubkey": SIGNERS[role]["pubkey"],
            "created_at": template.get("created_at"),
            "kind": template.get("kind"),
            "tags": template.get("tags"),
            "content": template.get("content"),
        }
        body = _http_json(self.base + "/events", payload)
        self.sent.append(payload)
        return bridge.PublishResult(event_id=body.get("event_id") or event_id,
                                    accepted=bool(body.get("accepted")),
                                    message=str(body.get("message") or ""), rc=0)


def write_card(hive_dir, state="ready", priority="P1"):
    tasks = Path(hive_dir) / "tasks" / "hiveteam"
    tasks.mkdir(parents=True, exist_ok=True)
    path = tasks / ("%s.md" % TID)
    path.write_text(CARD_TMPL.format(tid=TID, state=state, priority=priority),
                    encoding="utf-8")
    return path


def make_config(tmp_path, hive_dir):
    keys = {}
    for role, secret in (("human", SECRET), ("agent", AGENT_SECRET), ("bridge", BRIDGE_SECRET)):
        path = tmp_path / ("%s.key" % role)
        path.write_text(secret + "\n", encoding="utf-8")
        keys[role] = str(path)
    return bridge.Config(
        repo_root=str(ROOT),
        hive_dir=str(hive_dir),
        project="hiveteam",
        state_dir=str(tmp_path / "state"),
        relay_url="http://127.0.0.1:9",
        nsec_file=keys["bridge"],
        buzz_bin="buzz",
        python_bin=sys.executable,
        channel_uuid=CHANNEL,
        channel_map={},
        bridge_id="hive-buzz-bridge",
        human_key_file=keys["human"],
        agent_key_file=keys["agent"],
        bridge_key_file=keys["bridge"],
        agent_id="e2e-agent",
    )


@pytest.fixture()
def bridge_env(tmp_path, monkeypatch):
    """bridge 的离线运行环境：频道/成员/审批/认领全部换成内存桩。"""
    hive_dir = tmp_path / "hive"
    write_card(hive_dir)
    cfg = make_config(tmp_path, hive_dir)
    # 别把 metrics.json 写到真实家目录（T-0808 起 bridge 每轮都会写）
    monkeypatch.setenv("BRIDGE_METRICS_FILE", str(tmp_path / "bridge" / "metrics.json"))

    def ensure_channel(cfg, ledger, tid, signers):
        ledger.set_channel(tid, CHANNEL)
        return CHANNEL

    def ensure_audit_channel(cfg, ledger, signers):
        ledger.set_audit_channel(AUDIT_CHANNEL)
        return AUDIT_CHANNEL

    monkeypatch.setattr(bridge, "ensure_channel", ensure_channel)
    monkeypatch.setattr(bridge, "seed_members", lambda *a, **k: None)
    monkeypatch.setattr(bridge, "ensure_audit_channel", ensure_audit_channel)
    monkeypatch.setattr(bridge, "collect_approvals", lambda *a, **k: ({}, []))
    monkeypatch.setattr(bridge, "collect_claim_requests", lambda *a, **k: ({}, []))

    card = bridge.load_cards_from_md(str(hive_dir / "tasks" / "hiveteam"))[TID]
    lease = {"agent": "e2e-agent", "lease_id": "a1b2c3d4e5f60718",
             "lease_until": "2026-12-13T02:00:00+08:00", "owner": "e2e-agent"}
    result = {"data": None}

    monkeypatch.setattr(bridge, "load_leases", lambda cfg, cards=None: {TID: lease})
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: result["data"])

    ledger = bridge.Ledger(cfg.ledger_path)
    return SimpleNamespace(tmp_path=tmp_path, hive=hive_dir, cfg=cfg, ledger=ledger,
                           card=card, lease=lease, result=result)


def run_once(env, publisher, stats_file=None):
    args = SimpleNamespace(dry_run=False, strict=False,
                           stats_file=str(stats_file or (env.tmp_path / "stats.json")))
    bridge.reset_stats()
    code = bridge.run_cycle(env.cfg, SIGNERS, publisher, env.ledger, args)
    stats = json.loads((env.tmp_path / "stats.json").read_text(encoding="utf-8"))
    return code, stats


def card_event_names(events):
    names = []
    for event in events:
        try:
            content = json.loads(event.get("content") or "{}")
        except ValueError:
            continue
        name = str(content.get("event", ""))
        if name.startswith("card.") and name != "card.audit":  # 审计镜像单列
            names.append(name)
    return names


def assert_sequence(events, expected):
    """断言的顺序必须与 expected 完全一致；失败时点名缺了哪条/顺序错在哪。"""
    actual = card_event_names(events)
    missing = [name for name in expected if name not in actual]
    if missing:
        raise AssertionError("事件序列缺事件：%s（实际序列：%s）"
                             % ("、".join(missing), " → ".join(actual) or "空"))
    first_positions = [actual.index(name) for name in expected]
    if first_positions != sorted(first_positions):
        raise AssertionError("事件顺序不对：期望 %s，实际 %s"
                             % (" → ".join(expected), " → ".join(actual)))
    return actual


# --------------------------------------------------------------------------
# 主链路：created → claimed → approved → landed + 审计镜像
# --------------------------------------------------------------------------
def test_full_pipeline_order_audit_and_idempotency(relay, bridge_env, monkeypatch):
    env = bridge_env
    env.result["data"] = dict(RESULT)
    publisher = RelayPublisher(relay.base)

    # 第一轮：ready → card.created
    code, stats = run_once(env, publisher)
    assert code == bridge.EXIT_OK
    assert stats["events_published"] >= 1
    assert card_event_names(relay_events(relay.base)) == ["card.created"]

    # 第二轮：running + active lease → card.claimed
    write_card(env.hive, state="running")
    code, _ = run_once(env, publisher)
    assert code == bridge.EXIT_OK
    assert card_event_names(relay_events(relay.base)) == ["card.created", "card.claimed"]

    # 第三轮：账本里记了人的审批 → card.approved
    env.ledger.set_approval(TID, "reaction:👍", "owner", PUBKEY, int(time.time()))
    env.ledger.save()
    code, _ = run_once(env, publisher)
    assert code == bridge.EXIT_OK

    # 第四轮：done + result → card.landed
    write_card(env.hive, state="done")
    code, _ = run_once(env, publisher)
    assert code == bridge.EXIT_OK

    events = relay_events(relay.base)
    assert_sequence(events, ["card.created", "card.claimed", "card.approved", "card.landed"])
    assert card_event_names(events) == ["card.created", "card.claimed", "card.approved", "card.landed"], \
        "每类卡事件只应出现一次"

    # 审计镜像：每条 card.* 在 hive-audit 里各有一条 card.audit，且 mirror_of 指向原事件
    audits = [json.loads(e["content"]) for e in events
              if json.loads(e.get("content") or "{}").get("event") == "card.audit"]
    assert len(audits) == 4
    mirrored = {item["card"]["mirror_of"] for item in audits}
    originals = {e["id"] for e in events
                 if json.loads(e.get("content") or "{}").get("event") != "card.audit"}
    assert mirrored == originals

    # 重复投递：把收到的事件原样再发一遍，relay 只算 duplicate，不新增一条
    before = relay_stats(relay.base)
    for event in events:
        _http_json(relay.base + "/events", event)
    after = relay_stats(relay.base)
    assert after["unique"] == before["unique"], "重复投递不应产生新事件"
    assert after["duplicates"] == before["duplicates"] + len(events)

    # 重跑一轮 bridge：账本幂等，不应再产生任何事件
    code, _ = run_once(env, publisher)
    assert code == bridge.EXIT_OK
    assert relay_stats(relay.base)["unique"] == after["unique"]


def test_audit_mirror_uses_bridge_key(relay, bridge_env):
    env = bridge_env
    env.result["data"] = None
    publisher = RelayPublisher(relay.base)
    run_once(env, publisher)

    events = relay_events(relay.base)
    assert_sequence(events, ["card.created"])
    audit = [e for e in events
             if json.loads(e.get("content") or "{}").get("event") == "card.audit"]
    assert len(audit) == 1
    assert audit[0]["pubkey"] == BRIDGE_PUBKEY, "审计镜像必须是 bridge 钥签的"
    content = json.loads(audit[0]["content"])
    assert content["card"]["mirror_of"] == events[0]["id"]


# --------------------------------------------------------------------------
# 反例：四条故障注入必须失败，且点名缺了哪条
# --------------------------------------------------------------------------
def test_missing_landed_event_fails_and_names_it(relay, bridge_env):
    env = bridge_env
    env.result["data"] = dict(RESULT)
    publisher = RelayPublisher(relay.base)
    write_card(env.hive, state="ready")
    run_once(env, publisher)
    # 卡面没推进到 done：序列里必然缺 card.landed
    with pytest.raises(AssertionError) as excinfo:
        assert_sequence(relay_events(relay.base),
                        ["card.created", "card.claimed", "card.approved", "card.landed"])
    assert "card.landed" in str(excinfo.value)


def test_wrong_actor_pubkey_is_a_contract_violation(relay, bridge_env):
    env = bridge_env
    publisher = RelayPublisher(relay.base)
    run_once(env, publisher)

    # 拿一条已发布事件的模板，把 actor.pubkey 改错，再做一次真契约校验
    template = publisher.sent[0]
    content = json.loads(template["content"])
    content["actor"]["pubkey"] = "z" * 64
    tampered = dict(template)
    tampered["content"] = json.dumps(content, ensure_ascii=False)
    error = bridge.verify_content(env.cfg, tampered)
    assert error, "actor.pubkey 改错必须被契约校验拦下"
    assert "actor.pubkey" in error


def test_schema_invalid_card_is_counted_and_not_published(relay, tmp_path, monkeypatch):
    """priority=P9 会撞 schema 的枚举约束：bridge 不发布，只记 contract_violation=1。"""
    hive_dir = tmp_path / "hive"
    write_card(hive_dir, state="ready", priority="P9")
    cfg = make_config(tmp_path, hive_dir)
    monkeypatch.setenv("BRIDGE_METRICS_FILE", str(tmp_path / "bridge" / "metrics.json"))

    monkeypatch.setattr(bridge, "ensure_channel",
                        lambda cfg, ledger, tid, signers: CHANNEL)
    monkeypatch.setattr(bridge, "seed_members", lambda *a, **k: None)
    monkeypatch.setattr(bridge, "ensure_audit_channel",
                        lambda cfg, ledger, signers: AUDIT_CHANNEL)
    monkeypatch.setattr(bridge, "load_leases", lambda cfg, cards=None: {})
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: None)
    monkeypatch.setattr(bridge, "collect_approvals", lambda *a, **k: ({}, []))
    monkeypatch.setattr(bridge, "collect_claim_requests", lambda *a, **k: ({}, []))

    ledger = bridge.Ledger(cfg.ledger_path)
    publisher = RelayPublisher(relay.base)
    env = SimpleNamespace(tmp_path=tmp_path, cfg=cfg, ledger=ledger)
    code, stats = run_once(env, publisher)

    assert code == bridge.EXIT_OK, "未加 --strict 时契约违规只跳过，不中断整轮"
    assert stats["contract_violations"] == 1
    assert stats["events_published"] == 0
    assert relay_events(relay.base) == [], "契约非法时 relay 侧事件数必须为 0"


def test_duplicate_event_id_is_deduplicated_by_relay(relay):
    event = {"id": "a" * 64, "pubkey": PUBKEY, "created_at": 1700000000,
             "kind": 45001, "tags": [["h", CHANNEL]], "content": "{}"}
    first = _http_json(relay.base + "/events", event)
    second = _http_json(relay.base + "/events", dict(event, created_at=1700000001))
    assert first["accepted"] is True and first["message"] == ""
    assert second["accepted"] is True and "duplicate" in second["message"]
    assert len(relay_events(relay.base)) == 1, "同一 event id 只保留一条"
    assert relay_stats(relay.base)["duplicates"] == 1


# --------------------------------------------------------------------------
# 假 relay 的只读 GET /events 本身
# --------------------------------------------------------------------------
def test_relay_events_endpoint_is_read_only_and_ordered(relay):
    ids = ["b" * 64, "c" * 64]
    for event_id in ids:
        _http_json(relay.base + "/events",
                   {"id": event_id, "kind": 45001, "content": "{}"})

    # GET 不改变任何计数
    before = relay_stats(relay.base)
    events = relay_events(relay.base)
    assert [e["id"] for e in events] == ids, "GET /events 必须按接收顺序返回"
    assert relay_stats(relay.base) == before