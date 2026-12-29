# -*- coding: utf-8 -*-
"""T-1462 验收：GET /api/tenants + 业务视图租户切换下拉 UI。"""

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

HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")


def _card(tid="T-1401", series="alpha"):
    return {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": series,
        "updated_at": "2026-12-28T12:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }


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
    tenants = tmp_path / "tenants.json"
    tenants.write_text(json.dumps({
        "schema": "hiveteam.tenants/v1",
        "tenants": [
            {"tenant": "t2", "name": "租户二", "series": ["beta"]},
            {"tenant": "t1", "name": "租户一", "series": ["alpha", "alpha2", "alpha"]},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tenants))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "tenants": tenants, "coord": coord}


def test_tenants_endpoint_normal_and_sort(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/tenants")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data == {
            "schema": "hiveteam.tenants-view/v1",
            "tenants": [
                {"tenant": "t1", "name": "租户一", "series_count": 2},
                {"tenant": "t2", "name": "租户二", "series_count": 1},
            ],
        }
        # 不暴露 series 明细
        assert "alpha" not in body.decode("utf-8")
        assert "beta" not in body.decode("utf-8")
        assert '\\"series\\"' not in body.decode("utf-8")
    finally:
        _stop(srv, thread)


def test_tenants_endpoint_missing_empty_and_bad(env, tmp_path, monkeypatch):
    srv, thread = _serve([_card()], env["coord"])
    try:
        # 缺文件 → tenants: [] 200
        monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "missing.json"))
        status, body = _get(srv, "/api/tenants")
        assert status == 200
        data = json.loads(body)
        assert data == {"schema": "hiveteam.tenants-view/v1", "tenants": []}
        assert "warning" not in data

        # 空 tenants → [] 200 无 warning
        empty = tmp_path / "empty.json"
        empty.write_text(json.dumps({"schema": "hiveteam.tenants/v1", "tenants": []}),
                         encoding="utf-8")
        monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(empty))
        status, body = _get(srv, "/api/tenants")
        assert status == 200
        data = json.loads(body)
        assert data["tenants"] == [] and "warning" not in data

        # 坏 JSON → 200 空 + warning
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(bad))
        status, body = _get(srv, "/api/tenants")
        assert status == 200
        data = json.loads(body)
        assert data["tenants"] == [] and data["warning"] == "tenant_config_invalid"

        # schema 不符 → 200 空 + warning
        wrong = tmp_path / "wrong.json"
        wrong.write_text(json.dumps({"schema": "other/v1", "tenants": []}), encoding="utf-8")
        monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(wrong))
        status, body = _get(srv, "/api/tenants")
        assert status == 200
        data = json.loads(body)
        assert data["tenants"] == [] and data["warning"] == "tenant_config_invalid"
    finally:
        _stop(srv, thread)


def test_tenants_endpoint_share_forbidden(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        for q in ("share=anything", "share=", "share=token&x=1"):
            status, body = _get(srv, f"/api/tenants?{q}")
            assert status == 403, (q, body)
            assert json.loads(body)["error"] == "share_scope_denied"
            assert b"t1" not in body
    finally:
        _stop(srv, thread)


def test_tenants_view_pure_function(tmp_path):
    out = bv.tenants_view(str(tmp_path / "nope.json"))
    assert out == {"schema": "hiveteam.tenants-view/v1", "tenants": []}
    p = tmp_path / "t.json"
    p.write_text(json.dumps({"schema": "hiveteam.tenants/v1", "tenants": [
        {"tenant": "b", "name": "", "series": ["x", "x"]},
        {"tenant": "a", "name": "甲", "series": []},
    ]}, ensure_ascii=False), encoding="utf-8")
    out2 = bv.tenants_view(str(p))
    assert out2["tenants"] == [
        {"tenant": "a", "name": "甲", "series_count": 0},
        {"tenant": "b", "name": "b", "series_count": 1},
    ]


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_tenant_switch_dropdown():
    assert 'id="bizTenantSelect"' in HTML
    assert 'aria-label="切换租户"' in HTML
    assert '<option value="">全部租户</option>' in HTML
    assert "function renderBizTenantSelect" in HTML
    assert "function loadBizTenants" in HTML
    assert 'bizFetch("/api/tenants")' in HTML
    # 选择后跳转到 tenant 参数 URL 或全部租户 URL
    assert '"/dashboard?view=business&tenant="' in HTML
    assert '"/dashboard?view=business"' in HTML

    # share 模式隐藏且不请求 /api/tenants
    load_fn = HTML[HTML.index("function loadBizTenants"):]
    load_fn = load_fn[:load_fn.index("function renderBizTenant(d)")]
    assert "if (bizShareValue)" in load_fn
    idx_guard = load_fn.index("if (bizShareValue)")
    idx_fetch = load_fn.index('bizFetch("/api/tenants")')
    assert idx_guard < idx_fetch
    render_fn = HTML[HTML.index("function renderBizTenantSelect"):]
    render_fn = render_fn[:render_fn.index("function loadBizTenants")]
    assert "if (bizShareValue)" in render_fn
    assert "if (!rows.length)" in render_fn and "sel.hidden = true" in render_fn

    init_fn = HTML[HTML.index("function initBusinessView"):]
    init_fn = init_fn[:init_fn.index("function boot()")]
    # share 分支在 loadBizTenants 前 return
    share_idx = init_fn.index("if (bizShareValue)")
    share_ret = init_fn.index("return;", share_idx)
    load_idx = init_fn.index("loadBizTenants();")
    assert share_ret < load_idx
    assert 'enterBusinessShareMode' in init_fn
    enter_fn = HTML[HTML.index("function enterBusinessShareMode"):]
    enter_fn = enter_fn[:enter_fn.index("function initBusinessView")]
    assert 'bizTenantSelect' in enter_fn and "hidden = true" in enter_fn