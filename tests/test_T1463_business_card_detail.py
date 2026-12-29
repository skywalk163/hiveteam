# -*- coding: utf-8 -*-
"""T-1463 验收：GET /api/business/card + 业务视图只读详情抽屉。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
NOW = "2026-12-28T12:00:00+08:00"


def _card(tid="T-1401", series="alpha", **extra):
    card = {
        "id": tid, "title": "内部工程标题 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": series,
        "updated_at": NOW, "finished_at": "", "paths": ["scripts/internal.py"],
        "needs": ["code"], "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


def _cards():
    return [
        _card("A-1", "alpha", state="done", title="内部代码任务一标题",
              business_outcome="业务结果一：周报自动生成", demo_ref="https://example.com/demo/a",
              blocked_reason=""),
        _card("A-2", "alpha", state="blocked", title="内部代码任务二标题",
              business_outcome="", blocked_reason="等待 Discovery 签字"),
        _card("B-1", "beta", state="done", title="Beta 内部标题",
              business_outcome="Beta 业务结果", demo_ref="docs/b.md"),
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
    coord = tmp_path / "coord"
    coord.mkdir()
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1463-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    return {"tmp": tmp_path, "coord": coord}


# ---------------- 纯函数 ----------------
def test_business_card_detail_fields_and_sanitization():
    out = bv.business_card_detail(_cards(), "alpha", "A-1")
    assert out is not None
    assert set(out) == {"id", "series", "title", "state_label", "business_outcome",
                        "demo_ref", "demo_status", "updated_at"}
    assert out["id"] == "A-1" and out["series"] == "alpha"
    assert out["title"] == "业务结果一：周报自动生成"  # 业务口径，不是内部工程标题
    assert out["business_outcome"] == "业务结果一：周报自动生成"
    assert out["demo_ref"] == "https://example.com/demo/a"
    assert out["demo_status"]["shape_ok"] is True and out["demo_status"]["kind"] == "url"
    assert out["updated_at"] == NOW
    text = json.dumps(out, ensure_ascii=False)
    for forbidden in ("内部代码任务一标题", "blocked_reason", "card_title",
                      "scripts/internal.py", "doubao-mac", '"state"'):
        assert forbidden not in text

    # 阻塞卡：state_label 用业务阻塞文案，不暴露 blocked 枚举
    out2 = bv.business_card_detail(_cards(), "alpha", "A-2")
    assert out2 is not None
    assert set(out2) == {"id", "series", "title", "state_label", "business_outcome",
                         "demo_ref", "demo_status", "updated_at"}
    assert out2["state_label"] == "等待业务负责人确认问题"
    assert "blocked" not in json.dumps(out2, ensure_ascii=False)

    # 跨组 / 不存在 → None
    assert bv.business_card_detail(_cards(), "alpha", "B-1") is None
    assert bv.business_card_detail(_cards(), "beta", "A-1") is None
    assert bv.business_card_detail(_cards(), "alpha", "T-9999") is None
    assert bv.business_card_detail(_cards(), "", "A-1") is None


# ---------------- API ----------------
def test_api_card_normal_and_errors(env):
    srv, thread = _serve(_cards(), env["coord"])
    try:
        status, body = _get(srv, "/api/business/card?series=alpha&id=A-1")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-card/v1"
        assert data["series"] == "alpha" and data["card"]["id"] == "A-1"
        assert set(data["card"]) == {"id", "series", "title", "state_label",
                                     "business_outcome", "demo_ref", "demo_status",
                                     "updated_at"}
        text = body.decode("utf-8")
        for forbidden in ("内部代码任务一标题", "blocked_reason", "card_title",
                          "scripts/internal.py", '"state"'):
            assert forbidden not in text

        # 阻塞卡详情同样安全
        status, body = _get(srv, "/api/business/card?series=alpha&id=A-2")
        assert status == 200
        data2 = json.loads(body)
        assert data2["card"]["state_label"] == "等待业务负责人确认问题"
        assert "blocked_reason" not in body.decode("utf-8")

        # 404 card_not_found（不存在 id / 跨组 id / 不存在组）
        for q in ("series=alpha&id=T-9999", "series=alpha&id=B-1", "series=ghost&id=A-1"):
            status, body = _get(srv, f"/api/business/card?{q}")
            assert status == 404, (q, body)
            assert json.loads(body)["error"] == "card_not_found"

        # 400 bad_request（缺 series / 缺 id / 非法 series）
        for q in ("series=alpha", "id=A-1", "series=Bad%20Series&id=A-1"):
            status, body = _get(srv, f"/api/business/card?{q}")
            assert status == 400, (q, body)
            assert json.loads(body)["error"] == "bad_request"
    finally:
        _stop(srv, thread)


def test_api_card_share_scope(env):
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    token_beta = bs.mint("beta", minutes=30)["token"]
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # 同组 200
        status, body = _get(srv, f"/api/business/card?series=alpha&id=A-1&share={token_alpha}")
        assert status == 200, body[:300]
        assert json.loads(body)["card"]["id"] == "A-1"

        # 跨组 → 403 share_scope_denied
        status, body = _get(srv, f"/api/business/card?series=beta&id=B-1&share={token_alpha}")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        status, body = _get(srv, f"/api/business/card?series=alpha&id=A-1&share={token_beta}")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"

        # series 缺省：使用 token.series，不返回跨组卡
        status, body = _get(srv, f"/api/business/card?id=A-1&share={token_alpha}")
        assert status == 200 and json.loads(body)["series"] == "alpha"
        status, body = _get(srv, f"/api/business/card?id=B-1&share={token_alpha}")
        assert status == 404 and json.loads(body)["error"] == "card_not_found"

        # 无效 token → 401
        status, body = _get(srv, "/api/business/card?series=alpha&id=A-1&share=bad")
        assert status == 401 and json.loads(body)["error"] == "share_invalid"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_card_drawer():
    assert 'id="bizCardDrawer"' in HTML
    assert 'id="bizCardDrawerClose"' in HTML
    assert 'id="bizCardDrawerBody"' in HTML
    assert 'aria-label="关闭详情"' in HTML
    assert "/api/business/card?series=" in HTML
    assert "function openBusinessCardDetail" in HTML
    assert "function renderBusinessCardDetail" in HTML
    assert "function closeBusinessCardDrawer" in HTML
    assert "function bindBusinessCardDetail" in HTML
    assert "bindBusinessCardDetail();" in HTML
    assert "bizCardDetailUrl(tid)" in HTML
    assert "bizShareValue" in HTML[HTML.index("function bizCardDetailUrl"):HTML.index("function closeBusinessCardDrawer")]
    assert "详情暂时读不到" in HTML
    assert 'data-biz-detail="1"' in HTML
    detail_fn = HTML[HTML.index("function bindBusinessCardDetail"):]
    detail_fn = detail_fn[:detail_fn.index("function renderBusinessHealth")]
    assert "openBusinessCardDetail(tid)" in detail_fn
    assert "closeBusinessCardDrawer" in detail_fn
    assert "bizCardDrawerClose" in detail_fn
    render_fn = HTML[HTML.index("function renderBusinessCardDetail"):]
    render_fn = render_fn[:render_fn.index("function openBusinessCardDetail")]
    for label in ("标题", "业务结果", "状态", "demo", "更新时间"):
        assert label in render_fn