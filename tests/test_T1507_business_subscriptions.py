# -*- coding: utf-8 -*-
"""T-1507 验收：只读订阅清单 GET /api/business/subscriptions + 页面订阅区。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

HTML = ROOT / "web" / "dashboard.html"
WEBHOOK_TARGET = "https://hooks.example.com/services/SECRET-TOKEN-XYZ?token=abc123"
EMAIL_TARGET = "zhangsan@example.com"


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "alpha",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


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
    subs = tmp_path / "subs.json"
    subs.write_text(json.dumps({
        "schema": "hiveteam.business-subscriptions/v1",
        "subscriptions": [
            {"id": "sub_1", "series": "alpha", "channel": "webhook",
             "target": WEBHOOK_TARGET, "label": "周报群", "active": True,
             "week": "2026-W52", "created_at": "2026-12-28T09:00:00+08:00"},
            {"id": "sub_2", "series": "alpha", "channel": "email",
             "target": EMAIL_TARGET, "label": "", "active": True,
             "created_at": "2026-12-29T09:00:00+08:00"},
            {"id": "sub_3", "series": "beta", "channel": "webhook",
             "target": "https://other.example.com/hook", "label": "", "active": True,
             "created_at": "2026-12-29T10:00:00+08:00"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(subs))
    tenants = tmp_path / "tenants.json"
    tenants.write_text(json.dumps({
        "schema": "hiveteam.tenants/v1",
        "tenants": [
            {"tenant": "t1", "name": "租户一", "series": ["alpha"]},
            {"tenant": "t2", "name": "租户二", "series": ["beta"]},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tenants))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord, "subs": subs}


def test_mask_target_rules():
    hook = bv.mask_target("webhook", WEBHOOK_TARGET)
    assert "hooks.example.com" in hook
    assert "SECRET-TOKEN-XYZ" not in hook and "token=abc123" not in hook and "/services" not in hook
    assert hook != WEBHOOK_TARGET
    assert bv.mask_target("webhook", "https://onlyhost.example.com") != "https://onlyhost.example.com"

    email = bv.mask_target("email", EMAIL_TARGET)
    assert email == "zh***@example.com"
    assert "zhangsan" not in email
    assert bv.mask_target("email", "a@example.com") == "a***@example.com"
    assert bv.mask_target("email", "nope") == "***"
    assert bv.mask_target("dry-run", "") == ""
    assert bv.mask_target("dry-run", "short") == "***"
    assert bv.mask_target("dry-run", "abcdefghijklm") == "abcd***jklm"
    assert bv.mask_target("webhook", "not-a-url") == "***"


def test_api_subscriptions_masked_and_filtered(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/business/subscriptions?series=alpha")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-subscriptions/v1"
        assert data["series"] == "alpha"
        subs = data["subscriptions"]
        assert len(subs) == 2  # 只含 alpha，不含 beta
        assert all(set(x.keys()) == {"series", "channel", "target_masked", "week", "created_at"}
                   for x in subs)
        assert subs[0]["channel"] == "webhook"
        assert subs[0]["week"] == "2026-W52"
        assert "hooks.example.com" in subs[0]["target_masked"]
        assert subs[1]["target_masked"] == "zh***@example.com"
        # 响应 JSON 不含完整 target 原文/secret
        text = body.decode("utf-8")
        assert WEBHOOK_TARGET not in text
        assert "SECRET-TOKEN-XYZ" not in text and "abc123" not in text
        assert EMAIL_TARGET not in text and "zhangsan" not in text
        assert "sub_1" not in text
    finally:
        _stop(srv, thread)


def test_api_subscriptions_errors_and_tenant(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/business/subscriptions")
        assert status == 400 and json.loads(body)["error"] == "series_required"

        status, body = _get(srv, "/api/business/subscriptions?series=Bad%20Series")
        assert status == 400 and json.loads(body)["error"] == "bad_series"

        for q in ("series=alpha&share=x", "share=x", "share="):
            status, body = _get(srv, f"/api/business/subscriptions?{q}")
            assert status == 403 and json.loads(body)["error"] == "audit_forbidden"

        status, body = _get(srv, "/api/business/subscriptions?series=alpha&tenant=nope")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"

        status, body = _get(srv, "/api/business/subscriptions?series=alpha&tenant=t2")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"

        status, body = _get(srv, "/api/business/subscriptions?series=alpha&tenant=t1")
        assert status == 200
        assert len(json.loads(body)["subscriptions"]) == 2
    finally:
        _stop(srv, thread)


def test_page_has_subscriptions_section_and_hides_in_share():
    html = HTML.read_text(encoding="utf-8")
    assert 'id="bizSubscriptionsWrap"' in html
    assert "function loadBusinessSubscriptions" in html
    assert "/api/business/subscriptions?series=" in html
    assert "function renderBusinessSubscriptions" in html
    # share 模式隐藏订阅区
    idx = html.index("function renderBusinessSubscriptions")
    snippet = html[idx:idx + 600]
    assert "bizShareValue" in snippet and "hidden = true" in snippet
    # 403 过期/吊销提示文案已接入
    assert "share_expired" in html and "share_revoked" in html