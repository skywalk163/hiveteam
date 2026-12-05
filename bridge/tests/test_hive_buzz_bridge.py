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
    key_path = tmp_path / "test.key"
    if with_key:
        key_path.write_text(SECRET + "\n", encoding="utf-8")
    return bridge.Config(
        repo_root=str(tmp_path / "repo"),
        hive_dir=str(hive_dir),
        project="hiveteam",
        state_dir=str(tmp_path / "state"),
        relay_url="http://127.0.0.1:9",
        nsec_file=str(key_path) if with_key else "",
        buzz_bin="buzz",
        python_bin="python3",
        channel_uuid=CHANNEL,
        channel_map={},
        bridge_id="hive-buzz-bridge",
    )


@pytest.fixture()
def hive(tmp_path):
    hive_dir = tmp_path / "hive"
    write_card(hive_dir)
    return hive_dir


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
    planned, skipped = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
    assert all(item.tid != "T-9002" for item in planned)
    assert any(tid == "T-9002" and "not_mapped" in reason for tid, reason in skipped)


# --------------------------------------------------------------------------
# 契约字段
# --------------------------------------------------------------------------
def test_created_event_matches_contract(tmp_path, hive):
    cfg = make_config(tmp_path, hive)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    ledger = bridge.Ledger(cfg.ledger_path)
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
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
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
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
    planned, _ = bridge.plan(cfg, cards, leases, ledger, PUBKEY)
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
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
    ledger.mark_published(planned[0].tid, planned[0].event, planned[0].revision,
                          planned[0].idem, "a" * 64, planned[0].created_at,
                          planned[0].template)
    cards["T-9001"].state = "running"
    planned, skipped = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
    assert planned == []
    assert any("lease_unknown" in reason for _, reason in skipped)


def test_landed_payload_from_result(tmp_path, hive):
    write_card(hive, state="done", title="完成卡")
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)

    result = {
        "task": "T-9001", "branch": "task/T-9001", "head": "c" * 40,
        "status": "done", "finished_at": "2026-12-06T06:43:57+08:00",
        "verify": [{"cmd": "python3 -m pytest -q bridge/tests", "code": 0}],
    }
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY, result_loader=lambda tid: result)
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
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)
    result = {"task": "T-9001", "status": "failed", "exit_code": 1,
              "summary": "卡在 relay 鉴权：401"}
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY, result_loader=lambda tid: result)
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
    planned, _ = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
    ledger.mark_published("T-9001", "card.created", 1, "T-9001:card.created:1",
                          "a" * 64, planned[0].created_at, planned[0].template)
    cards["T-9001"].state = "running"
    leases = bridge.merge_status_claims({}, [{
        "id": "T-9001", "lease_id": "e" * 32,
        "lease_until": "2026-12-06T13:42:26+08:00",
        "claimed_at": "2026-12-06T07:12:26+08:00",
        "claim_agent": "lightharness-fb98",
    }])
    planned, _ = bridge.plan(cfg, cards, leases, ledger, PUBKEY)
    assert [item.event for item in planned] == ["card.claimed"]
    content = json.loads(planned[0].template["content"])
    assert content["card"]["lease_id"] == "e" * 32
    assert content["occurred_at"] == "2026-12-05T23:12:26Z"


def test_ordering_root_first_when_state_already_running(tmp_path, hive):
    write_card(hive, state="running", title="已在跑的卡")
    cfg = make_config(tmp_path, hive)
    ledger = bridge.Ledger(cfg.ledger_path)
    cards = bridge.load_cards_from_md(os.path.join(hive, "tasks", "hiveteam"))
    planned, skipped = bridge.plan(cfg, cards, {"T-9001": {"lease_id": "b" * 32}}, ledger, PUBKEY)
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
    planned, skipped = bridge.plan(cfg, cards, {}, ledger, PUBKEY)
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
        def __init__(self, config):
            self.pubkey = PUBKEY

        def publish(self, template):
            event_id = bridge.canonical_id(
                PUBKEY, template["created_at"], template["kind"],
                template["tags"], template["content"])
            published.append((template, event_id))
            return bridge.PublishResult(event_id=event_id, accepted=True, message="", rc=0)

    monkeypatch.setattr(bridge, "BuzzCliPublisher", FakePublisher)
    monkeypatch.setattr(bridge, "load_result", lambda cfg, tid: None)
    env = {
        "HIVE_DIR": str(hive), "PROJECT": "hiveteam",
        "BRIDGE_STATE_DIR": str(tmp_path / "state"),
        "BUZZ_CHANNEL_UUID": CHANNEL, "BUZZ_NSEC_FILE": str(tmp_path / "test.key"),
        "BUZZ_RELAY_URL": "http://127.0.0.1:9",
    }
    (tmp_path / "test.key").write_text(SECRET + "\n", encoding="utf-8")
    for key, value in env.items():
        monkeypatch.setenv(key, value)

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
        def __init__(self, config):
            self.pubkey = PUBKEY

        def publish(self, template):
            return bridge.PublishResult(event_id="d" * 64, accepted=True,
                                        message="duplicate: already have this event", rc=0)

    monkeypatch.setattr(bridge, "BuzzCliPublisher", DupPublisher)
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_CHANNEL_UUID", CHANNEL)
    monkeypatch.setenv("BUZZ_NSEC_FILE", str(tmp_path / "test.key"))
    (tmp_path / "test.key").write_text(SECRET + "\n", encoding="utf-8")

    assert bridge.run([]) == bridge.EXIT_OK
    ledger = json.loads((tmp_path / "state" / "ledger.json").read_text(encoding="utf-8"))
    assert ledger["events"]["T-9001:card.created:1"]["status"] == "published"


def test_relay_unreachable_exits_3_and_marks_failed(tmp_path, hive, monkeypatch):
    class DeadPublisher:
        def __init__(self, config):
            self.pubkey = PUBKEY

        def publish(self, template):
            raise bridge.RelayUnreachable("connect: connection refused")

    monkeypatch.setattr(bridge, "BuzzCliPublisher", DeadPublisher)
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_CHANNEL_UUID", CHANNEL)
    monkeypatch.setenv("BUZZ_NSEC_FILE", str(tmp_path / "test.key"))
    (tmp_path / "test.key").write_text(SECRET + "\n", encoding="utf-8")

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
    monkeypatch.setenv("BUZZ_NSEC_FILE", str(tmp_path / "test.key"))
    (tmp_path / "test.key").write_text(SECRET + "\n", encoding="utf-8")

    assert bridge.run(["--dry-run"]) == bridge.EXIT_OK
    captured = capsys.readouterr()
    assert SECRET not in captured.err
    assert SECRET not in captured.out
    assert PUBKEY[:16] in captured.err
    assert not (tmp_path / "state" / "ledger.json").exists(), "dry-run 不应落账本"


def test_dry_run_prints_events_and_requires_no_channel(tmp_path, hive, monkeypatch, capsys):
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_NSEC_FILE", str(tmp_path / "test.key"))
    monkeypatch.delenv("BUZZ_CHANNEL_UUID", raising=False)
    monkeypatch.delenv("BUZZ_CHANNEL_MAP", raising=False)
    (tmp_path / "test.key").write_text(SECRET + "\n", encoding="utf-8")

    assert bridge.run(["--dry-run"]) == bridge.EXIT_OK
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["event"] == "card.created"
    assert payload["kind"] == 45001
    assert payload["tags"][0] == ["h", bridge.PLACEHOLDER_CHANNEL]


def test_publish_mode_requires_channel(tmp_path, hive, monkeypatch):
    monkeypatch.setenv("HIVE_DIR", str(hive))
    monkeypatch.setenv("PROJECT", "hiveteam")
    monkeypatch.setenv("BRIDGE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BUZZ_NSEC_FILE", str(tmp_path / "test.key"))
    monkeypatch.delenv("BUZZ_CHANNEL_UUID", raising=False)
    monkeypatch.delenv("BUZZ_CHANNEL_MAP", raising=False)
    (tmp_path / "test.key").write_text(SECRET + "\n", encoding="utf-8")
    assert bridge.run([]) == bridge.EXIT_CONFIG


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
