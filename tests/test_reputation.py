#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0753 声誉分 / 名片战绩 / 战绩榜：非货币、主控侧聚合、脱敏的回归测试。

全部离线：审计行是造的，relay 一个都不连。
"""
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bridge"))

import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location("bridge_reputation", ROOT / "bridge" / "reputation.py")
rep = importlib.util.module_from_spec(_spec)
sys.modules["bridge_reputation"] = rep      # dataclass 处理类型注解时需要能查到模块
_spec.loader.exec_module(rep)

CLI = ROOT / "scripts" / "reputation.py"


def _row(task="T-9001", agent="agent-x", commit="a" * 40, at="2026-12-10T20:00:00+0800",
         action="auto-land", domain="docs", **extra):
    row = {
        "type": "card.landed",
        "task": task,
        "agent": agent,
        "commit": commit,
        "at": at,
        "action": action,
        "snapshot": {"card": {"id": task, "domain": domain, "paths": [domain + "/"]}},
    }
    row.update(extra)
    return row


def _book(*rows):
    return rep.ReputationBook().extend(rows)


# --------------------------------------------------------------------------- #
# 1. 聚合：只认过护栏的 card.landed
# --------------------------------------------------------------------------- #
def test_single_delivery_scores():
    book = _book(_row())
    row = book.get("agent-x")
    assert row.landed == 1 and row.clean == 1 and row.reverted == 0
    assert row.score == rep.SCORE_PER_LAND
    assert row.pass_rate == 1.0
    assert row.domains == ["docs"]


def test_two_deliveries_sum():
    book = _book(_row(task="T-1", commit="a" * 40), _row(task="T-2", commit="b" * 40))
    row = book.get("agent-x")
    assert row.landed == 2 and row.score == 2 * rep.SCORE_PER_LAND


def test_domain_falls_back_to_paths():
    book = _book({"type": "card.landed", "task": "T-1", "agent": "a", "commit": "c" * 40,
                  "at": "2026-12-10T20:00:00+0800",
                  "snapshot": {"card": {"paths": ["web/", "tests/"]}}})
    # 一次交付只归一个主领域：paths 的第一个非 tasks 目录
    assert book.get("a").domains == ["web"]


def test_domain_prefers_declared_field():
    book = _book(_row(domain="security"))
    assert book.get("agent-x").domains == ["security"]


# --------------------------------------------------------------------------- #
# 2. 被 revert 的交付不计正分（甚至扣减）
# --------------------------------------------------------------------------- #
def test_revert_turns_score_negative():
    book = _book(_row(commit="a" * 40),
                 _row(commit="a" * 40, action="revert", task="T-9001"))
    row = book.get("agent-x")
    assert row.landed == 1 and row.reverted == 1 and row.clean == 0
    # 被 revert 的交付不计正分，且倒扣 15
    assert row.score == -rep.SCORE_PER_REVERT
    assert row.score < 0
    assert row.pass_rate == 0.0


def test_revert_without_matching_delivery_counts_negative():
    book = _book(_row(commit="z" * 40, action="revert"))
    row = book.get("agent-x")
    assert row.reverted == 1 and row.score == -rep.SCORE_PER_REVERT


# --------------------------------------------------------------------------- #
# 3. 自报 / 互刷：结构上挡
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("row", [
    {"agent": "self", "score": 9999, "type": "self-report"},
    {"type": "card.landed", "agent": "self", "task": "T-1"},                      # 没 commit
    {"type": "card.approved", "agent": "self", "commit": "a" * 40},
    {"type": "card.landed", "agent": "", "commit": "a" * 40},                     # 没 agent
    "not-a-dict",
])
def test_self_report_and_junk_ignored(row):
    book = _book(row)
    assert book.agents() == {}
    assert book.skipped >= 1


def test_unknown_action_ignored():
    book = _book(_row(action="claimed"))
    assert book.agents() == {}


def test_duplicate_commit_is_idempotent():
    book = _book(_row(commit="a" * 40), _row(commit="a" * 40))
    assert book.get("agent-x").landed == 1
    assert book.skipped >= 1


# --------------------------------------------------------------------------- #
# 4. 战绩榜：排序、时段、脱敏
# --------------------------------------------------------------------------- #
def test_leaderboard_sorted_by_score():
    now = 1_700_000_000
    book = _book(
        _row(agent="weak", commit="1" * 40, at=now - 3600),
        _row(agent="strong", commit="2" * 40, at=now - 3600),
        _row(agent="strong", commit="3" * 40, at=now - 3600),
    )
    rows = book.leaderboard("all", now=now)
    assert [r["deliveries"] for r in rows] == [2, 1]
    assert rows[0]["ref"].startswith("agent-")


def test_leaderboard_window_filters_old_rows():
    now = time.time()
    old = time.strftime("%Y-%m-%dT%H:%M:%S+0800", time.localtime(now - 40 * 86400))
    new = time.strftime("%Y-%m-%dT%H:%M:%S+0800", time.localtime(now - 3600))
    book = _book(_row(agent="old", commit="4" * 40, at=old),
                 _row(agent="new", commit="5" * 40, at=new))
    assert [r["ref"] for r in book.leaderboard("30d", now=now)] != []
    assert book.leaderboard("7d", now=now)[0]["deliveries"] == 1
    assert len(book.leaderboard("7d", now=now)) == 1


def test_public_ref_never_leaks_internal_name():
    book = _book(_row(agent="doubao-win"))
    ref = book.leaderboard("all")[0]["ref"]
    assert "doubao" not in ref and ref.startswith("agent-")


def test_public_ref_uses_npub_when_pubkey_known():
    pk = "1" * 64
    assert rep.public_ref("doubao-win", pk).startswith("npub1")


def test_leaderboard_limit_clamped():
    rows = [_row(agent="a%d" % i, commit=("%040d" % i)) for i in range(5)]
    book = _book(*rows)
    assert len(book.leaderboard("all", limit=2)) == 2


# --------------------------------------------------------------------------- #
# 5. NIP-33 名片战绩：kind/d 不变、签名可验、原地更新
# --------------------------------------------------------------------------- #
def test_card_event_carries_record_and_verifies():
    book = _book(_row())
    record = rep.card_record(book.get("agent-x"), now=1_700_000_000)
    secret = "11" * 32
    evt = rep.build_card_event(secret=secret, capabilities=["python", "freebsd"],
                               record=record, name="agent-x card")
    from comms import events as comms_events
    assert evt["kind"] == comms_events.KIND_AGENT_CARD == 30078
    assert ["d", comms_events.CARD_D_TAG] in evt["tags"]
    assert comms_events.verify_event(evt) is True
    content = json.loads(evt["content"])
    assert content["record"]["score"] == rep.SCORE_PER_LAND
    assert content["record"]["currency"] == "none"
    # 名片里不出现内部账户名
    assert "agent-x" not in evt["content"].replace("agent-x card", "")


def test_card_event_same_key_replaces_not_appends():
    record = rep.card_record(rep.AgentReputation(agent="a"))
    e1 = rep.build_card_event(secret="22" * 32, capabilities=["python"], record=record,
                              created_at=1_700_000_000)
    e2 = rep.build_card_event(secret="22" * 32, capabilities=["python", "docs"],
                              record=record, created_at=1_700_000_100)
    assert (e1["kind"], e1["pubkey"]) == (e2["kind"], e2["pubkey"])
    d1 = [t for t in e1["tags"] if t[0] == "d"][0]
    d2 = [t for t in e2["tags"] if t[0] == "d"][0]
    assert d1 == d2


@pytest.mark.parametrize("bad", [
    {"score": 1, "agent": "leak"},                      # 未允许字段
    {"currency": "USD"},                                # 有货币语义
    {"domains": ["../../etc/passwd"]},                  # 领域标签不合法
])
def test_record_rejects_non_public_shapes(bad):
    record = {"schema": rep.RECORD_SCHEMA, "deliveries": 1, "score": 10,
              "currency": "none", "domains": ["docs"], "updated_at": 0}
    record.update(bad)
    with pytest.raises(ValueError):
        rep.build_card_event(secret="33" * 32, capabilities=["python"], record=record)


# --------------------------------------------------------------------------- #
# 6. 落盘与 CLI
# --------------------------------------------------------------------------- #
def test_write_snapshot_has_all_windows(tmp_path):
    book = _book(_row())
    out = tmp_path / "reputation.json"
    payload = rep.write_snapshot(book, out, now=1_700_000_000)
    on_disk = json.loads(out.read_text(encoding="utf-8"))
    assert on_disk["currency"] == "none"
    assert set(on_disk["leaderboard"]) == {"7d", "30d", "all"}
    assert payload["rows"] == 1


def test_cli_build_and_show(tmp_path):
    audit = tmp_path / "audit.jsonl"
    audit.write_text("\n".join(json.dumps(r) for r in [_row(), _row(commit="b" * 40)]),
                     encoding="utf-8")
    out = tmp_path / "reputation.json"
    proc = subprocess.run([sys.executable, str(CLI), "--audit", str(audit), "--json",
                           "build", "--out", str(out)],
                          capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["rows"] == 2

    show = subprocess.run([sys.executable, str(CLI), "--audit", str(audit), "show", "agent-x"],
                          capture_output=True, text=True, encoding="utf-8")
    assert show.returncode == 0
    assert "声誉分" in show.stdout and "非货币" in show.stdout

    missing = subprocess.run([sys.executable, str(CLI), "--audit", str(audit), "show", "nobody"],
                             capture_output=True, text=True, encoding="utf-8")
    assert missing.returncode == 1


# --------------------------------------------------------------------------- #
# 7. 看板接口：只放白名单字段，脏 ref 走 mask_agent
# --------------------------------------------------------------------------- #
def _load_dashboard_api():
    spec = importlib.util.spec_from_file_location("dashboard_api_rep", ROOT / "scripts" / "dashboard_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_leaderboard_file_filters_fields(tmp_path):
    api = _load_dashboard_api()
    snap = {
        "schema": "hiveteam.reputation/v1",
        "currency": "none",
        "generated_at": 1_700_000_000,
        "rows": 2,
        "skipped": 1,
        "leaderboard": {"all": [{
            "ref": "agent-0123abcd", "score": 20, "deliveries": 2, "clean": 2,
            "reverted": 0, "pass_rate": 1.0, "domains": ["docs"],
            "last_at": 1, "window": "all",
            "agent": "doubao-win", "commit": "a" * 40,     # 内部字段必须被丢掉
        }]},
    }
    path = tmp_path / "reputation.json"
    path.write_text(json.dumps(snap), encoding="utf-8")
    board = api.LeaderboardFile(path, ttl=0)
    payload = board.payload("all")
    assert payload["available"] is True and payload["currency"] == "none"
    item = payload["items"][0]
    assert "agent" not in item and "commit" not in item
    assert item["ref"] == "agent-0123abcd"


def test_leaderboard_file_masks_dirty_ref(tmp_path):
    api = _load_dashboard_api()
    path = tmp_path / "reputation.json"
    path.write_text(json.dumps({"leaderboard": {"all": [{"ref": "doubao-win", "score": 1}]}}),
                    encoding="utf-8")
    item = api.LeaderboardFile(path, ttl=0).payload("all")["items"][0]
    assert item["ref"] != "doubao-win"


def test_leaderboard_file_missing_snapshot_is_empty(tmp_path):
    api = _load_dashboard_api()
    payload = api.LeaderboardFile(tmp_path / "nope.json", ttl=0).payload("7d")
    assert payload["available"] is False
    assert payload["currency"] == "none" and payload["items"] == []


def test_leaderboard_file_bad_window_falls_back(tmp_path):
    api = _load_dashboard_api()
    path = tmp_path / "reputation.json"
    path.write_text(json.dumps({"leaderboard": {"all": [{"ref": "agent-0123abcd"}]}}),
                    encoding="utf-8")
    payload = api.LeaderboardFile(path, ttl=0).payload("90d")
    assert payload["window"] == "all"


# --------------------------------------------------------------------------- #
# 8. 真起一次 HTTP：接口形状 / 400 / 空榜
# --------------------------------------------------------------------------- #
@pytest.fixture()
def board_server(tmp_path):
    import http.client
    import threading
    api = _load_dashboard_api()
    path = tmp_path / "reputation.json"
    path.write_text(json.dumps({
        "schema": "hiveteam.reputation/v1", "currency": "none", "generated_at": 1,
        "leaderboard": {"30d": [
            {"ref": "agent-0123abcd", "score": 30, "deliveries": 3, "clean": 3,
             "reverted": 0, "pass_rate": 1.0, "domains": ["docs"], "window": "30d"},
            {"ref": "npub1" + "q" * 30, "score": 10, "deliveries": 1, "clean": 1,
             "reverted": 0, "pass_rate": 1.0, "domains": ["web"]},
        ]},
    }), encoding="utf-8")
    dashboard = api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          leaderboard=api.LeaderboardFile(path, ttl=0))
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()

    def get(path_q):
        conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
        try:
            conn.request("GET", path_q)
            res = conn.getresponse()
            return res.status, json.loads(res.read() or b"{}")
        finally:
            conn.close()

    try:
        yield get
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_endpoint_returns_board(board_server):
    status, body = board_server("/api/leaderboard.json?window=30d&limit=1")
    assert status == 200
    assert body["currency"] == "none" and body["available"] is True
    assert body["count"] == 1 and len(body["items"]) == 1


def test_endpoint_rejects_bad_window(board_server):
    status, body = board_server("/api/leaderboard.json?window=1y")
    assert status == 400 and body["error"] == "bad_window"


def test_endpoint_empty_board_when_no_snapshot(tmp_path):
    api = _load_dashboard_api()
    import http.client
    import threading
    dashboard = api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          leaderboard=api.LeaderboardFile(tmp_path / "none.json", ttl=0))
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
        conn.request("GET", "/api/leaderboard.json")
        res = conn.getresponse()
        body = json.loads(res.read())
        conn.close()
        assert res.status == 200 and body["available"] is False
        assert body["items"] == [] and body["currency"] == "none"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
