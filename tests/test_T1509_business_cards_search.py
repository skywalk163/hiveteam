# -*- coding: utf-8 -*-
"""T-1509 验收：业务卡片搜索/筛选/分页 GET /api/business/cards（外部安全字段）。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

SECRET = "test-secret-for-T1509-0123456789abcdef"
HTML = ROOT / "web" / "dashboard.html"
SAFE_KEYS = {"id", "series", "title", "state_label", "business_outcome",
             "demo_ref", "demo_status", "updated_at"}


def _card(tid, **extra):
    card = {
        "id": tid, "title": "工程标题-" + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "alpha",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


def _cards():
    return [
        _card("T-1401", state="done", business_outcome="周报自动化上线，财务少做手工表",
              demo_ref="https://example.com/demo/1", updated_at="2026-12-28T10:00:00+08:00",
              finished_at="2026-12-28T10:00:00+08:00"),
        _card("T-1402", state="running", business_outcome="合同审批看板",
              updated_at="2026-12-29T10:00:00+08:00",
              claimed_at="2026-12-29T10:00:00+08:00"),
        _card("T-1403", state="done", business_outcome="客户回款提醒",
              demo_ref="", updated_at="2026-12-27T10:00:00+08:00",
              finished_at="2026-12-27T10:00:00+08:00"),
        _card("T-1404", state="blocked", blocked_reason="等待 Discovery 签字",
              business_outcome="", updated_at="2026-12-26T10:00:00+08:00",
              claimed_at="2026-12-26T10:00:00+08:00"),
        _card("T-1405", series="beta", state="done", business_outcome="别的组",
              finished_at="2026-12-29T11:00:00+08:00"),
    ]


def _serve(cards, hive_dir):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0,
                          hive_dir=str(hive_dir), business_map="")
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
        return resp.status, resp.read()
    finally:
        conn.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_REVOKED", str(tmp_path / "revoked.json"))
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_RATE_LIMIT", raising=False)
    monkeypatch.delenv("HIVE_BUSINESS_NOW", raising=False)
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord}


def test_pure_list_search_filter_paging():
    out = bv.list_business_cards(_cards(), "alpha", limit=2, offset=0)
    assert out["schema"] == "hiveteam.business-cards/v1"
    assert out["series"] == "alpha" and out["total"] == 4
    assert out["limit"] == 2 and out["offset"] == 0
    assert len(out["cards"]) == 2
    # 时间倒序：T-1402(12-29) 在前，T-1401(12-28) 第二
    assert [c["id"] for c in out["cards"]] == ["T-1402", "T-1401"]
    for c in out["cards"]:
        assert set(c.keys()) == SAFE_KEYS
        assert c["series"] == "alpha"

    page2 = bv.list_business_cards(_cards(), "alpha", limit=2, offset=2)
    assert [c["id"] for c in page2["cards"]] == ["T-1403", "T-1404"]
    assert page2["total"] == 4

    # q 关键词（大小写不敏感，匹配业务标题/business_outcome）
    q1 = bv.list_business_cards(_cards(), "alpha", q="财务")
    assert [c["id"] for c in q1["cards"]] == ["T-1401"]
    q2 = bv.list_business_cards(_cards(), "alpha", q="合同审批")
    assert [c["id"] for c in q2["cards"]] == ["T-1402"]

    # state 按外部状态文案过滤
    done = bv.list_business_cards(_cards(), "alpha", state="已验证可用")
    assert {c["id"] for c in done["cards"]} == {"T-1401", "T-1403"}
    blocked = bv.list_business_cards(_cards(), "alpha", state="等待业务负责人确认问题")
    assert [c["id"] for c in blocked["cards"]] == ["T-1404"]

    # 业务口径 title：business_outcome 优先，不泄露工程标题
    for c in out["cards"] + page2["cards"]:
        assert "工程标题" not in json.dumps(c, ensure_ascii=False)


def test_api_cards_safe_fields_and_paging(env):
    srv, thread = _serve(_cards(), env["coord"])
    try:
        status, body = _get(srv, "/api/business/cards?series=alpha&limit=2&offset=0")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-cards/v1"
        assert data["total"] == 4 and data["limit"] == 2 and data["offset"] == 0
        assert [c["id"] for c in data["cards"]] == ["T-1402", "T-1401"]
        text = body.decode("utf-8")
        for forbidden in ("owner", "doubao-mac", "blocked_reason", "工程标题", '"state"', "paths"):
            assert forbidden not in text, forbidden
        for c in data["cards"]:
            assert set(c.keys()) == SAFE_KEYS

        status, body = _get(srv, "/api/business/cards?series=alpha&limit=2&offset=2")
        assert status == 200
        data = json.loads(body)
        assert [c["id"] for c in data["cards"]] == ["T-1403", "T-1404"]

        status, body = _get(srv, "/api/business/cards?series=alpha&q=%E8%B4%A2%E5%8A%A1")  # 财务
        assert status == 200
        assert [c["id"] for c in json.loads(body)["cards"]] == ["T-1401"]

        status, body = _get(srv, "/api/business/cards?series=alpha&state=" +
                            "%E5%B7%B2%E9%AA%8C%E8%AF%81%E5%8F%AF%E7%94%A8")  # 已验证可用
        assert status == 200
        assert {c["id"] for c in json.loads(body)["cards"]} == {"T-1401", "T-1403"}
    finally:
        _stop(srv, thread)


def test_api_cards_errors_and_share(env, monkeypatch):
    token_alpha = bs.mint("alpha", minutes=30)
    token_expired = bs.mint("alpha", ttl=10, now=time.time() - 3600)
    srv, thread = _serve(_cards(), env["coord"])
    try:
        status, body = _get(srv, "/api/business/cards")
        assert status == 400 and json.loads(body)["error"] == "series_required"

        status, body = _get(srv, "/api/business/cards?series=Bad%20Series")
        assert status == 400 and json.loads(body)["error"] == "bad_series"

        for bad in ("abc", "-1", "0", "101"):
            status, body = _get(srv, f"/api/business/cards?series=alpha&limit={bad}")
            assert status == 400 and json.loads(body)["error"] == "bad_paging", bad
        for bad in ("abc", "-1"):
            status, body = _get(srv, f"/api/business/cards?series=alpha&offset={bad}")
            assert status == 400 and json.loads(body)["error"] == "bad_paging", bad

        # share 同组可用，跨组 403 share_scope_denied
        status, body = _get(
            srv, f"/api/business/cards?series=alpha&share={token_alpha['token']}&limit=2")
        assert status == 200, body[:200]
        assert json.loads(body)["total"] == 4
        status, body = _get(
            srv, f"/api/business/cards?series=beta&share={token_alpha['token']}")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        # share 不带 series → 用 token.series
        status, body = _get(
            srv, f"/api/business/cards?share={token_alpha['token']}")
        assert status == 200 and json.loads(body)["series"] == "alpha"
        # 过期 token → 403 share_expired
        status, body = _get(
            srv, f"/api/business/cards?share={token_expired['token']}")
        assert status == 403 and json.loads(body)["error"] == "share_expired"
    finally:
        _stop(srv, thread)


def test_page_cards_controls_static():
    html = HTML.read_text(encoding="utf-8")
    for token in ('id="bizCardsSearchWrap"', 'id="bizCardsSearchInput"',
                  'id="bizCardsStateSelect"', "function loadBusinessCards",
                  "function renderBusinessCards", "function bindBusinessCards",
                  "/api/business/cards?series="):
        assert token in html, token
    idx = html.index("function renderBusinessCards")
    snippet = html[idx:idx + 700]
    assert "bizShareValue" in snippet and "hidden = true" in snippet
    assert '"bizHistoryWrap", "bizHealthBar", "bizMetricsBar"' in html