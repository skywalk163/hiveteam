# -*- coding: utf-8 -*-
"""T-1424 验收：业务视图多租户过滤（config/tenants.json + /api/business?tenant= + 页面 tenant=）。"""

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

NOW = "2026-12-28T12:00:00+08:00"
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")

TENANTS = {
    "schema": "hiveteam.tenants/v1",
    "tenants": [
        {"tenant": "default", "name": "默认租户", "series": ["internal-light"]},
        {"tenant": "acme", "name": "ACME 客户", "series": ["other-series", "acme-extra"]},
    ],
}


def _card(tid="T-1401", **extra):
    card = {
        "id": tid,
        "title": "任务 " + tid,
        "state": "running",
        "owner": "doubao-mac",
        "priority": "P0",
        "repo": "hiveteam",
        "series": "internal-light",
        "updated_at": NOW,
        "finished_at": "",
        "paths": ["scripts"],
        "needs": ["code"],
        "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


def _cards():
    return [
        _card("T-1401", state="done", discovery_status="signed",
              title="投影白名单透传 FDE 字段",
              business_outcome="周报前少做 3 次手工核对，一眼看到能用的结果",
              demo_ref="https://example.com/demo/internal-light",
              result_agent="周明"),
        _card("T-1402", state="running", title="业务视图页面",
              business_outcome="打开一屏回答三问"),
        _card("T-1410", state="done", series="other-series", title="另一个客户组任务",
              business_outcome="客户专属交付结果",
              demo_ref="https://example.com/demo/other", result_agent="李雷"),
        _card("T-1411", state="running", series="acme-extra", title="ACME 附加任务",
              business_outcome="ACME 附加能力"),
        _card("T-1412", state="running", series="third-series", title="未归属租户的组"),
    ]


def _serve(cards, hive_dir, first_wait=1.0):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=first_wait,
                          hive_dir=str(hive_dir), business_map="")
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, thread


def _stop(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _request(srv, method, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1424-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps(TENANTS, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tenants_path))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord, "tenants": tenants_path}


# ---------------- 纯函数 ----------------
def test_default_tenants_config_schema():
    data = json.loads((ROOT / "config" / "tenants.json").read_text(encoding="utf-8"))
    assert data["schema"] == "hiveteam.tenants/v1"
    tenants = data["tenants"]
    assert any(t["tenant"] == "default" for t in tenants)
    default = next(t for t in tenants if t["tenant"] == "default")
    assert "internal-light" in default["series"]
    assert default.get("name")


def test_load_tenants_env_override_and_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "missing.json"))
    assert bv.load_tenants() == []

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert bv.load_tenants(str(bad)) == []

    wrong_schema = tmp_path / "wrong.json"
    wrong_schema.write_text(json.dumps({"schema": "x/v0", "tenants": []}), encoding="utf-8")
    assert bv.load_tenants(str(wrong_schema)) == []

    good = tmp_path / "good.json"
    good.write_text(json.dumps(TENANTS, ensure_ascii=False), encoding="utf-8")
    tenants = bv.load_tenants(str(good))
    assert [t["tenant"] for t in tenants] == ["default", "acme"]
    assert tenants[1]["name"] == "ACME 客户"
    assert tenants[1]["series"] == ["other-series", "acme-extra"]
    assert bv.tenant_for_series("other-series", tenants) == "acme"
    assert bv.tenant_for_series("nope", tenants) is None


def test_filter_by_tenant_pure():
    tenants = [
        {"tenant": "default", "name": "默认租户", "series": ["internal-light"]},
        {"tenant": "acme", "name": "ACME 客户", "series": ["other-series"]},
    ]
    payload = {
        "group": None,
        "groups": [{"name": "internal-light"}, {"name": "other-series"}, {"name": "third"}],
        "overview": [{"name": "internal-light"}, {"name": "other-series"}, {"name": "third"}],
    }
    # 无 tenant：原样返回（副本）
    same = bv.filter_by_tenant(payload, "", tenants)
    assert same["groups"] == payload["groups"]
    assert "tenant" not in same

    out = bv.filter_by_tenant(payload, "acme", tenants)
    assert out["tenant"] == {"id": "acme", "name": "ACME 客户", "series": ["other-series"]}
    assert [g["name"] for g in out["groups"]] == ["other-series"]
    assert [g["name"] for g in out["overview"]] == ["other-series"]

    missing = bv.filter_by_tenant(payload, "ghost", tenants)
    assert missing["error"] == "tenant_not_found"

    selected_out = {"group": "other-series", "series": "other-series",
                    "groups": [{"name": "other-series"}], "ready": [{"id": "T-1"}]}
    denied = bv.filter_by_tenant(selected_out, "default", tenants)
    assert denied["error"] == "tenant_scope_denied"
    assert "ready" not in denied
    allowed = bv.filter_by_tenant(selected_out, "acme", tenants)
    assert allowed["group"] == "other-series" and allowed["ready"] == [{"id": "T-1"}]


# ---------------- API ----------------
def test_api_business_tenant_lists_only_tenant_groups(env):
    srv, thread = _serve(_cards(), env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business?tenant=acme")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert sorted(g["name"] for g in data["groups"]) == ["acme-extra", "other-series"]
        assert data["tenant"]["id"] == "acme"
        assert data["tenant"]["name"] == "ACME 客户"

        status, body = _request(srv, "GET", "/api/business?tenant=default")
        assert status == 200
        data = json.loads(body)
        assert [g["name"] for g in data["groups"]] == ["internal-light"]

        status, body = _request(srv, "GET", "/api/business?overview=1&tenant=acme")
        assert status == 200
        data = json.loads(body)
        assert sorted(r["name"] for r in data["overview"]) == ["acme-extra", "other-series"]
    finally:
        _stop(srv, thread)


def test_api_business_tenant_series_and_denials(env):
    srv, thread = _serve(_cards(), env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business?series=other-series&tenant=acme")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["group"] == "other-series"
        assert data["tenant"]["id"] == "acme"
        assert [r["id"] for r in data["ready"]] == ["T-1410"]

        status, body = _request(srv, "GET", "/api/business?tenant=ghost")
        assert status == 404
        assert json.loads(body)["error"] == "tenant_not_found"

        status, body = _request(srv, "GET", "/api/business?series=other-series&tenant=default")
        assert status == 403
        assert json.loads(body)["error"] == "tenant_scope_denied"

        status, body = _request(srv, "GET", "/api/business?tenant=ghost&series=other-series")
        assert status == 404
        assert json.loads(body)["error"] == "tenant_not_found"
    finally:
        _stop(srv, thread)


def test_api_business_without_tenant_regression(env):
    srv, thread = _serve(_cards(), env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business?series=internal-light")
        assert status == 200
        data = json.loads(body)
        assert "tenant" not in data
        assert data["group"] == "internal-light"
        assert [r["id"] for r in data["ready"]] == ["T-1401"]
        assert all("tenant" not in k for k in data)

        status, body = _request(srv, "GET", "/api/business")
        assert status == 200
        data = json.loads(body)
        assert data["group"] is None
        assert "tenant" not in data
        assert {"internal-light", "other-series", "third-series"} <= {g["name"] for g in data["groups"]}
    finally:
        _stop(srv, thread)


def test_share_plus_tenant(env):
    token_other = bs.mint("other-series", minutes=30)["token"]
    token_light = bs.mint("internal-light", minutes=30)["token"]
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # token 所属 series 在租户内 → 200 外部投影
        status, body = _request(srv, "GET", f"/api/business?share={token_other}&tenant=acme")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["share"]["mode"] == "external"
        assert data["series"] == "other-series"
        assert data["tenant"] == {"id": "acme", "name": "ACME 客户"}
        assert "card_title" not in json.dumps(data, ensure_ascii=False)

        # token.series 不在该租户内 → 403 share_scope_denied
        status, body = _request(srv, "GET", f"/api/business?share={token_light}&tenant=acme")
        assert status == 403
        assert json.loads(body)["error"] == "share_scope_denied"

        # 合法组合：default 租户覆盖 internal-light
        status, body = _request(srv, "GET", f"/api/business?share={token_light}&tenant=default")
        assert status == 200
        assert json.loads(body)["tenant"]["id"] == "default"

        # tenant 不能放大 share 权限：token 指向 internal-light，却要求 series=other-series
        status, body = _request(srv, "GET", f"/api/business?share={token_light}&tenant=acme")
        assert status == 403

        # 未知租户
        status, body = _request(srv, "GET", f"/api/business?share={token_light}&tenant=ghost")
        assert status == 404
        assert json.loads(body)["error"] == "tenant_not_found"

        # 无 tenant 的 share 行为与 v0.2 一致
        status, body = _request(srv, "GET", f"/api/business?share={token_light}")
        assert status == 200
        data = json.loads(body)
        assert "tenant" not in data
        assert data["share"]["mode"] == "external"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_handles_tenant_param():
    assert "bizTenantFromUrl" in HTML
    assert "bizTenantHint" in HTML
    assert "bizWithTenant" in HTML
    assert 'id="bizTenantHint"' in HTML
    assert "tenant=" in HTML
    assert "tenant_not_found" in HTML
    assert "租户不存在" in HTML
    assert "renderBizTenant" in HTML
    # 请求路径带上 tenant
    assert "bizWithTenant(bizPath)" in HTML
    assert 'bizWithTenant(base + "?overview=1")' in HTML
    assert "bizWithTenant(sharedPath)" in HTML
