# -*- coding: utf-8 -*-
"""D3 bridge 单测：契约字段、幂等、顺序、失败路径（全部离线，不打网络）。

跑法：python3 -m pytest -q bridge/tests
"""

import json
import os

import pytest

import hive_buzz_bridge as bridge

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
WORKTREE_ROOT = "/home/skywalk/.hive/wt"

CARD_TMPL = """---
id: {tid}
title: {title}
repo: hiveteam
state: {state}
owner: null
agent: null
fresh: false
project: hiveteam
series: demo-series
priority: P1
needs:
  - code
  - verify
paths:
  - bridge
  - docs
verify:
  - python3 -m pytest -q bridge/tests
depends_on:
  - T-0649
timeout_minutes: 60
created: 2026-12-05T16:30:18+00:00
complexity: low
---

# {title}
"""


def write_card(hive_dir, tid="T-9001", state="ready", title="测试卡片", project="hiveteam"):
    tasks_dir = os.path.join(hive_dir, "tasks", project)
    os.makedirs(tasks_dir, exist_ok=True)
    path = os.path.join(tasks_dir, "%s.md" % tid)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(CARD_TMPL.format(tid=tid, state=state, title=title))
    return path


def make_config(tmp_path, hive_dir, with_key=True):
    human_key = tmp_path / "human.key"
    agent_key = tmp_path / "agent.key"
    bridge_key = tmp_path / "bridge.key"
    if with_key:
        human_key.write_text(SECRET + "\n", encoding="utf-8")
        agent_key.write_text(AGENT_SECRET + "\n", encoding="utf-8")
        bridge_key.write_text(BRIDGE_SECRET + "\n", encoding="utf-8")
    return bridge.Config(
        repo_root=str(tmp_path / "repo"),
        hive_dir=str(hive_dir),
        project="hiveteam",
        state_dir=str(tmp_path / "state"),
        relay_url="http://127.0.0.1:9",
        nsec_file=str(bridge_key) if with_key else "",
        buzz_bin="buzz",
        python_bin="python3",
        channel_uuid=CHANNEL,
        channel_map={},
        bridge_id="hive-buzz-bridge",
        human_key_file=str(human_key) if with_key else "",
        agent_key_file=str(agent_key) if with_key else "",
        bridge_key_file=str(bridge_key) if with_key else "",
        agent_id="lightharness-fb98",
    )


@pytest.fixture()
def hive(tmp_path):
    hive_dir = tmp_path / "hive"
    write_card(hive_dir)
    return hive_dir


def set_signer_env(monkeypatch, tmp_path):
    for role, secret in (("human", SECRET), ("agent", AGENT_SECRET), ("bridge", BRIDGE_SECRET)):
        path = tmp_path / ("%s.key" % role)
        path.write_text(secret + "\n", encoding="utf-8")
        monkeypatch.setenv("D6_%s_KEY_FILE" % role.upper(), str(path))


def fake_channel(monkeypatch, uuid=CHANNEL):
    """把 D9 的建频道/加成员换成纯内存动作，run() 用例不碰网络。"""
    calls = []

    def ensure(cfg, ledger, tid, signers):
        calls.append((tid, uuid))
        ledger.set_channel(tid, uuid)
        return uuid

    monkeypatch.setattr(bridge, "ensure_channel", ensure)
    monkeypatch.setattr(bridge, "seed_members", lambda *a, **k: None)
    return calls


# --------------------------------------------------------------------------
# 卡面解析与状态映射
# --------------------------------------------------------------------------
def test_front_matter_parse_and_sha256(hive):
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    assert "T-9001" in cards
    card = cards["T-9001"]
    assert card.state == "ready"
    assert card.title == "测试卡片"
    assert card.paths == ["bridge", "docs"]
    assert card.needs == ["code", "verify"]
    assert card.depends_on == ["T-0649"]
    assert card.timeout_minutes == 60
    assert card.created_epoch == bridge.parse_iso_epoch("2026-12-05T16:30:18+00:00")
    assert len(card.source_sha256) == 64
    assert card.source_path.endswith("T-9001.md")


@pytest.mark.parametrize("state,event", [
    ("ready", "card.created"),
    ("running", "card.claimed"),
    ("done", "card.landed"),
    ("failed", "card.blocked"),
])
def test_state_mapping(state, event):
    assert bridge.STATE_TO_EVENT[state] == event


def test_unmapped_state_is_skipped(tmp_path, hive):
    write_card(hive, tid="T-9002", state="archived", title="归档卡")
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, skipped = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    assert all(item.tid != "T-9002" for item in planned)
    assert any(tid == "T-9002" and "not_mapped" in reason for tid, reason in skipped)


# --------------------------------------------------------------------------
# 契约字段
# --------------------------------------------------------------------------
def test_created_event_matches_contract(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    assert len(planned) == 1
    item = planned[0]
    assert item.event == "card.created"
    assert item.template["kind"] == 45001
    tags = item.template["tags"]
    assert ["h", CHANNEL] in tags
    assert ["t", "hive.card.created"] in tags
    assert ["t", "hive.v0"] in tags
    assert ["p", PUBKEY] in tags
    assert not [t for t in tags if t[0] == "e"], "created 是线程根，不能带 e 标签"

    content = json.loads(item.template["content"])
    assert content["event"] == "card.created"
    assert content["state"] == "ready"
    assert content["idem"] == "T-9001:card.created:1"
    assert content["channel"] == "task-T-9001"
    assert content["actor"]["pubkey"] == PUBKEY
    assert content["occurred_at"] == "2026-12-05T16:30:18Z"
    assert content["card"]["paths"] == ["bridge", "docs"]
    assert content["card"]["source"]["sha256"] == \
        cards["T-9001"].source_sha256


def test_comment_carries_root_and_e_tag(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))

    # 第一轮：created
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    item = planned[0]
    ledger.mark_published(item.tid, item.event, item.revision, item.idem,
                          "a" * 64, item.created_at, item.template)

    # 第二轮：卡片被认领（有 lease）→ claimed，带 e 根
    cards["T-9001"].state = "running"
    leases = {"T-9001": {
        "lease_id": "b" * 32,
        "lease_until": "2026-12-06T13:04:00+00:00",
        "claimed_at": "2026-12-06T02:20:00+00:00",
        "agent": "lightharness-fb98",
    }}
    planned, _ = bridge.plan(cfg, cards, leases, ledger, SIGNERS)
    assert len(planned) == 1
    item = planned[0]
    assert item.event == "card.claimed"
    assert item.template["kind"] == 45003
    e_tags = [t for t in item.template["tags"] if t[0] == "e"]
    assert e_tags == [["e", "a" * 64, "", "root"]]
    content = json.loads(item.template["content"])
    assert content["card"]["agent"] == "lightharness-fb98"
    assert content["card"]["branch"] == "task/T-9001"
    assert content["card"]["worktree"] == WORKTREE_ROOT + "/T-9001"
    assert content["card"]["lease_expires_at"] == "2026-12-06T13:04:00Z"


def test_claimed_without_lease_is_skipped(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    ledger.mark_published(planned[0].tid, planned[0].event, planned[0].revision,
                          planned[0].idem, "a" * 64, planned[0].created_at,
                          planned[0].template)
    cards["T-9001"].state = "running"
    planned, skipped = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    assert planned == []
    assert any("lease_unknown" in reason for _, reason in skipped)


def test_landed_payload_from_result(tmp_path, hive):
    write_card(hive, state="done", title="完成卡")
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)

    result = {
        "task": "T-9001", "branch": "task/T-9001", "head": "c" * 40,
        "status": "done", "finished_at": "2026-12-06T06:43:57+08:00",
        "verify": [{"cmd": "python3 -m pytest -q bridge/tests", "code": 0}],
    }
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS, result_loader=lambda tid: result)
    assert len(planned) == 1
    content = json.loads(planned[0].template["content"])
    assert content["event"] == "card.landed"
    assert content["card"]["commit"] == "c" * 40
    assert content["card"]["verify"] == [{"cmd": "python3 -m pytest -q bridge/tests", "rc": 0}]
    assert content["occurred_at"] == "2026-12-05T22:43:57Z"
    assert planned[0].template["kind"] == 45003


def test_blocked_payload_reason_and_detail(tmp_path, hive):
    write_card(hive, state="failed", title="失败卡")
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)
    result = {"task": "T-9001", "status": "failed", "exit_code": 1,
              "summary": "卡在 relay 鉴权：401"}
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS, result_loader=lambda tid: result)
    content = json.loads(planned[0].template["content"])
    assert content["event"] == "card.blocked"
    assert content["card"]["reason_code"] == "other"
    assert "401" in content["card"]["detail"]


def test_merge_status_claims_reads_store_backend_lease():
    """store 后端的租约不在 lease list 里，只在 status --json 的行上。"""
    rows = [{
        "id": "T-9001", "state": "running", "owner": "lightharness-fb98",
        "lease_id": "e" * 32, "lease_until": "2026-12-06T13:42:26+08:00",
        "claimed_at": "2026-12-06T07:12:26+08:00", "claim_agent": "lightharness-fb98",
    }, {
        "id": "T-9002", "state": "ready", "lease_id": "", "claim_agent": "",
    }]
    merged = bridge.merge_status_claims({"T-0400": {"lease_id": "f" * 32}}, rows)
    assert merged["T-9001"]["lease_id"] == "e" * 32
    assert merged["T-9001"]["agent"] == "lightharness-fb98"
    assert merged["T-9001"]["claimed_at"] == "2026-12-06T07:12:26+08:00"
    assert "T-9002" not in merged, "没有 lease_id 的行不能造出租约"
    assert merged["T-0400"]["lease_id"] == "f" * 32, "file 后端的租约要保留"


def test_claimed_payload_uses_status_lease(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)
    cards["T-9001"].state = "running"
    leases = bridge.merge_status_claims({}, [{
        "id": "T-9001", "lease_id": "e" * 32,
        "lease_until": "2026-12-06T13:42:26+08:00",
        "claimed_at": "2026-12-06T07:12:26+08:00",
        "claim_agent": "lightharness-fb98",
    }])
    planned, _ = bridge.plan(cfg, cards, leases, ledger, SIGNERS)
    assert [item.event for item in planned] == ["card.claimed"]
    content = json.loads(planned[0].template["content"])
    assert content["card"]["lease_id"] == "e" * 32
    assert content["occurred_at"] == "2026-12-05T23:12:26Z"


def test_ordering_root_first_when_state_already_running(tmp_path, hive):
    write_card(hive, state="running", title="已在跑的卡")
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, skipped = bridge.plan(cfg, cards, {"T-9001": {"lease_id": "b" * 32}}, ledger, SIGNERS)
    assert [item.event for item in planned] == ["card.created"]
    assert any("root_first" in reason for _, reason in skipped)


def test_incomplete_card_meta_is_skipped(tmp_path, hive):
    path = write_card(hive, title="缺 series 的卡")
    with open(path, encoding="utf-8") as fh:
        text = fh.read().replace("series: demo-series\n", "")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, skipped = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    assert planned == []
    assert any("card_meta_incomplete" in reason for _, reason in skipped)


# --------------------------------------------------------------------------
# 幂等与事件 id
# --------------------------------------------------------------------------
def test_event_id_is_deterministic_and_created_at_bound():
    tags = [["h", CHANNEL], ["t", "hive.v0"]]
    first = bridge.canonical_id(PUBKEY, 1700000000, 45001, tags, '{"a":1}')
    again = bridge.canonical_id(PUBKEY, 1700000000, 45001, tags, '{"a":1}')
    moved = bridge.canonical_id(PUBKEY, 1700000001, 45001, tags, '{"a":1}')
    assert first == again
    assert first != moved


def test_rerun_publishes_nothing_new(tmp_path, hive, monkeypatch):
    cfg = make_config(tmp_path, hive)
    published = []

    class FakePublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            event_id = bridge.canonical_id(
                self.signers[role]["pubkey"], template["created_at"], template["kind"],
                template["tags"], template["content"])
            published.append((template, event_id))
            return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)

    monkeypatch.setattr(bridge, "BuzzCliPublisher", FakePublisher)
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: None)
    env = {
        "HIVE_DIR": str(hive), "PROJECT": "hiveteam",
        "BRIDGE_STATE_DIR": str(tmp_path / "state"),
        "BUZZ_CHANNEL_UUID": CHANNEL,
        "BUZZ_RELAY_URL": "http://127.0.0.1:9",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)

    assert bridge.run([]) == bridge.EXIT_OK
    assert len(published) == 1
    first_id = published[0][1]

    assert bridge.run([]) == bridge.EXIT_OK
    assert len(published) == 1, "第二轮不应再发任何事件"

    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    entry = ledger["events"]["T-9001:card.created:1"]
    assert entry["event_id"] == first_id
    assert ledger["cards"]["T-9001"]["root_id"] == first_id


def test_duplicate_response_counts_as_success(tmp_path, hive, monkeypatch):
    cfg = make_config(tmp_path, hive)

    class DupPublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            return bridge.PublishResult(event_id="d" * 64, accepted=True,
                                        message="duplicate: already have this event", rc=0)

    monkeypatch.setattr(bridge, "BuzzCliPublisher", DupPublisher)
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_CHANNEL_UUID", CHANNEL)
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)

    assert bridge.run([]) == bridge.EXIT_OK
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["events"]["T-9001:card.created:1"]["status"] == "published"


def test_relay_unreachable_exits_3_and_marks_failed(tmp_path, hive, monkeypatch):
    class DeadPublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            raise bridge.RelayUnreachable("connect: connection refused")

    monkeypatch.setattr(bridge, "BuzzCliPublisher", DeadPublisher)
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_CHANNEL_UUID", CHANNEL)
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)

    assert bridge.run([]) == bridge.EXIT_RELAY
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["events"]["T-9001:card.created:1"]["status"] == "failed"
    assert ledger["cards"]["T-9001"]["root_id"] == ""


# --------------------------------------------------------------------------
# 配置、密钥与 dry-run
# --------------------------------------------------------------------------
def test_secret_is_never_logged(tmp_path, hive, monkeypatch, capsys):
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_CHANNEL_UUID", CHANNEL)
    set_signer_env(monkeypatch, tmp_path)

    assert bridge.run(["--dry-run"]) == bridge.EXIT_OK
    captured = capsys.readouterr()
    assert SECRET not in captured.err
    assert SECRET not in captured.out
    assert PUBKEY[:12] in captured.err
    assert not (tmp_path / "state" / "ledger.json").exists(), "dry-run 不应落账本"


def test_dry_run_prints_events_and_requires_no_channel(tmp_path, hive, monkeypatch, capsys):
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    monkeypatch.delenv("BUZZ_CHANNEL_UUID", raising=False)
    monkeypatch.delenv("BUZZ_CHANNEL_MAP", raising=False)

    assert bridge.run(["--dry-run"]) == bridge.EXIT_OK
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["event"] == "card.created"
    assert payload["kind"] == 45001
    assert payload["tags"][0] == ["h", bridge.PLACEHOLDER_CHANNEL]


def test_publish_mode_needs_no_channel_config(tmp_path, hive, monkeypatch):
    """D9：去掉手工 UUID，真实投递不再要求 BUZZ_CHANNEL_UUID/MAP。"""
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    monkeypatch.delenv("BUZZ_CHANNEL_UUID", raising=False)
    monkeypatch.delenv("BUZZ_CHANNEL_MAP", raising=False)

    cfg = bridge.Config.from_env(dry_run=False)
    assert cfg.channel_uuid == ""
    assert cfg.channel_type == "stream"
    assert cfg.channel_visibility == "private"


def test_missing_hive_dir_is_config_error(monkeypatch):
    monkeypatch.delenv("HIVE_DIR", raising=False)
    assert bridge.run(["--dry-run"]) == bridge.EXIT_CONFIG


@pytest.mark.parametrize("raw", [SECRET, "nsec1!!!!"])
def test_secret_formats(raw):
    if raw.startswith("nsec"):
        with pytest.raises(ValueError):
            bridge.secret_hex(raw)
    else:
        assert bridge.secret_hex(raw) == SECRET


# --------------------------------------------------------------------------
# D8 分签：created 人钥、claimed agent 钥、landed/blocked bridge 钥
# --------------------------------------------------------------------------
def test_created_is_signed_by_human_not_bridge(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)

    item = planned[0]
    content = json.loads(item.template["content"])
    assert item.signer_role == bridge.ROLE_HUMAN
    assert content["actor"]["kind"] == "human"
    assert content["actor"]["pubkey"] == PUBKEY
    assert ["p", PUBKEY] in item.template["tags"]
    assert item.event_id == bridge.canonical_id(
        PUBKEY, item.created_at, 45001, item.template["tags"], item.template["content"])
    assert BRIDGE_PUBKEY not in [t[1] for t in item.template["tags"] if t[0] == "p"]


def test_claimed_is_signed_by_agent(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)

    cards["T-9001"].state = "running"
    leases = {"T-9001": {
        "lease_id": "b" * 32,
        "lease_until": "2026-12-06T13:04:00+00:00",
        "claimed_at": "2026-12-06T02:20:00+00:00",
        "agent": "doubao-win",
    }}
    planned, _ = bridge.plan(cfg, cards, leases, ledger, SIGNERS)
    item = planned[0]
    content = json.loads(item.template["content"])
    assert item.event == "card.claimed"
    assert item.signer_role == bridge.ROLE_AGENT
    assert content["actor"]["kind"] == "agent"
    assert content["actor"]["pubkey"] == AGENT_PUBKEY
    assert content["actor"]["id"] == "doubao-win"
    assert ["p", AGENT_PUBKEY] in item.template["tags"]


def test_landed_is_signed_by_bridge(tmp_path, hive):
    write_card(hive, state="done", title="完成卡")
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)
    result = {"task": "T-9001", "branch": "task/T-9001", "head": "c" * 40,
              "status": "done", "finished_at": "2026-12-06T06:43:57+08:00",
              "verify": [{"cmd": "python3 -m pytest -q bridge/tests", "code": 0}]}
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS,
                             result_loader=lambda tid: result)
    content = json.loads(planned[0].template["content"])
    assert content["actor"]["kind"] == "bridge"
    assert content["actor"]["pubkey"] == BRIDGE_PUBKEY


def test_missing_agent_key_refuses_single_key_fallback(tmp_path, hive, monkeypatch):
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_CHANNEL_UUID", CHANNEL)
    for role in ("human", "bridge"):
        path = tmp_path / ("%s.key" % role)
        path.write_text((SECRET if role == "human" else BRIDGE_SECRET) + "\n", encoding="utf-8")
        monkeypatch.setenv("D6_%s_KEY_FILE" % role.upper(), str(path))
    monkeypatch.delenv("D6_AGENT_KEY_FILE", raising=False)
    monkeypatch.delenv("D6_AGENT_KEY", raising=False)

    assert bridge.run([]) == bridge.EXIT_CONFIG


def test_publisher_switches_secret_by_role(tmp_path, hive, monkeypatch):
    cfg = make_config(tmp_path, hive)
    publisher = bridge.BuzzCliPublisher(cfg, SIGNERS)
    seen = {}

    class Done:
        returncode = 0
        stdout = '{"event_id":"%s","accepted":true}' % ("a" * 64)
        stderr = ""

    def fake_run(cmd, **kwargs):
        seen["key"] = kwargs["env"]["BUZZ_PRIVATE_KEY"]
        return Done()

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    template = {"kind": 45003, "content": "{}", "tags": [], "created_at": 1}
    publisher.publish(template, bridge.ROLE_AGENT)
    assert seen["key"] == AGENT_SECRET
    publisher.publish(template, bridge.ROLE_BRIDGE)
    assert seen["key"] == BRIDGE_SECRET


def test_generated_content_passes_d2_schema(tmp_path, hive):
    import sys
    from pathlib import Path

    repo = Path(bridge.__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "scripts"))
    import validate_contract as vc

    schema = json.loads((repo / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    content = json.loads(planned[0].template["content"])

    assert vc.validate(content, schema["$defs"]["content"], schema, "content") == []
    assert content["actor"]["kind"] == "human"


# --------------------------------------------------------------------------
# D9 频道生命周期
# --------------------------------------------------------------------------
CH_UUID = "22222222-3333-4444-8555-666666666666"


def channel_cfg(tmp_path):
    return make_config(tmp_path, tmp_path / "hive")


def install_buzz(monkeypatch, existing=None, created=CH_UUID, fail=None):
    calls = []

    def fake(cfg, args, secret, timeout=None):
        args = list(args)
        calls.append(args)
        if fail:
            raise fail
        if args[:2] == ["channels", "list"]:
            return existing or []
        if args[:2] == ["channels", "create"]:
            return {"accepted": True, "channel_id": created}
        if args[1:2] == ["add-member"]:
            return {"accepted": True}
        raise AssertionError("unexpected buzz call: %r" % (args,))

    monkeypatch.setattr(bridge, "buzz_json", fake)
    return calls


def test_ensure_channel_creates_private_and_adds_human_owner(tmp_path, monkeypatch):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    calls = install_buzz(monkeypatch)

    uuid = bridge.ensure_channel(cfg, ledger, "T-9001", SIGNERS)

    assert uuid == CH_UUID
    assert ledger.channel("T-9001") == CH_UUID
    create = [c for c in calls if c[:2] == ["channels", "create"]][0]
    assert "task-T-9001" in create
    assert create[create.index("--visibility") + 1] == "private"
    assert create[create.index("--type") + 1] == "stream"
    add = [c for c in calls if c[1:2] == ["add-member"]][0]
    assert add[add.index("--pubkey") + 1] == PUBKEY
    assert add[add.index("--role") + 1] == "owner"


def test_ensure_channel_reuses_existing_by_name(tmp_path, monkeypatch):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    calls = install_buzz(monkeypatch, existing=[{"name": "task-T-9001", "channel_id": CH_UUID}])

    assert bridge.ensure_channel(cfg, ledger, "T-9001", SIGNERS) == CH_UUID
    assert not [c for c in calls if c[:2] == ["channels", "create"]], "已存在不该重建"


def test_ensure_channel_is_idempotent_on_second_call(tmp_path, monkeypatch):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    calls = install_buzz(monkeypatch)

    bridge.ensure_channel(cfg, ledger, "T-9001", SIGNERS)
    calls.clear()
    bridge.ensure_channel(cfg, ledger, "T-9001", SIGNERS)

    assert calls == [], "账本已有频道且成员已种，第二次调用不应再碰 relay"


def test_agent_member_seeded_once(tmp_path, monkeypatch):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    calls = install_buzz(monkeypatch)

    bridge.seed_members(cfg, ledger, "T-9001", CH_UUID, SIGNERS, (bridge.ROLE_AGENT,))
    bridge.seed_members(cfg, ledger, "T-9001", CH_UUID, SIGNERS, (bridge.ROLE_AGENT,))

    adds = [c for c in calls if c[1:2] == ["add-member"]]
    assert len(adds) == 1
    assert adds[0][adds[0].index("--pubkey") + 1] == AGENT_PUBKEY
    assert adds[0][adds[0].index("--role") + 1] == "member"


def test_channel_failure_exits_3(tmp_path, hive, monkeypatch):
    def boom(*a, **k):
        raise bridge.RelayUnreachable("relay down")

    monkeypatch.setattr(bridge, "ensure_channel", boom)
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)

    assert bridge.run([]) == bridge.EXIT_RELAY


# --------------------------------------------------------------------------
# D10 审批回写闭环
# --------------------------------------------------------------------------
ROOT_ID = "a" * 64
RESULT = {"branch": "task/T-9001", "head": "b" * 40,
          "verify": [{"cmd": "python3 -m pytest -q", "code": 0}]}


def seed_created(ledger, tid="T-9001", channel=CHANNEL, root=ROOT_ID):
    ledger.mark_published(tid, "card.created", 1, "%s:card.created:1" % tid,
                          root, 1700000000, {"tags": [["h", channel]]})


def test_collect_approval_from_human_reaction(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    def fetch(uuid, root):
        assert uuid == CHANNEL and root == ROOT_ID
        return [{"emoji": "👍", "count": 1, "pubkeys": [PUBKEY]}]

    approvals, rejected = bridge.collect_approvals(cfg, cards, ledger, SIGNERS, fetch=fetch)

    assert list(approvals) == ["T-9001"]
    assert rejected == []
    entry = ledger.approval("T-9001")
    assert entry["approver"] == "skywalk"
    assert entry["pubkey"] == PUBKEY
    assert entry["reaction"] == "reaction:👍"


def test_collect_approval_rejects_non_human_key(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    def fetch(uuid, root):
        return [{"emoji": "👍", "count": 1, "pubkeys": [AGENT_PUBKEY]}]

    approvals, rejected = bridge.collect_approvals(cfg, cards, ledger, SIGNERS, fetch=fetch)

    assert approvals == {}
    assert rejected == [("T-9001", AGENT_PUBKEY, "approval_from_non_human")]
    assert ledger.approval("T-9001") == {}, "非人钥审批不能记账"


def test_collect_approval_ignores_other_emoji(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    def fetch(uuid, root):
        return [{"emoji": "🎉", "count": 1, "pubkeys": [PUBKEY]}]

    approvals, _ = bridge.collect_approvals(cfg, cards, ledger, SIGNERS, fetch=fetch)
    assert approvals == {}


def test_plan_emits_human_signed_approved(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    cards["T-9001"].state = "done"
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_approval("T-9001", "reaction:👍", "skywalk", PUBKEY, 1700000500)

    planned, skipped = bridge.plan(cfg, cards, {}, ledger, SIGNERS,
                                   result_loader=lambda tid: RESULT)
    assert [p.event for p in planned] == ["card.approved"], skipped
    item = planned[0]
    assert item.signer_role == bridge.ROLE_HUMAN
    assert item.template["kind"] == 45003
    tags = item.template["tags"]
    assert ["h", CHANNEL] in tags
    assert ["t", "hive.card.approved"] in tags
    assert ["e", ROOT_ID, "", "root"] in tags
    assert ["p", PUBKEY] in tags

    content = json.loads(item.template["content"])
    assert content["state"] == "approved"
    assert content["actor"] == {"kind": "human", "id": "skywalk", "pubkey": PUBKEY}
    assert content["occurred_at"] == bridge.time_string(1700000500)
    assert content["card"] == {
        "approver": "skywalk", "approver_kind": "human",
        "commit": "b" * 40,
        "checks": [{"cmd": "python3 -m pytest -q", "rc": 0}],
    }


def test_approved_content_passes_d2_schema(tmp_path, hive):
    import sys
    from pathlib import Path

    repo = Path(bridge.__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "scripts"))
    import validate_contract as vc

    schema = json.loads((repo / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_approval("T-9001", "reaction:👍", "skywalk", PUBKEY, 1700000500)

    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS,
                             result_loader=lambda tid: RESULT)
    content = json.loads(planned[0].template["content"])
    assert vc.validate(content, schema["$defs"]["approved"], schema, "content") == []


def test_plan_skips_approval_without_result(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_approval("T-9001", "reaction:👍", "skywalk", PUBKEY, 1700000500)

    planned, skipped = bridge.plan(cfg, cards, {}, ledger, SIGNERS,
                                   result_loader=lambda tid: None)
    assert planned == []
    assert any("approval_result_missing" in reason for _, reason in skipped)


def test_approval_writeback_end_to_end(tmp_path, hive, monkeypatch):
    published, written = [], []

    class FakePublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            event_id = bridge.canonical_id(
                self.signers[role]["pubkey"], template["created_at"], template["kind"],
                template["tags"], template["content"])
            published.append((role, json.loads(template["content"])))
            return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)

    class FakeWriter:
        def post(self, tid, approver, text):
            written.append((tid, approver, text))

    monkeypatch.setattr(bridge, "BuzzCliPublisher", FakePublisher)
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: RESULT)
    monkeypatch.setattr(bridge, "collect_approvals", lambda cfg, cards, ledger, signers: (
        ledger.set_approval("T-9001", "reaction:👍", "skywalk", PUBKEY, 1700000500)
        or ({"T-9001": ledger.approval("T-9001")}, [])))
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)
    writer = FakeWriter()

    cfg = make_config(tmp_path, hive)
    seed = bridge.Ledger(cfg.ledger_path)
    seed_created(seed)
    seed.save()

    assert bridge.run([], hive_writer=writer) == bridge.EXIT_OK
    assert [role for role, _ in published] == ["human"], "线程根已存在，本轮只发人签 approved"
    assert published[0][1]["event"] == "card.approved"
    assert len(written) == 1
    tid, approver, text = written[0]
    assert tid == "T-9001" and approver == "skywalk"
    assert "commit=" + "b" * 40 in text and "checks=1/1" in text

    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["cards"]["T-9001"]["approval"]["writeback"] == "done"

    assert bridge.run([], hive_writer=writer) == bridge.EXIT_OK
    assert len(published) == 1, "第二轮不应重发"
    assert len(written) == 1, "回写已完成，不应重复回写"


def test_writeback_failure_retries_without_republish(tmp_path, hive, monkeypatch):
    published, attempts = [], []

    class FakePublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            event_id = bridge.canonical_id(
                self.signers[role]["pubkey"], template["created_at"], template["kind"],
                template["tags"], template["content"])
            published.append(event_id)
            return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)

    class FlakyWriter:
        def post(self, tid, approver, text):
            attempts.append(tid)
            if len(attempts) == 1:
                raise bridge.WritebackError("cluster down")

    monkeypatch.setattr(bridge, "BuzzCliPublisher", FakePublisher)
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: RESULT)
    monkeypatch.setattr(bridge, "collect_approvals", lambda cfg, cards, ledger, signers: (
        ledger.set_approval("T-9001", "reaction:👍", "skywalk", PUBKEY, 1700000500)
        or ({"T-9001": ledger.approval("T-9001")}, [])))
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)
    writer = FlakyWriter()

    cfg = make_config(tmp_path, hive)
    seed = bridge.Ledger(cfg.ledger_path)
    seed_created(seed)
    seed.save()

    assert bridge.run([], hive_writer=writer) == bridge.EXIT_RELAY
    assert len(published) == 1, "事件已发出，失败只影响回写"
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["cards"]["T-9001"]["approval"]["writeback"] == "failed"

    assert bridge.run([], hive_writer=writer) == bridge.EXIT_OK
    assert len(published) == 1, "第二轮只重试回写，不重发事件"
    assert attempts == ["T-9001", "T-9001"]
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["cards"]["T-9001"]["approval"]["writeback"] == "done"


# --------------------------------------------------------------------------
# D11 认领回写闭环：频道认领 → hive take → card.claimed（agent 签）
# --------------------------------------------------------------------------
CLAIM_MSG_ID = "c" * 64


def claim_row(text="claim T-9001", pubkey=AGENT_PUBKEY, tid_msg=CLAIM_MSG_ID,
              created_at=1700000600):
    return {"id": tid_msg, "pubkey": pubkey, "content": text,
            "created_at": created_at, "kind": 9}


def test_claim_request_tid_parsing():
    assert bridge.claim_request_tid("claim T-9001") == "T-9001"
    assert bridge.claim_request_tid("  CLAIM t-9001  ") == "T-9001"
    assert bridge.claim_request_tid('{"action":"claim","tid":"T-9001"}') == "T-9001"
    assert bridge.claim_request_tid('{"action":"take","tid":"T-9001"}') == "T-9001"
    assert bridge.claim_request_tid("claim") == ""
    assert bridge.claim_request_tid("claim T-90") == ""
    assert bridge.claim_request_tid("我要 claim 这张卡") == ""
    assert bridge.claim_request_tid('{"action":"claim","tid":"nope"}') == ""
    assert bridge.claim_request_tid(None) == ""


def test_collect_claim_request_from_agent_key(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    claims, rejected = bridge.collect_claim_requests(
        cfg, cards, ledger, SIGNERS, fetch=lambda uuid: [claim_row()])

    assert list(claims) == ["T-9001"]
    assert rejected == []
    entry = ledger.claim("T-9001")
    assert entry["pubkey"] == AGENT_PUBKEY
    assert entry["event_id"] == CLAIM_MSG_ID
    assert entry["writeback"] == "pending"
    assert entry["agent"] == "lightharness-fb98", "身份取 D6_AGENT_ID / BUZZ_AGENT_MAP，不取消息正文"


def test_collect_claim_uses_pubkey_agent_map(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cfg.agent_id = ""
    cfg.agent_map = {AGENT_PUBKEY: "scnet-win"}
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    claims, _ = bridge.collect_claim_requests(
        cfg, cards, ledger, SIGNERS, fetch=lambda uuid: [claim_row()])

    assert list(claims) == ["T-9001"]
    assert ledger.claim("T-9001")["agent"] == "scnet-win"


def test_collect_claim_rejects_when_agent_identity_unmapped(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cfg.agent_id = ""
    cfg.agent_map = {}
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    claims, rejected = bridge.collect_claim_requests(
        cfg, cards, ledger, SIGNERS, fetch=lambda uuid: [claim_row()])

    assert claims == {}
    assert rejected == [("T-9001", AGENT_PUBKEY, "claim_agent_unmapped")]
    assert ledger.claim("T-9001") == {}, "身份映射不上时不能拿别人的名字去 take"


def test_collect_claim_request_rejects_non_agent_key(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    claims, rejected = bridge.collect_claim_requests(
        cfg, cards, ledger, SIGNERS, fetch=lambda uuid: [claim_row(pubkey=PUBKEY)])

    assert claims == {}
    assert rejected == [("T-9001", PUBKEY, "claim_from_non_agent")]
    assert ledger.claim("T-9001") == {}, "非 agent 钥的认领不能记账"


def test_collect_claim_request_ignores_unrelated_messages(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)

    rows = [claim_row(text="大家好"), claim_row(text="claim T-9002"),
            claim_row(text="claim T-9001", tid_msg="d" * 64)]
    claims, rejected = bridge.collect_claim_requests(
        cfg, cards, ledger, SIGNERS, fetch=lambda uuid: rows)

    assert list(claims) == ["T-9001"]
    assert rejected == []
    assert ledger.claim("T-9001")["event_id"] == "d" * 64


def test_take_claims_calls_hive_take_with_agent_identity(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98", AGENT_PUBKEY, 1700000600)
    seen = []

    class FakeTake:
        def take(self, tid, agent):
            seen.append((tid, agent))
            return bridge.TakeResult(ok=True)

    assert bridge.take_claims(cfg, {}, ledger, SIGNERS, writer=FakeTake()) is True
    assert seen == [("T-9001", "lightharness-fb98")]
    assert ledger.claim("T-9001")["writeback"] == "done"


def test_take_conflict_marks_blocked_and_emits_card_blocked(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98", AGENT_PUBKEY, 1700000600)

    class ConflictTake:
        def take(self, tid, agent):
            raise bridge.ClaimWritebackError("hive take 冲突：T-9001 已被 doubao-win 领取",
                                             conflict=True)

    assert bridge.take_claims(cfg, cards, ledger, SIGNERS, writer=ConflictTake()) is True
    entry = ledger.claim("T-9001")
    assert entry["writeback"] == "blocked"
    assert "已被 doubao-win 领取" in entry["detail"]

    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    assert [p.event for p in planned] == ["card.blocked"], "冲突要发 card.blocked"
    item = planned[0]
    assert item.claim_conflict is True
    assert item.signer_role == bridge.ROLE_BRIDGE
    content = json.loads(item.template["content"])
    assert content["state"] == "blocked"
    assert "已被 doubao-win 领取" in content["card"]["detail"]
    assert content["occurred_at"] == bridge.time_string(1700000600)


def test_claim_conflict_blocked_content_passes_d2_schema(tmp_path, hive):
    import sys
    from pathlib import Path

    repo = Path(bridge.__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "scripts"))
    import validate_contract as vc

    schema = json.loads((repo / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98", AGENT_PUBKEY, 1700000600)
    ledger.mark_claim_writeback("T-9001", "blocked", "hive take 冲突：已被 doubao-win 领取")

    planned, _ = bridge.plan(cfg, cards, {}, ledger, SIGNERS)
    content = json.loads(planned[0].template["content"])
    assert vc.validate(content, schema["$defs"]["content"], schema, "content") == []


def test_claimed_content_passes_d2_schema(tmp_path, hive):
    import sys
    from pathlib import Path

    repo = Path(bridge.__file__).resolve().parents[1]
    sys.path.insert(0, str(repo / "scripts"))
    import validate_contract as vc

    schema = json.loads((repo / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98", AGENT_PUBKEY, 1700000600)
    ledger.mark_claim_writeback("T-9001", "done")
    cards["T-9001"].state = "running"
    leases = {"T-9001": {"lease_id": "e" * 32,
                         "lease_until": "2026-12-07T13:04:00+00:00",
                         "claimed_at": "2026-12-07T11:00:00+00:00",
                         "agent": "lightharness-fb98"}}

    planned, _ = bridge.plan(cfg, cards, leases, ledger, SIGNERS)
    content = json.loads(planned[0].template["content"])
    assert content["event"] == "card.claimed"
    assert vc.validate(content, schema["$defs"]["content"], schema, "content") == []


def test_take_transient_failure_returns_false_for_retry(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98", AGENT_PUBKEY, 1700000600)

    class DownTake:
        def take(self, tid, agent):
            raise bridge.ClaimWritebackError("hive take 失败：rc=1 集群不可用")

    assert bridge.take_claims(cfg, {}, ledger, SIGNERS, writer=DownTake()) is False
    assert ledger.claim("T-9001")["writeback"] == "failed"
    assert ("T-9001", ledger.claim("T-9001")) in ledger.pending_claims()


def test_claim_end_to_end_publishes_agent_signed_claimed(tmp_path, hive, monkeypatch):
    published, taken = [], []

    class FakePublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            event_id = bridge.canonical_id(
                self.signers[role]["pubkey"], template["created_at"], template["kind"],
                template["tags"], template["content"])
            published.append((role, json.loads(template["content"])))
            return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)

    class FakeTake:
        def take(self, tid, agent):
            taken.append((tid, agent))
            return bridge.TakeResult(ok=True)

    monkeypatch.setattr(bridge, "BuzzCliPublisher", FakePublisher)
    monkeypatch.setattr(bridge, "collect_approvals", lambda *a, **k: ({}, []))
    monkeypatch.setattr(bridge, "collect_claim_requests",
                        lambda cfg, cards, ledger, signers: (
                            ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98",
                                             AGENT_PUBKEY, 1700000600)
                            or ({"T-9001": ledger.claim("T-9001")}, [])))
    monkeypatch.setattr(bridge, "HiveTakeWriter", lambda cfg: FakeTake())
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)

    cfg = make_config(tmp_path, hive)
    seed = bridge.Ledger(cfg.ledger_path)
    seed_created(seed)
    seed.save()

    # 认领回写成功后，hive 侧状态变成 running 且有租约
    lease = {"lease_id": "e" * 32, "lease_until": "2026-12-07T13:04:00+00:00",
             "claimed_at": "2026-12-07T11:00:00+00:00", "agent": "lightharness-fb98"}
    real_load_cards = bridge.load_cards
    real_load_leases = bridge.load_leases

    def cards_after_take(config):
        cards = real_load_cards(config)
        if taken:
            cards["T-9001"].state = "running"
        return cards

    def leases_after_take(config, cards=None):
        got = real_load_leases(config, cards)
        if taken:
            got["T-9001"] = lease
        return got

    monkeypatch.setattr(bridge, "load_cards", cards_after_take)
    monkeypatch.setattr(bridge, "load_leases", leases_after_take)

    assert bridge.run([]) == bridge.EXIT_OK
    assert taken == [("T-9001", "lightharness-fb98")], "必须以 agent 名义 hive take"
    claimed = [c for role, c in published if c["event"] == "card.claimed"]
    assert len(claimed) == 1, published
    assert claimed[0]["actor"]["kind"] == "agent"
    assert claimed[0]["actor"]["id"] == "lightharness-fb98"
    assert claimed[0]["actor"]["pubkey"] == AGENT_PUBKEY
    roles = [role for role, c in published if c["event"] == "card.claimed"]
    assert roles == ["agent"], "card.claimed 必须 agent 钥签"

    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["cards"]["T-9001"]["claim"]["writeback"] == "done"
    assert ledger["events"]["T-9001:card.claimed:1"]["status"] == "published"


def test_claim_end_to_end_conflict_publishes_blocked_not_claimed(tmp_path, hive, monkeypatch):
    published = []

    class FakePublisher:
        def __init__(self, config, signers=None):
            self.pubkey = PUBKEY
            self.signers = signers or SIGNERS

        def publish(self, template, role="bridge"):
            event_id = bridge.canonical_id(
                self.signers[role]["pubkey"], template["created_at"], template["kind"],
                template["tags"], template["content"])
            published.append((role, json.loads(template["content"])))
            return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)

    class ConflictTake:
        def take(self, tid, agent):
            raise bridge.ClaimWritebackError("hive take 冲突：T-9001 已被别人领取",
                                             conflict=True)

    monkeypatch.setattr(bridge, "BuzzCliPublisher", FakePublisher)
    monkeypatch.setattr(bridge, "collect_approvals", lambda *a, **k: ({}, []))
    monkeypatch.setattr(bridge, "collect_claim_requests",
                        lambda cfg, cards, ledger, signers: (
                            ledger.set_claim("T-9001", CLAIM_MSG_ID, "lightharness-fb98",
                                             AGENT_PUBKEY, 1700000600)
                            or ({"T-9001": ledger.claim("T-9001")}, [])))
    monkeypatch.setattr(bridge, "HiveTakeWriter", lambda cfg: ConflictTake())
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)

    cfg = make_config(tmp_path, hive)
    seed = bridge.Ledger(cfg.ledger_path)
    seed_created(seed)
    seed.save()

    assert bridge.run([]) == bridge.EXIT_OK
    events = [c["event"] for role, c in published]
    assert "card.claimed" not in events, "认领失败不能发 card.claimed"
    assert "card.blocked" in events, events
    blocked = [c for role, c in published if c["event"] == "card.blocked"][0]
    assert "已被别人领取" in blocked["card"]["detail"]
    assert blocked["actor"]["kind"] == "bridge"

    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["cards"]["T-9001"]["claim"]["writeback"] == "blocked"
    assert ledger["cards"]["T-9001"]["claim"]["blocked_event_id"], "要记下 blocked 事件 id"

    # 第二轮不重发 card.blocked（认领冲突是终态；卡面仍 ready 时投影器会按状态
    # 补 created 的新 revision，这是 D3 既有口径，不在本卡范围内）
    assert bridge.run([]) == bridge.EXIT_OK
    blocked_events = [c for _, c in published if c["event"] == "card.blocked"]
    assert len(blocked_events) == 1, "冲突事件已发过，不应重发"


# --------------------------------------------------------------------------
# D12 常驻化：守护循环 + 增量投影
# --------------------------------------------------------------------------
class RecordingPublisher:
    def __init__(self, log):
        self.log = log
        self.pubkey = PUBKEY
        self.signers = SIGNERS

    def publish(self, template, role="bridge"):
        content = json.loads(template["content"])
        self.log.append(content["event"])
        event_id = bridge.canonical_id(
            self.signers[role]["pubkey"], template["created_at"], template["kind"],
            template["tags"], template["content"])
        return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)


def prepare_run(monkeypatch, hive, tmp_path):
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    set_signer_env(monkeypatch, tmp_path)
    fake_channel(monkeypatch)

    def audit_channel(cfg, ledger, signers):
        ledger.set_audit_channel(CH_UUID)
        return CH_UUID

    monkeypatch.setattr(bridge, "ensure_audit_channel", audit_channel)


def test_watch_runs_multiple_cycles_and_stops(tmp_path, hive, monkeypatch, capsys):
    events = []
    monkeypatch.setattr(bridge, "BuzzCliPublisher",
                        lambda cfg, signers=None: RecordingPublisher(events))
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: None)
    prepare_run(monkeypatch, hive, tmp_path)

    assert bridge.run(["--watch", "--interval", "0", "--max-cycles", "2"]) == bridge.EXIT_OK

    assert events == ["card.created", "card.audit"], "第二轮没有新变化，不应重复投影"
    err = capsys.readouterr().err
    assert "第 1 轮结束" in err and "第 2 轮结束" in err
    assert "常驻退出" in err


def test_incremental_projection_only_changed_card(tmp_path, hive, monkeypatch):
    events = []
    monkeypatch.setattr(bridge, "BuzzCliPublisher",
                        lambda cfg, signers=None: RecordingPublisher(events))
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: None)
    prepare_run(monkeypatch, hive, tmp_path)
    write_card(hive, tid="T-9002", state="ready", title="第二张卡")

    assert bridge.run([]) == bridge.EXIT_OK
    assert events == ["card.created", "card.created", "card.audit", "card.audit"]

    events.clear()
    write_card(hive, tid="T-9002", state="failed", title="第二张卡")

    assert bridge.run([]) == bridge.EXIT_OK
    assert events == ["card.blocked", "card.audit"], "只有状态变化的 T-9002 出新事件"
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["cards"]["T-9001"]["counts"] == {"card.created": 1}
    assert ledger["cards"]["T-9002"]["counts"] == {"card.created": 1, "card.blocked": 1}


def test_watch_survives_relay_failure(tmp_path, hive, monkeypatch):
    attempts = []

    class DeadPublisher:
        def __init__(self, cfg, signers=None):
            self.pubkey = PUBKEY
            self.signers = SIGNERS

        def publish(self, template, role="bridge"):
            attempts.append(json.loads(template["content"])["event"])
            raise bridge.RelayUnreachable("connect: connection refused")

    monkeypatch.setattr(bridge, "BuzzCliPublisher", DeadPublisher)
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: None)
    prepare_run(monkeypatch, hive, tmp_path)

    assert bridge.run(["--watch", "--interval", "0", "--max-cycles", "2"]) == bridge.EXIT_OK
    assert attempts == ["card.created", "card.created"], "每轮都重试，进程不退出"


def test_watch_hive_cli_missing_falls_back_to_md(tmp_path, hive, monkeypatch):
    """hive.py 不存在（hive CLI 不可用）时仍按卡面 md 投影，不编造状态。"""
    events = []
    monkeypatch.setattr(bridge, "BuzzCliPublisher",
                        lambda cfg, signers=None: RecordingPublisher(events))
    prepare_run(monkeypatch, hive, tmp_path)
    assert not (tmp_path / "hive" / "hive.py").exists()

    assert bridge.run(["--watch", "--interval", "0", "--max-cycles", "1"]) == bridge.EXIT_OK
    assert events == ["card.created", "card.audit"]


# --------------------------------------------------------------------------
# D13 审计镜像：card.* → hive-audit，带原事件 id 可回溯
# --------------------------------------------------------------------------
AUDIT_UUID = "33333333-4444-4555-8666-777777777777"


class AuditRecorder:
    """记下每条发布（含完整模板），可按事件类型注入失败。"""

    def __init__(self, log, fail_on=""):
        self.log = log
        self.fail_on = fail_on
        self.pubkey = PUBKEY
        self.signers = SIGNERS

    def publish(self, template, role="bridge"):
        content = json.loads(template["content"])
        self.log.append({"role": role, "content": content, "template": template})
        if self.fail_on and content["event"] == self.fail_on:
            raise bridge.RelayUnreachable("relay down")
        event_id = bridge.canonical_id(
            self.signers[role]["pubkey"], template["created_at"], template["kind"],
            template["tags"], template["content"])
        return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)


def seed_event(ledger, tid="T-9001", event="card.created", revision=1,
               event_id="a" * 64, occurred=1700000000, actor_kind="human",
               channel=CHANNEL):
    idem = "%s:%s:%d" % (tid, event, revision)
    content = {
        "v": 0, "event": event, "idem": idem, "tid": tid, "repo": "hiveteam",
        "revision": revision,
        "occurred_at": bridge.time_string(occurred),
        "channel": "task-%s" % tid, "state": bridge.EVENT_STATE[event],
        "actor": {"kind": actor_kind, "id": actor_kind,
                  "pubkey": {"human": PUBKEY, "agent": AGENT_PUBKEY,
                             "bridge": BRIDGE_PUBKEY}[actor_kind]},
        "card": {},
    }
    template = {"kind": bridge.EVENT_KIND[event],
                "content": json.dumps(content, ensure_ascii=False,
                                      separators=(",", ":")),
                "tags": [["h", channel], ["p", content["actor"]["pubkey"]]],
                "created_at": occurred}
    ledger.mark_published(tid, event, revision, idem, event_id, occurred, template)
    return idem


def test_ensure_audit_channel_private_and_human_owner(tmp_path, monkeypatch):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    calls = install_buzz(monkeypatch)

    uuid = bridge.ensure_audit_channel(cfg, ledger, SIGNERS)

    assert uuid == CH_UUID
    assert ledger.audit_channel() == CH_UUID
    create = [c for c in calls if c[:2] == ["channels", "create"]][0]
    assert "hive-audit" in create
    assert create[create.index("--visibility") + 1] == "private"
    add = [c for c in calls if c[1:2] == ["add-member"]][0]
    assert add[add.index("--pubkey") + 1] == PUBKEY
    assert add[add.index("--role") + 1] == "owner"

    calls.clear()
    assert bridge.ensure_audit_channel(cfg, ledger, SIGNERS) == CH_UUID
    assert calls == [], "账本已有审计频道且人成员已种，不应再碰 relay"


def test_every_card_event_gets_audit_mirror_with_source_id(tmp_path):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_audit_channel(AUDIT_UUID)
    ledger.mark_audit_member(bridge.ROLE_HUMAN, PUBKEY)
    sources = [
        seed_event(ledger, event="card.created", revision=1,
                   event_id="1" * 64, occurred=1700000001),
        seed_event(ledger, event="card.claimed", revision=1,
                   event_id="2" * 64, occurred=1700000002, actor_kind="agent"),
        seed_event(ledger, event="card.landed", revision=1,
                   event_id="3" * 64, occurred=1700000003, actor_kind="bridge"),
    ]
    log = []

    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 3

    assert [row["content"]["event"] for row in log] == ["card.audit"] * 3
    for row, (idem, source_id, source_event) in zip(log, zip(
            sources, ["1" * 64, "2" * 64, "3" * 64],
            ["card.created", "card.claimed", "card.landed"])):
        content = row["content"]
        assert content["card"]["mirror_of"] == source_id
        assert content["card"]["source_event"] == source_event
        assert content["card"]["source_idem"] == idem
        assert content["card"]["source_channel"] == "task-T-9001"
        assert content["tid"] == "T-9001"
        assert content["actor"]["kind"] == "bridge", "镜像由 bridge 钥签"
        tags = {tuple(tag) for tag in row["template"]["tags"]}
        assert ("h", AUDIT_UUID) in tags
        assert ("e", source_id, "", "audit") in tags
        assert ("t", "hive.audit") in tags
    assert ledger.audit()["mirrored"].keys() == set(sources)


def test_audit_mirror_is_idempotent(tmp_path):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_audit_channel(AUDIT_UUID)
    ledger.mark_audit_member(bridge.ROLE_HUMAN, PUBKEY)
    seed_event(ledger, event="card.created", event_id="1" * 64, occurred=1700000001)
    log = []

    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 1
    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 0
    assert len(log) == 1, "已镜像的原事件不重复发"


def test_audit_mirror_keeps_original_order(tmp_path):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_audit_channel(AUDIT_UUID)
    ledger.mark_audit_member(bridge.ROLE_HUMAN, PUBKEY)
    # 故意先 seed 后发生的事件，再 seed created：镜像必须按原发生时间排序
    seed_event(ledger, event="card.landed", event_id="3" * 64, occurred=1700000300)
    seed_event(ledger, event="card.created", event_id="1" * 64, occurred=1700000100)
    seed_event(ledger, event="card.claimed", event_id="2" * 64,
               occurred=1700000200, actor_kind="agent")
    log = []

    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 3
    assert [row["content"]["card"]["source_event"] for row in log] == [
        "card.created", "card.claimed", "card.landed"]
    assert [row["template"]["created_at"] for row in log] == [
        1700000100, 1700000200, 1700000300]


def test_audit_mirror_failure_keeps_backlog_for_retry(tmp_path):
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_audit_channel(AUDIT_UUID)
    ledger.mark_audit_member(bridge.ROLE_HUMAN, PUBKEY)
    seed_event(ledger, event="card.created", event_id="1" * 64, occurred=1700000100)
    seed_event(ledger, event="card.landed", event_id="2" * 64, occurred=1700000200)

    dead = AuditRecorder([], fail_on="card.audit")
    assert bridge.mirror_audit(cfg, ledger, SIGNERS, dead) == 0
    assert ledger.audit()["mirrored"] == {}

    log = []
    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 2
    assert [row["content"]["card"]["source_event"] for row in log] == [
        "card.created", "card.landed"]


def test_audit_mirror_reads_legacy_ledger_without_template(tmp_path):
    """D12 之前的账本没有 template 字段：仍能按 event_id 镜像，不崩。"""
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_audit_channel(AUDIT_UUID)
    ledger.mark_audit_member(bridge.ROLE_HUMAN, PUBKEY)
    ledger.data.setdefault("events", {})["T-9001:card.created:1"] = {
        "tid": "T-9001", "event": "card.created", "revision": 1,
        "event_id": "9" * 64, "created_at": 1700000100, "status": "published",
    }
    log = []

    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 1
    content = log[0]["content"]
    assert content["card"]["mirror_of"] == "9" * 64
    assert content["card"]["source_channel"] == "task-T-9001"


def test_approved_event_does_not_block_landed(tmp_path, hive):
    """D14 串测发现的缺口：approved 发过之后必须继续投影 landed。"""
    cfg = make_config(tmp_path, hive)
    write_card(hive, state="done", title="已批准待合入")
    ledger = bridge.Ledger(cfg.ledger_path)
    seed_created(ledger)
    ledger.set_approval("T-9001", "reaction:👍", "skywalk", PUBKEY, 1700000010)
    ledger.mark_published("T-9001", "card.approved", 1, "T-9001:card.approved:1",
                          "d" * 64, 1700000010,
                          {"tags": [["h", CHANNEL]], "content": "{}"})
    ledger.mark_approved("T-9001", "d" * 64, "b" * 40,
                         [{"cmd": "pytest", "rc": 0}])
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))

    planned, skipped = bridge.plan(cfg, cards, {}, ledger, SIGNERS,
                                   result_loader=lambda tid: RESULT)

    assert [item.event for item in planned] == ["card.landed"], skipped


def test_d14_full_chain_four_events_mirrored_in_order(tmp_path):
    """D14 串测的离线部分：created/claimed/approved/landed 四类事件按序镜像。"""
    cfg = channel_cfg(tmp_path)
    ledger = bridge.Ledger(cfg.ledger_path)
    ledger.set_audit_channel(AUDIT_UUID)
    ledger.mark_audit_member(bridge.ROLE_HUMAN, PUBKEY)
    sources = [
        ("card.created", "1" * 64, 1700000100, "human"),
        ("card.claimed", "2" * 64, 1700000200, "agent"),
        ("card.approved", "3" * 64, 1700000300, "human"),
        ("card.landed", "4" * 64, 1700000400, "bridge"),
    ]
    # 故意乱序写入，镜像必须按原发生时间排回 created→claimed→approved→landed
    for event, event_id, occurred, kind in reversed(sources):
        seed_event(ledger, event=event, event_id=event_id,
                   occurred=occurred, actor_kind=kind)
    log = []

    assert bridge.mirror_audit(cfg, ledger, SIGNERS, AuditRecorder(log)) == 4
    assert [row["content"]["card"]["source_event"] for row in log] == [
        "card.created", "card.claimed", "card.approved", "card.landed"]
    assert [row["content"]["card"]["mirror_of"] for row in log] == [
        source[1] for source in sources]
