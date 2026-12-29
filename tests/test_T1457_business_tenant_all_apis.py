# -*- coding: utf-8 -*-
"""T-1457 验收：业务视图全接口统一 tenant=（diff / metrics / audit / report / overview）。"""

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

TENANTS = {
    "schema": "hiveteam.tenants/v1",
    "tenants": [
        {"tenant": "t1", "name": "租户一", "series": ["alpha", "alpha2"]},
        {"tenant": "t2", "name": "租户二", "series": ["beta"]},
    ],
}


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "alpha",
        "updated_at": NOW, "finished_at": "", "paths": ["scripts"],
        "needs": ["code"], "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


def _cards():
    return [
        _card("A-1", state="done", series="alpha", demo_ref="https://example.com/demo/a1"),
        _card("A-2", state="running", series="alpha"),
        _card("A2-1", state="done", series="alpha2", demo_ref="docs/a2.md"),
        _card("B-1", state="blocked", series="beta", blocked_reason="等待确认"),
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
        headers = dict(resp.getheaders())
        return resp.status, body, headers
    finally:
        conn.close()


def _get(srv, path):
    status, body, _ = _request(srv, "GET", path)
    return status, body


def _append_snap(ledger: Path, series: str, at: str, cards: dict):
    rec = {"at": at, "series": series, "cards": cards}
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _write_audit(path: Path):
    rows = [
        {"at": "2026-12-28T10:00:00+08:00", "jti": "j-a1", "series": "alpha", "ok": True, "reason": "ok"},
        {"at": "2026-12-28T10:01:00+08:00", "jti": "j-a2", "series": "alpha", "ok": False, "reason": "expired"},
        {"at": "2026-12-28T10:02:00+08:00", "jti": "j-a2x", "series": "alpha2", "ok": True, "reason": "ok"},
        {"at": "2026-12-28T10:03:00+08:00", "jti": "j-b1", "series": "beta", "ok": True, "reason": "ok"},
        {"at": "2026-12-28T10:04:00+08:00", "jti": "j-b2", "series": "beta", "ok": False, "reason": "revoked"},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1457-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    ledger = tmp_path / "snaps.jsonl"
    _append_snap(ledger, "alpha", "2026-12-21T09:00:00+08:00",
                 {"A-1": {"state": "running", "demo_ok": False},
                  "A-2": {"state": "running", "demo_ok": False}})
    _append_snap(ledger, "alpha", "2026-12-28T09:00:00+08:00",
                 {"A-1": {"state": "done", "demo_ok": True},
                  "A-2": {"state": "running", "demo_ok": False}})
    _append_snap(ledger, "alpha2", "2026-12-21T09:00:00+08:00",
                 {"A2-1": {"state": "running", "demo_ok": False}})
    _append_snap(ledger, "alpha2", "2026-12-28T09:00:00+08:00",
                 {"A2-1": {"state": "done", "demo_ok": True}})
    _append_snap(ledger, "beta", "2026-12-21T09:00:00+08:00",
                 {"B-1": {"state": "running", "demo_ok": False}})
    _append_snap(ledger, "beta", "2026-12-28T09:00:00+08:00",
                 {"B-1": {"state": "blocked", "demo_ok": False}})
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(ledger))
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps(TENANTS, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tenants_path))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord, "ledger": ledger, "audit": audit}


# ---------------- 纯函数：共享租户解析/校验 ----------------
def test_tenant_helpers_pure():
    tenants = [
        {"tenant": "t1", "name": "租户一", "series": ["alpha", "alpha2"]},
        {"tenant": "t2", "name": "租户二", "series": ["beta"]},
        {"tenant": "empty", "name": "空租户", "series": []},
    ]
    assert bv.tenant_series("t1", tenants) == ["alpha", "alpha2"]
    assert bv.tenant_series("empty", tenants) == []
    assert bv.tenant_series("ghost", tenants) is None
    assert bv.tenant_series("", tenants) is None

    assert bv.resolve_tenant_scope("", None, tenants) == {
        "ok": True, "tenant": None, "allowed": None}
    ok = bv.resolve_tenant_scope("t1", "alpha", tenants)
    assert ok["ok"] is True
    assert ok["allowed"] == ["alpha", "alpha2"]
    assert ok["tenant"] == {"id": "t1", "name": "租户一", "series": ["alpha", "alpha2"]}
    missing = bv.resolve_tenant_scope("ghost", "alpha", tenants)
    assert missing["ok"] is False and missing["error"] == "tenant_not_found"
    denied = bv.resolve_tenant_scope("t1", "beta", tenants)
    assert denied["ok"] is False and denied["error"] == "tenant_scope_denied"
    assert denied["series"] == "beta"


# ---------------- /api/business + overview 回归 ----------------
def test_business_overview_tenant_regression_and_denials(env):
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # 无 tenant 回归
        status, body = _get(srv, "/api/business?overview=1")
        assert status == 200
        data = json.loads(body)
        assert {"alpha", "alpha2", "beta"} <= {r["name"] for r in data["overview"]}
        assert "tenant" not in data

        # 合法 tenant：只保留该租户 series
        status, body = _get(srv, "/api/business?overview=1&tenant=t1")
        assert status == 200
        data = json.loads(body)
        assert [r["name"] for r in data["overview"]] == ["alpha", "alpha2"]
        assert data["tenant"]["id"] == "t1"

        # 未知租户 404
        status, body = _get(srv, "/api/business?overview=1&tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"

        # share 跨租户 403
        token_beta = bs.mint("beta", minutes=30)["token"]
        status, body = _get(srv, f"/api/business?overview=1&share={token_beta}&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
    finally:
        _stop(srv, thread)


# ---------------- diff ----------------
def test_diff_tenant_all_cases(env):
    token_beta = bs.mint("beta", minutes=30)["token"]
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # 无 tenant 回归
        status, body = _get(srv, "/api/business/diff?series=alpha")
        assert status == 200
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-diff/v1"
        assert data["cards_done"] == ["A-1"]

        # 合法 tenant + 组内 series
        status, body = _get(srv, "/api/business/diff?series=alpha&tenant=t1")
        assert status == 200 and json.loads(body)["cards_done"] == ["A-1"]

        # 合法 tenant 不带 series：按租户 series 集合逐组返回
        status, body = _get(srv, "/api/business/diff?tenant=t1")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-diff-tenant/v1"
        assert data["tenant"] == {"id": "t1", "name": "租户一"}
        assert data["series"] == ["alpha", "alpha2"]
        assert [r["series"] for r in data["results"]] == ["alpha", "alpha2"]
        by_series = {r["series"]: r["diff"] for r in data["results"]}
        assert by_series["alpha"]["cards_done"] == ["A-1"]
        assert by_series["alpha2"]["cards_done"] == ["A2-1"]
        assert "beta" not in json.dumps(data) and "B-1" not in json.dumps(data)

        # 未知租户 404
        status, body = _get(srv, "/api/business/diff?series=alpha&tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"
        status, body = _get(srv, "/api/business/diff?tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"

        # series 不属租户 403
        status, body = _get(srv, "/api/business/diff?series=beta&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"

        # share 跨租户 403
        status, body = _get(srv, f"/api/business/diff?share={token_beta}&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        status, body = _get(srv, f"/api/business/diff?share={token_beta}&tenant=t1&series=alpha")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        # share 同租户：200 且不放大
        status, body = _get(srv, f"/api/business/diff?share={token_alpha}&tenant=t1")
        assert status == 200 and json.loads(body)["cards_done"] == ["A-1"]
        status, body = _get(srv, f"/api/business/diff?share={token_alpha}&tenant=t2")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
    finally:
        _stop(srv, thread)


# ---------------- metrics ----------------
def test_metrics_tenant_all_cases(env):
    token_beta = bs.mint("beta", minutes=30)["token"]
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # 无 tenant 回归（结构不变）
        status, body = _get(srv, "/api/business/metrics?series=alpha")
        assert status == 200
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-metrics/v1"
        assert data["series"] == "alpha" and data["done"] == 1 and data["cards_total"] == 2

        # 合法 tenant + series
        status, body = _get(srv, "/api/business/metrics?series=alpha&tenant=t1")
        assert status == 200 and json.loads(body)["series"] == "alpha"

        # 合法 tenant 不带 series：逐组 + totals
        status, body = _get(srv, "/api/business/metrics?tenant=t1")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-metrics-tenant/v1"
        assert data["tenant"]["id"] == "t1" and data["series"] == ["alpha", "alpha2"]
        assert [i["series"] for i in data["items"]] == ["alpha", "alpha2"]
        by_series = {i["series"]: i["metrics"] for i in data["items"]}
        assert by_series["alpha"]["done"] == 1
        assert by_series["alpha2"]["done"] == 1
        assert data["totals"]["cards_total"] == 3
        assert data["totals"]["done"] == 2
        assert data["totals"]["blocked"] == 0
        assert data["totals"]["demo_coverage"] == 1.0

        # 未知租户 404
        status, body = _get(srv, "/api/business/metrics?series=alpha&tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"
        status, body = _get(srv, "/api/business/metrics?tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"

        # series 不属租户 403
        status, body = _get(srv, "/api/business/metrics?series=beta&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"

        # share 跨租户 403；同租户 200
        status, body = _get(srv, f"/api/business/metrics?share={token_beta}&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        status, body = _get(srv, f"/api/business/metrics?share={token_alpha}&tenant=t1")
        assert status == 200 and json.loads(body)["series"] == "alpha"
        status, body = _get(srv, f"/api/business/metrics?share={token_alpha}&tenant=t2")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
    finally:
        _stop(srv, thread)


# ---------------- audit ----------------
def test_audit_tenant_all_cases(env):
    token_beta = bs.mint("beta", minutes=30)["token"]
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # 无 tenant 回归
        status, body = _get(srv, "/api/business/audit")
        assert status == 200 and json.loads(body)["total"] == 5

        # 合法 tenant 不带 series → 只含该租户 series（alpha/alpha2，不含 beta）
        status, body = _get(srv, "/api/business/audit?tenant=t1")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["total"] == 3
        assert {i["series"] for i in data["items"]} == {"alpha", "alpha2"}

        # 合法 tenant + 租户内 series
        status, body = _get(srv, "/api/business/audit?tenant=t1&series=alpha&ok=true")
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 1 and data["items"][0]["jti"] == "j-a1"

        # 未知租户 404
        status, body = _get(srv, "/api/business/audit?tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"

        # series 不属租户 403
        status, body = _get(srv, "/api/business/audit?tenant=t1&series=beta")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"

        # share 场景：无 tenant 仍 audit_forbidden；跨租户 token → share_scope_denied
        status, body = _get(srv, "/api/business/audit?share=anything")
        assert status == 403 and json.loads(body)["error"] == "audit_forbidden"
        status, body = _get(srv, f"/api/business/audit?share={token_beta}&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        status, body = _get(srv, f"/api/business/audit?share={token_alpha}&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "audit_forbidden"
        assert "j-a1" not in body.decode("utf-8")
    finally:
        _stop(srv, thread)


# ---------------- report ----------------
def test_report_tenant_all_cases(env):
    token_beta = bs.mint("beta", minutes=30)["token"]
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve(_cards(), env["coord"])
    try:
        # 无 tenant 回归
        status, body, headers = _request(srv, "GET", "/api/business/report?series=alpha&format=md")
        assert status == 200
        assert "text/markdown" in headers.get("Content-Type", "")
        assert "alpha" in body.decode("utf-8")
        status, body = _get(srv, "/api/business/report?series=alpha&format=json")
        assert status == 200 and json.loads(body)["group"] == "alpha"

        # 合法 tenant + series
        status, body = _get(srv, "/api/business/report?series=alpha&format=json&tenant=t1")
        assert status == 200 and json.loads(body)["group"] == "alpha"

        # 合法 tenant 不带 series：json 多组报告 / md 多组拼接
        status, body = _get(srv, "/api/business/report?format=json&tenant=t1")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-report-tenant/v1"
        assert data["tenant"]["id"] == "t1" and data["tenant"]["series"] == ["alpha", "alpha2"]
        assert [r["series"] for r in data["reports"]] == ["alpha", "alpha2"]
        assert "B-1" not in body.decode("utf-8")
        status, body, headers = _request(srv, "GET", "/api/business/report?format=md&tenant=t1")
        assert status == 200
        text = body.decode("utf-8")
        assert "alpha" in text and "alpha2" in text and "\n---\n" in text
        assert 'filename="business-report-t1-' in headers.get("Content-Disposition", "")

        # 未知租户 404
        status, body = _get(srv, "/api/business/report?series=alpha&tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"
        status, body = _get(srv, "/api/business/report?tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"

        # series 不属租户 403
        status, body = _get(srv, "/api/business/report?series=beta&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"

        # share 跨租户 403；同租户 200
        status, body = _get(srv, f"/api/business/report?share={token_beta}&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        status, body = _get(srv, f"/api/business/report?share={token_alpha}&tenant=t1")
        assert status == 200
        status, body = _get(srv, f"/api/business/report?share={token_alpha}&tenant=t2")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_passes_tenant_to_all_business_requests():
    assert 'bizFetch(bizWithTenant("/api/business/audit?limit=50"))' in HTML
    # diff / metrics / report / overview / business 均已透传 tenant
    assert "bizWithTenant(path)" in HTML
    assert 'bizWithTenant(base + "?overview=1")' in HTML
    assert "bizWithTenant(sharedPath)" in HTML
    assert "bizWithTenant(\"/api/business/report" in HTML or "bizWithTenant('/api/business/report" in HTML
    assert "bizWithTenant(" in HTML
    # 页面请求路径本身保留 tenant 参数拼接
    assert "tenant=" in HTML