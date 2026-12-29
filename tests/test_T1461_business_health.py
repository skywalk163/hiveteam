# -*- coding: utf-8 -*-
"""T-1461 验收：GET /api/business/health + 页面顶栏告警条。"""

from __future__ import annotations

import datetime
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
NOW_DT = datetime.datetime(2026, 12, 29, 12, 0, 0, tzinfo=datetime.timezone.utc)
NOW = "2026-12-28T12:00:00+08:00"


def _card(tid="T-1401", series="alpha", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": series,
        "updated_at": NOW, "finished_at": "", "paths": ["scripts"],
        "needs": ["code"], "verify": ["pytest -q"],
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


def _iso(dt: datetime.datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _write_ledger(path: Path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def _write_sign(path: Path, at: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"events": [{"action": "sign", "at": at}]},
                               ensure_ascii=False), encoding="utf-8")


TENANTS = {
    "schema": "hiveteam.tenants/v1",
    "tenants": [{"tenant": "t1", "name": "租户一", "series": ["alpha"]}],
}


# ---------------- 纯函数 check_business_health ----------------
def test_health_all_ok(tmp_path):
    ledger = tmp_path / "snaps.jsonl"
    _write_ledger(ledger, [
        {"at": _iso(NOW_DT - datetime.timedelta(days=10)), "series": "alpha"},
        {"at": _iso(NOW_DT - datetime.timedelta(days=2)), "series": "alpha"},
        {"at": _iso(NOW_DT - datetime.timedelta(days=20)), "series": "beta"},
    ])
    coord = tmp_path / "coord"
    _write_sign(coord / "discovery" / "alpha.sign.json",
                _iso(NOW_DT - datetime.timedelta(days=5)))
    tenants = [{"tenant": "t1", "name": "租户一", "series": ["alpha"]}]
    out = bv.check_business_health("alpha", hive_dir=str(coord), now=NOW_DT,
                                   tenants=tenants, ledger_path=str(ledger))
    assert out["schema"] == "hiveteam.business-health/v1"
    assert out["series"] == "alpha" and out["status"] == "ok"
    assert [c["name"] for c in out["checks"]] == [
        "snapshot_recent", "signed_not_stale", "tenant_assigned"]
    assert all(c["ok"] is True for c in out["checks"])
    joined = json.dumps(out, ensure_ascii=False)
    assert str(tmp_path) not in joined
    assert "最近快照" in out["checks"][0]["detail"]
    assert "最近签字" in out["checks"][1]["detail"]
    assert "租户一" in out["checks"][2]["detail"]


def test_health_warn_cases(tmp_path):
    tenants = [{"tenant": "t1", "name": "租户一", "series": ["alpha"]}]
    # 无快照 + 无签字 + 无租户
    out = bv.check_business_health("ghost", hive_dir=str(tmp_path / "empty"),
                                   now=NOW_DT, tenants=tenants,
                                   ledger_path=str(tmp_path / "missing.jsonl"))
    assert out["status"] == "warn"
    assert [c["ok"] for c in out["checks"]] == [False, False, False]
    assert out["checks"][0]["detail"] == "无快照记录"
    assert out["checks"][1]["detail"] == "无签字记录"
    assert out["checks"][2]["detail"] == "尚未归属任何租户"

    # 快照超 7 天 + 签字超 30 天
    ledger = tmp_path / "snaps2.jsonl"
    _write_ledger(ledger, [
        {"at": _iso(NOW_DT - datetime.timedelta(days=8)), "series": "alpha"},
    ])
    coord = tmp_path / "coord2"
    _write_sign(coord / "discovery" / "alpha.sign.json",
                _iso(NOW_DT - datetime.timedelta(days=31)))
    out2 = bv.check_business_health("alpha", hive_dir=str(coord), now=NOW_DT,
                                    tenants=tenants, ledger_path=str(ledger))
    assert out2["status"] == "warn"
    assert [c["ok"] for c in out2["checks"]] == [False, False, True]
    assert "超过 7 天" in out2["checks"][0]["detail"]
    assert "超过 30 天" in out2["checks"][1]["detail"]

    # 边界：恰好 7 天 / 30 天 → ok
    ledger3 = tmp_path / "snaps3.jsonl"
    _write_ledger(ledger3, [
        {"at": _iso(NOW_DT - datetime.timedelta(days=7)), "series": "alpha"},
    ])
    out3 = bv.check_business_health("alpha", hive_dir=str(coord), now=NOW_DT,
                                    tenants=tenants, ledger_path=str(ledger3),
                                    signed_at=_iso(NOW_DT - datetime.timedelta(days=30)))
    assert out3["status"] == "ok"

    # 坏台账行忽略，不影响有 效行；坏 sign JSON → 无签字记录
    bad_ledger = tmp_path / "snaps4.jsonl"
    bad_ledger.write_text('not-json\n{"series":"alpha","at":"bad"}\n'
                          + json.dumps({"at": _iso(NOW_DT - datetime.timedelta(days=1)),
                                        "series": "alpha"}) + "\n", encoding="utf-8")
    bad_coord = tmp_path / "coord3"
    (bad_coord / "discovery").mkdir(parents=True)
    (bad_coord / "discovery" / "alpha.sign.json").write_text("{bad json", encoding="utf-8")
    out4 = bv.check_business_health("alpha", hive_dir=str(bad_coord), now=NOW_DT,
                                    tenants=tenants, ledger_path=str(bad_ledger))
    assert out4["checks"][0]["ok"] is True
    assert out4["checks"][1]["ok"] is False
    assert out4["checks"][1]["detail"] == "无签字记录"


# ---------------- API ----------------
@pytest.fixture()
def env(tmp_path, monkeypatch):
    now = datetime.datetime.now(datetime.timezone.utc)
    ledger = tmp_path / "snaps.jsonl"
    _write_ledger(ledger, [
        {"at": _iso(now - datetime.timedelta(days=2)), "series": "alpha"},
        {"at": _iso(now - datetime.timedelta(days=40)), "series": "beta"},
    ])
    coord = tmp_path / "coord"
    _write_sign(coord / "discovery" / "alpha.sign.json",
                _iso(now - datetime.timedelta(days=5)))
    tenants_path = tmp_path / "tenants.json"
    tenants_path.write_text(json.dumps(TENANTS, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(ledger))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tenants_path))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1461-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    return {"tmp": tmp_path, "ledger": ledger, "coord": coord, "now": now}


def test_api_health_ok_and_warn(env):
    srv, thread = _serve([_card(), _card("T-1402", series="beta")], env["coord"])
    try:
        status, body = _get(srv, "/api/business/health?series=alpha")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-health/v1"
        assert data["series"] == "alpha" and data["status"] == "ok"
        assert {c["name"]: c["ok"] for c in data["checks"]} == {
            "snapshot_recent": True, "signed_not_stale": True, "tenant_assigned": True}
        text = body.decode("utf-8")
        assert str(env["tmp"]) not in text and "snaps.jsonl" not in text

        # beta: 快照超 7 天、无签字、未归属租户 → warn，非 ok 项齐全
        status, body = _get(srv, "/api/business/health?series=beta")
        assert status == 200
        data = json.loads(body)
        assert data["status"] == "warn"
        bad = [c["name"] for c in data["checks"] if not c["ok"]]
        assert bad == ["snapshot_recent", "signed_not_stale", "tenant_assigned"]

        # 缺参 / 非法 series
        status, body = _get(srv, "/api/business/health")
        assert status == 400 and json.loads(body)["error"] == "series_required"
        status, body = _get(srv, "/api/business/health?series=Bad%20Name")
        assert status == 400 and json.loads(body)["error"] == "bad_series"

        # 可选 tenant 校验
        status, body = _get(srv, "/api/business/health?series=alpha&tenant=t1")
        assert status == 200 and json.loads(body)["status"] == "ok"
        status, body = _get(srv, "/api/business/health?series=beta&tenant=t1")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"
        status, body = _get(srv, "/api/business/health?series=alpha&tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"
    finally:
        _stop(srv, thread)


def test_api_health_share_scope(env):
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, f"/api/business/health?share={token_alpha}")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["series"] == "alpha" and data["status"] == "ok"
        assert str(env["tmp"]) not in body.decode("utf-8")

        # 跨组 → 403 share_scope_denied
        status, body = _get(srv, f"/api/business/health?series=beta&share={token_alpha}")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"

        # 无效 token → 401
        status, body = _get(srv, "/api/business/health?share=bad-token")
        assert status == 401 and json.loads(body)["error"] == "share_invalid"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_health_bar_internal_only():
    assert 'id="bizHealthBar"' in HTML
    assert "/api/business/health?series=" in HTML
    assert "function renderBusinessHealth" in HTML
    assert "function loadBusinessHealth" in HTML
    assert "loadBusinessHealth(groupName);" in HTML
    assert "业务健康检查正常" in HTML
    assert "健康检查提醒" in HTML
    load_fn = HTML[HTML.index("function loadBusinessHealth"):]
    load_fn = load_fn[:load_fn.index("function bizHistoryUrl")]
    assert "bizShareValue" in load_fn
    assert "bar.hidden = true" in load_fn
    render_fn = HTML[HTML.index("function renderBusinessHealth"):]
    render_fn = render_fn[:render_fn.index("function loadBusinessHealth")]
    assert "if (bizShareValue) { bar.hidden = true" in render_fn
    assert "c.ok !== true" in render_fn
    assert "biz-health-warn" in render_fn and "biz-health-ok" in render_fn
    # 载入与异常隐藏列表中包含健康告警条
    assert HTML.count('"bizHistoryWrap", "bizHealthBar", "bizMetricsBar"') >= 3