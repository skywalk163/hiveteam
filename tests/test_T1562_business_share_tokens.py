# -*- coding: utf-8 -*-
"""T-1562 验收：分享令牌管理 GET /api/business/share/tokens + 页面只读状态区。

覆盖：jti 脱敏、状态 active/expired/revoked、expires_at/created_at、不含
secret/token 正文；share → 403 audit_forbidden；缺 series 400 series_required；
非法 series 400 bad_series；非法 tenant 404；页面业务视图分享区渲染只读令牌状态。
不改签发/校验语义。
"""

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
import dashboard_api as api  # noqa: E402

SECRET = "test-secret-for-T1562-0123456789abcdef"
NOW = 1_800_000_000


def _card():
    return {
        "id": "T-1401", "title": "任务 T-1401", "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "fde-v06",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_REVOKED", str(tmp_path / "revoked.json"))
    monkeypatch.setenv("HIVE_BUSINESS_NOW", str(NOW))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    coord = tmp_path / "coord"
    coord.mkdir()
    dash = api.Dashboard(api.StaticStatus([_card()]), ttl=60.0, cache_file=None,
                         source_label="test")
    dash.refresh(force=True)
    srv = api.make_server(dash, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0,
                          hive_dir=str(coord), business_map="")
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv, tmp_path
    finally:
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


def test_tokens_endpoint_status_and_masking(env):
    srv, _ = env
    active = bs.mint("fde-v06", ttl=3600, now=NOW)
    expired = bs.mint("fde-v06", ttl=60, now=NOW - 120)
    revoked = bs.mint("fde-v06", ttl=3600, now=NOW)
    bs.revoke(revoked["jti"], by="admin")
    other = bs.mint("other", ttl=3600, now=NOW)

    code, raw = _get(srv, "/api/business/share/tokens?series=fde-v06")
    assert code == 200
    data = json.loads(raw.decode("utf-8"))
    assert data["schema"] == "hiveteam.business-share-tokens/v1"
    assert data["series"] == "fde-v06"
    tokens = data["tokens"]
    assert len(tokens) == 3
    status_by_mask = {t["jti_masked"]: t["status"] for t in tokens}
    assert status_by_mask[bs.mask_jti(active["jti"])] == "active"
    assert status_by_mask[bs.mask_jti(expired["jti"])] == "expired"
    assert status_by_mask[bs.mask_jti(revoked["jti"])] == "revoked"
    assert bs.mask_jti(other["jti"]) not in status_by_mask
    for t in tokens:
        assert set(t) == {"jti_masked", "status", "expires_at", "created_at"}
        assert "****" in t["jti_masked"]
        assert t["expires_at"] and t["created_at"]
    text = raw.decode("utf-8")
    assert SECRET not in text
    assert active["token"] not in text and other["token"] not in text


def test_tokens_guards(env):
    srv, _ = env
    code, raw = _get(srv, "/api/business/share/tokens?series=fde-v06&share=abc")
    assert code == 403 and json.loads(raw)["error"] == "audit_forbidden"
    code, raw = _get(srv, "/api/business/share/tokens")
    assert code == 400 and json.loads(raw)["error"] == "series_required"
    code, raw = _get(srv, "/api/business/share/tokens?series=Bad_Series")
    assert code == 400 and json.loads(raw)["error"] == "bad_series"
    code, raw = _get(srv, "/api/business/share/tokens?series=fde-v06&tenant=unknown")
    assert code == 404 and json.loads(raw)["error"] == "tenant_not_found"
    # POST 不放行
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("POST", "/api/business/share/tokens?series=fde-v06", body=b"{}")
        assert conn.getresponse().status == 404
    finally:
        conn.close()


def test_page_has_readonly_token_status_area():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="bizTokensWrap"' in html
    assert 'id="bizTokenList"' in html
    assert "分享令牌状态" in html
    assert "只读" in html
    assert "/api/business/share/tokens?series=" in html
    assert "loadBusinessShareTokens(groupName)" in html
