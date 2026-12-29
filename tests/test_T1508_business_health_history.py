# -*- coding: utf-8 -*-
"""T-1508 验收：健康检查历史趋势（HIVE_BUSINESS_HEALTH_LEDGER + /api/business/health/history + run 自动落台账）。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_notify as bn  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

HTML = ROOT / "web" / "dashboard.html"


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


def _request(srv, method, path, body=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path, body=body)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    ledger = tmp_path / "health.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_HEALTH_LEDGER", str(ledger))
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(tmp_path / "snaps.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord, "ledger": ledger}


def _write_ledger(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def test_record_and_history_via_api(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        # 显式记三条（时间不同）
        for i in range(3):
            status, body = _request(srv, "POST", "/api/business/health/record?series=alpha")
            assert status == 200, body[:200]
            data = json.loads(body)
            assert data["ok"] is True
            rec = data["record"]
            assert set(rec.keys()) == {"at", "series", "status", "checks"}
            assert rec["series"] == "alpha"
            assert [c["name"] for c in rec["checks"]] == [
                "snapshot_recent", "signed_not_stale", "tenant_assigned"]
            assert all(set(c.keys()) == {"name", "ok"} for c in rec["checks"])

        lines = [json.loads(x) for x in env["ledger"].read_text(encoding="utf-8").splitlines()
                 if x.strip()]
        assert len(lines) == 3 and all(ln["series"] == "alpha" for ln in lines)

        # 手工写入不同 series 与更早时间，检查过滤/倒序/failed
        _write_ledger(env["ledger"], lines + [
            {"at": "2026-12-20T01:00:00+08:00", "series": "beta",
             "status": "warn", "checks": [{"name": "snapshot_recent", "ok": False}]},
            {"at": "2026-12-19T01:00:00+08:00", "series": "alpha",
             "status": "warn", "checks": [{"name": "snapshot_recent", "ok": False},
                                          {"name": "signed_not_stale", "ok": True},
                                          {"name": "tenant_assigned", "ok": False}]},
        ])
        status, body = _request(srv, "GET", "/api/business/health/history?series=alpha")
        assert status == 200, body[:200]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-health-history/v1"
        assert data["series"] == "alpha"
        pts = data["points"]
        assert len(pts) == 4
        assert all(set(p.keys()) == {"at", "status", "failed"} for p in pts)
        # 倒序：最早的手工行在最后，且 failed 列出未通过检查名
        assert pts[-1]["at"] == "2026-12-19T01:00:00+08:00"
        assert pts[-1]["status"] == "warn"
        assert pts[-1]["failed"] == ["snapshot_recent", "tenant_assigned"]
        ats = [p["at"] for p in pts]
        assert ats == sorted(ats, reverse=True)

        # limit 截断
        status, body = _request(srv, "GET", "/api/business/health/history?series=alpha&limit=2")
        data = json.loads(body)
        assert status == 200 and len(data["points"]) == 2
        assert data["points"][0]["at"] == ats[0]

        # 缺文件空列表
        status, body = _request(srv, "GET", "/api/business/health/history?series=gamma")
        assert status == 200 and json.loads(body)["points"] == []
    finally:
        _stop(srv, thread)


def test_history_errors_and_share_forbidden(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business/health/history")
        assert status == 400 and json.loads(body)["error"] == "series_required"

        status, body = _request(srv, "GET", "/api/business/health/history?series=Bad%20Series")
        assert status == 400 and json.loads(body)["error"] == "bad_series"

        for bad_limit in ("abc", "0", "-1", "101"):
            status, body = _request(
                srv, "GET", f"/api/business/health/history?series=alpha&limit={bad_limit}")
            assert status == 400 and json.loads(body)["error"] == "bad_limit"

        for q in ("series=alpha&share=x", "share=x", "share="):
            status, body = _request(srv, "GET", f"/api/business/health/history?{q}")
            assert status == 403 and json.loads(body)["error"] == "audit_forbidden"

        # POST record share 403
        status, body = _request(srv, "POST", "/api/business/health/record?series=alpha&share=x")
        assert status == 403 and json.loads(body)["error"] == "audit_forbidden"
        # POST record 缺 series
        status, body = _request(srv, "POST", "/api/business/health/record")
        assert status == 400 and json.loads(body)["error"] == "series_required"
    finally:
        _stop(srv, thread)


def test_notify_run_auto_records_health_ledger(env):
    subs = env["tmp"] / "subs.json"
    subs.write_text(json.dumps({
        "schema": "hiveteam.business-subscriptions/v1",
        "subscriptions": [
            {"id": "sub_a", "series": "alpha", "channel": "dry-run", "target": "",
             "label": "", "active": True, "created_at": "2026-12-28T09:00:00+08:00"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    outbox = env["tmp"] / "outbox.jsonl"
    reports = env["tmp"] / "reports"
    out = bn.run_week("2026-W52", series="alpha", hive_dir=str(env["coord"]),
                      subs_path=str(subs), outbox_path=str(outbox),
                      reports_dir=str(reports))
    assert out["health_recorded"] == ["alpha"]
    lines = [json.loads(x) for x in env["ledger"].read_text(encoding="utf-8").splitlines()
             if x.strip()]
    assert len(lines) == 1
    row = lines[0]
    assert row["series"] == "alpha"
    assert set(row.keys()) == {"at", "series", "status", "checks"}
    assert [c["name"] for c in row["checks"]] == [
        "snapshot_recent", "signed_not_stale", "tenant_assigned"]


def test_page_health_trend_static():
    html = HTML.read_text(encoding="utf-8")
    assert 'id="bizHealthTrend"' in html
    assert "function loadBusinessHealthHistory" in html
    assert "function renderBusinessHealthTrend" in html
    assert "暂无历史" in html
    assert "/api/business/health/history?series=" in html
    idx = html.index("function renderBusinessHealthTrend")
    snippet = html[idx:idx + 800]
    assert "bizShareValue" in snippet and "hidden = true" in snippet