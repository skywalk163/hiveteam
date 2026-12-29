# -*- coding: utf-8 -*-
"""T-1425 验收：业务审计查询 GET /api/business/audit（过滤/分页，share 调用 403）+ 看板审计区块。"""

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
NOW = "2026-12-28T12:00:00+08:00"


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "internal-light",
        "updated_at": NOW, "finished_at": "", "paths": ["scripts"],
        "needs": ["code"], "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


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


def _write_audit(path: Path):
    rows = [
        {"at": "2026-12-28T10:00:00+08:00", "jti": "bs_a1", "series": "internal-light", "ok": True, "reason": "ok"},
        {"at": "2026-12-28T10:01:00+08:00", "jti": "bs_a2", "series": "internal-light", "ok": False, "reason": "expired"},
        {"at": "2026-12-28T10:02:00+08:00", "jti": "bs_b1", "series": "other-series", "ok": True, "reason": "ok"},
        {"at": "2026-12-28T10:03:00+08:00", "jti": "bs_b2", "series": "other-series", "ok": False, "reason": "revoked"},
        {"at": "2026-12-28T10:04:00+08:00", "jti": "bs_a1", "series": "internal-light", "ok": True, "reason": "ok", "token": "should-never-leak"},
    ]
    lines = [json.dumps(r, ensure_ascii=False) for r in rows]
    lines.insert(2, "{bad json line")
    lines.insert(0, "")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    _write_audit(audit)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "audit": audit, "coord": coord}


# ---------------- read_audit / query_audit 纯函数 ----------------
def test_read_audit_missing_and_bad_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "nope.jsonl"))
    assert bv.read_audit() == []
    p = tmp_path / "a.jsonl"
    p.write_text('{"at":"t","ok":true}\nnot-json\n\n{"series":"s"}\n', encoding="utf-8")
    rows = bv.read_audit(str(p))
    assert len(rows) == 2
    assert rows[0]["ok"] is True


def test_query_audit_filters_and_pagination(env):
    out = bv.query_audit(audit_path=str(env["audit"]))
    assert out["schema"] == "hiveteam.business-audit-view/v1"
    assert out["total"] == 5
    assert out["limit"] == 50 and out["offset"] == 0
    assert len(out["items"]) == 5
    # 白名单：不暴露 token 等额外字段
    assert all("token" not in it for it in out["items"])
    assert set(out["items"][0]) == {"at", "jti", "series", "ok", "reason"}

    by_series = bv.query_audit(series="internal-light", audit_path=str(env["audit"]))
    assert by_series["total"] == 3
    assert all(it["series"] == "internal-light" for it in by_series["items"])

    by_jti = bv.query_audit(jti="bs_a1", audit_path=str(env["audit"]))
    assert by_jti["total"] == 2

    ok_true = bv.query_audit(ok="true", audit_path=str(env["audit"]))
    assert ok_true["total"] == 3 and all(it["ok"] is True for it in ok_true["items"])
    ok_false = bv.query_audit(ok=False, audit_path=str(env["audit"]))
    assert ok_false["total"] == 2 and all(it["ok"] is False for it in ok_false["items"])

    page1 = bv.query_audit(limit=2, offset=0, audit_path=str(env["audit"]))
    page2 = bv.query_audit(limit=2, offset=2, audit_path=str(env["audit"]))
    assert page1["limit"] == 2 and page1["offset"] == 0
    assert len(page1["items"]) == 2 and len(page2["items"]) == 2
    assert page1["items"][0]["jti"] != page2["items"][0]["jti"] or page1["items"][0]["at"] != page2["items"][0]["at"]
    assert page1["total"] == page2["total"] == 5

    clamped = bv.query_audit(limit=999, audit_path=str(env["audit"]))
    assert clamped["limit"] == 200

    with pytest.raises(ValueError):
        bv.query_audit(ok="maybe", audit_path=str(env["audit"]))


def test_query_audit_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "none.jsonl"))
    out = bv.query_audit()
    assert out == {"schema": "hiveteam.business-audit-view/v1", "items": [], "total": 0,
                   "limit": 50, "offset": 0}


# ---------------- API ----------------
def test_audit_api_ok_filters_and_paging(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business/audit")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-audit-view/v1"
        assert data["total"] == 5 and len(data["items"]) == 5

        status, body = _request(srv, "GET", "/api/business/audit?series=internal-light&ok=true")
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 2
        assert all(i["series"] == "internal-light" and i["ok"] is True for i in data["items"])

        status, body = _request(srv, "GET", "/api/business/audit?ok=false&jti=bs_a2")
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 1
        assert data["items"][0]["reason"] == "expired"

        status, body = _request(srv, "GET", "/api/business/audit?limit=2&offset=1")
        assert status == 200
        data = json.loads(body)
        assert data["limit"] == 2 and data["offset"] == 1
        assert len(data["items"]) == 2 and data["total"] == 5

        status, body = _request(srv, "GET", "/api/business/audit?limit=500")
        assert status == 200
        assert json.loads(body)["limit"] == 200

        status, body = _request(srv, "GET", "/api/business/audit?ok=maybe")
        assert status == 400
        assert json.loads(body)["error"] == "bad_ok"

        status, body = _request(srv, "GET", "/api/business/audit?limit=abc")
        assert status == 400
        assert json.loads(body)["error"] == "bad_pagination"

        status, body = _request(srv, "GET", "/api/business/audit?offset=-1")
        assert status == 400
        assert json.loads(body)["error"] == "bad_pagination"
    finally:
        _stop(srv, thread)


def test_audit_api_share_forbidden_never_leaks(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        for path in ("/api/business/audit?share=anything",
                     "/api/business/audit?share=",
                     "/api/business/audit?series=internal-light&share=bs_fake"):
            status, body = _request(srv, "GET", path)
            assert status == 403, body[:200]
            data = json.loads(body)
            assert data == {"error": "audit_forbidden"}
            raw = body.decode("utf-8")
            assert "items" not in raw and "bs_a1" not in raw and "expired" not in raw
    finally:
        _stop(srv, thread)


def test_audit_api_missing_file_empty_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "missing.jsonl"))
    coord = tmp_path / "coord"
    coord.mkdir()
    srv, thread = _serve([_card()], coord)
    try:
        status, body = _request(srv, "GET", "/api/business/audit")
        assert status == 200
        data = json.loads(body)
        assert data["items"] == [] and data["total"] == 0
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_has_audit_block_and_hides_for_share():
    assert 'id="bizAuditWrap"' in HTML
    assert "访问审计" in HTML
    assert "/api/business/audit" in HTML
    assert "暂无访问记录" in HTML
    assert "renderBusinessAudit" in HTML
    assert "loadBusinessAudit" in HTML
    # share 模式下隐藏审计区块，且不调用审计接口
    fn = HTML[HTML.index("function loadBusinessAudit"):]
    fn = fn[:fn.index("function renderBusiness(")]
    assert "bizShareValue" in fn
    assert "hidden = true" in fn
    render_fn = HTML[HTML.index("function renderBusinessAudit"):]
    render_fn = render_fn[:render_fn.index("function loadBusinessAudit")]
    assert "bizShareValue" in render_fn
    assert "hidden = true" in render_fn
    assert "bizAuditWrap" in HTML[HTML.index("function enterBusinessShareMode"):][:600]
