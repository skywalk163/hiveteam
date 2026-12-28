# -*- coding: utf-8 -*-
"""T-1380 验收：对外投影透传 FDE 字段 + /api/summary 系列阻塞数。

覆盖：
  * FDE 卡在 /api/summary cards、单卡详情与 /api/tasks.json 透出 4 个字段；
  * business_outcome / demo_ref / blocked_reason 自由文本走 sanitize_text()，
    含 Windows 路径或内网 IP 时脱敏、整卡不被 projection_skipped；
  * series 聚合 blocked = blocked_reason 非空 或 state == "blocked" 的卡数；
  * 老卡（无 FDE 字段）输出不新增键（字节级兼容）；
  * 反证：不在白名单的字段（包括 discovery_ref）仍被丢弃。
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import public_projection as pp  # noqa: E402
import dashboard_api as api  # noqa: E402

FDE_KEYS = {"discovery_status", "business_outcome", "demo_ref", "blocked_reason"}
NOW = "2026-12-28T12:00:00+08:00"


def _card(tid="T-1380", **extra):
    card = {
        "id": tid,
        "title": "对外投影 FDE 字段",
        "state": "running",
        "owner": "doubao-win",
        "priority": "P0",
        "repo": "hiveteam",
        "series": "internal-light",
        "updated_at": NOW,
        "finished_at": "",
        "paths": ["scripts"],
        "needs": ["code"],
        "verify": ["pytest -q tests/test_T1380_fde_projection.py"],
    }
    card.update(extra)
    return card


def _fde_card(tid="T-1380", **extra):
    base = {
        "discovery_status": "signed",
        "business_outcome": "仓库盘点每天少做 3 次手工核对",
        "demo_ref": "https://example.com/demo/internal-light",
    }
    base.update(extra)
    return _card(tid, **base)


def _old_card(tid="T-0001", **extra):
    return _card(tid, state="ready", owner="", series="legacy", **extra)


def _serve(cards):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, thread


def _stop(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 投影层：4 字段透出 + 脱敏 + 老卡零新增键
# --------------------------------------------------------------------------- #
def test_fde_card_fields_in_summary_and_detail():
    card = _fde_card()
    out = api.aggregate([card], generated_at=NOW)
    row = next(c for c in out["cards"] if c["id"] == "T-1380")
    assert row["discovery_status"] == "signed"
    assert row["business_outcome"] == "仓库盘点每天少做 3 次手工核对"
    assert row["demo_ref"] == "https://example.com/demo/internal-light"
    assert out["meta"].get("projection_skipped_total", 0) == 0

    detail = api._card_detail(card)
    assert detail["discovery_status"] == "signed"
    assert detail["business_outcome"] == "仓库盘点每天少做 3 次手工核对"
    assert detail["demo_ref"] == "https://example.com/demo/internal-light"


def test_business_outcome_is_sanitized_without_dropping_card():
    dirty = (
        r"C:\Users\skywalk\reports\盘点.xlsx 与 192.168.1.5 上的脚本，"
        "由 doubao-win 每晚跑，仓库盘点每天少做 3 次手工核对"
    )
    card = _fde_card(tid="T-1381", business_outcome=dirty,
                     demo_ref=r"C:\Users\skywalk\demo\index.html")
    out = api.aggregate([card], generated_at=NOW)
    ids = {c["id"] for c in out["cards"]}
    assert "T-1381" in ids, "脱敏后应保留整卡，不能进 projection_skipped"
    assert out["meta"].get("projection_skipped_total", 0) == 0
    row = next(c for c in out["cards"] if c["id"] == "T-1381")
    text = json.dumps(row, ensure_ascii=False)
    for leaked in ("C:\\\\Users", "192.168.1.5", "doubao-win"):
        assert leaked not in text
    assert "[已脱敏]" in row["business_outcome"]
    assert "[已脱敏]" in row["demo_ref"]
    # 同一段文本经过 detail 也一样脱敏
    detail = api._card_detail(card)
    assert "C:\\\\Users" not in detail["business_outcome"]
    assert "192.168.1.5" not in detail["business_outcome"]
    assert "doubao-win" not in detail["business_outcome"]


def test_old_card_projection_has_no_new_keys():
    old = _old_card()
    view = pp.project_card(old)
    detail = pp.project_card(old, detail=True)
    assert not (FDE_KEYS & set(view))
    assert not (FDE_KEYS & set(detail))


def test_blocked_reason_exposed_when_present():
    card = _fde_card(tid="T-1382", discovery_status="pending",
                     business_outcome="仓库盘点每天少做 3 次手工核对",
                     blocked_reason="等待 Discovery 签字")
    out = api.aggregate([card], generated_at=NOW)
    row = next(c for c in out["cards"] if c["id"] == "T-1382")
    assert row["blocked_reason"] == "等待 Discovery 签字"
    assert row["discovery_status"] == "pending"


# --------------------------------------------------------------------------- #
# series 聚合 blocked
# --------------------------------------------------------------------------- #
def test_series_blocked_counts_reason_and_blocked_state():
    cards = [
        _fde_card(tid="T-1401", state="ready", owner="",
                  discovery_status="pending", blocked_reason="等待 Discovery 签字"),
        _card(tid="T-1402", state="blocked", owner=""),
        _fde_card(tid="T-1403", state="done", owner="doubao-win"),
        _card(tid="T-1404", state="running", series="other"),
    ]
    out = api.aggregate(cards, generated_at=NOW)
    series = {s["name"]: s for s in out["series"]}
    assert series["internal-light"]["total"] == 3
    assert series["internal-light"]["blocked"] == 2
    assert series["other"]["blocked"] == 0
    # 其余既有字段语义不变
    assert series["internal-light"]["done"] == 1
    assert series["internal-light"]["running"] == 0


# --------------------------------------------------------------------------- #
# /api/tasks.json：有值才写
# --------------------------------------------------------------------------- #
def test_tasks_json_exposes_fde_fields_only_when_present():
    cards = [
        _fde_card(tid="T-1410", state="ready", owner="",
                  discovery_status="pending", blocked_reason="等待 Discovery 签字"),
        _old_card(tid="T-0001"),
    ]
    srv, thread = _serve(cards)
    try:
        status, body = _get(srv, "/api/tasks.json")
    finally:
        _stop(srv, thread)
    assert status == 200
    payload = json.loads(body)
    tasks = {t["id"]: t for t in payload["tasks"]}
    fde = tasks["T-1410"]
    assert fde["discovery_status"] == "pending"
    assert fde["business_outcome"] == "仓库盘点每天少做 3 次手工核对"
    assert fde["demo_ref"].startswith("https://")
    assert fde["blocked_reason"] == "等待 Discovery 签字"
    old = tasks["T-0001"]
    assert not (FDE_KEYS & set(old)), "老卡不应新增 FDE 键"
    assert set(old) == {"id", "title", "repo", "priority", "series", "needs",
                        "paths", "verify", "complexity", "updated_at"}


# --------------------------------------------------------------------------- #
# 反证：白名单外字段仍被丢弃
# --------------------------------------------------------------------------- #
def test_unknown_fields_including_discovery_ref_still_dropped():
    card = _fde_card(discovery_ref="discovery/internal-light.md",
                     internal_note="secret", future_field="x")
    view = pp.project_card(card)
    detail = pp.project_card(card, detail=True)
    for leaked in ("discovery_ref", "internal_note", "future_field"):
        assert leaked not in view
        assert leaked not in detail


def test_schema_has_fde_properties_matching_whitelist():
    schema = json.loads((ROOT / "contracts" / "public-card.schema.json").read_text(encoding="utf-8"))
    props = schema["properties"]
    for key in FDE_KEYS:
        assert key in props, key
        assert key in pp.PUBLIC_CARD_FIELDS, key
    assert props["discovery_status"]["enum"] == ["unreferenced", "pending", "signed", "expired"]
    assert schema["additionalProperties"] is False