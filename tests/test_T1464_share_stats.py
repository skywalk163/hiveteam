# -*- coding: utf-8 -*-
"""T-1464 验收：GET /api/business/share/stats + 审计区统计摘要条。"""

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


def _card(tid="T-1401", series="alpha"):
    return {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": series,
        "updated_at": NOW, "finished_at": "", "paths": ["scripts"],
        "needs": ["code"], "verify": ["pytest -q"],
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


AUDIT_ROWS = [
    {"at": "2026-12-28T10:00:00+08:00", "jti": "j1", "series": "alpha", "ok": True, "reason": "ok"},
    {"at": "2026-12-28T10:05:00+08:00", "jti": "j1", "series": "alpha", "ok": False, "reason": "revoked"},
    {"at": "2026-12-28T10:10:00+08:00", "jti": "j2", "series": "alpha", "ok": True, "reason": "ok"},
    {"at": "2026-12-28T10:20:00+08:00", "jti": "j2", "series": "alpha", "ok": True, "reason": "ok"},
    {"at": "2026-12-28T10:25:00+08:00", "jti": "j3", "series": "alpha", "ok": False, "reason": "expired"},
    {"at": "2026-12-28T10:30:00+08:00", "jti": "j1", "series": "alpha", "ok": False, "reason": "revoked"},
    {"at": "2026-12-28T10:35:00+08:00", "jti": "j4", "series": "alpha", "ok": False},
    {"at": "2026-12-28T10:40:00+08:00", "jti": "", "series": "alpha", "ok": True, "reason": "ok"},
    {"at": "2026-12-28T11:00:00+08:00", "jti": "jb", "series": "beta", "ok": True, "reason": "ok"},
]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    lines = [json.dumps(r, ensure_ascii=False) for r in AUDIT_ROWS]
    lines.insert(3, "{bad json line")
    lines.append("")
    audit.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "audit": audit, "coord": coord}


# ---------------- 纯函数聚合 ----------------
def test_share_stats_aggregation(env):
    out = bv.share_stats_series("alpha", str(env["audit"]))
    assert out["schema"] == "hiveteam.business-share-stats/v1"
    assert out["series"] == "alpha"
    assert out["total"] == 8 and out["ok"] == 4 and out["failed"] == 4
    # by_reason 仅失败原因（缺失 reason → unknown）
    assert out["by_reason"] == {"expired": 1, "revoked": 2, "unknown": 1}
    assert out["last_at"] == "2026-12-28T10:40:00+08:00"
    by_jti = out["by_jti"]
    assert [x["jti"] for x in by_jti] == ["j1", "j2", "j3", "j4"]
    assert by_jti[0] == {"jti": "j1", "count": 3, "ok": 1, "failed": 2,
                         "last_at": "2026-12-28T10:30:00+08:00"}
    assert by_jti[1] == {"jti": "j2", "count": 2, "ok": 2, "failed": 0,
                         "last_at": "2026-12-28T10:20:00+08:00"}
    assert by_jti[2]["count"] == 1 and by_jti[2]["failed"] == 1
    assert by_jti[3]["jti"] == "j4" and by_jti[3]["failed"] == 1
    for item in by_jti:
        assert set(item) == {"jti", "count", "ok", "failed", "last_at"}

    # 无记录 series → 全 0/null/空
    empty = bv.share_stats_series("ghost", str(env["audit"]))
    assert empty == {"schema": "hiveteam.business-share-stats/v1", "series": "ghost",
                     "total": 0, "ok": 0, "failed": 0, "by_reason": {},
                     "by_jti": [], "last_at": None}
    # 缺文件
    missing = bv.share_stats_series("alpha", str(env["tmp"] / "nope.jsonl"))
    assert missing["total"] == 0 and missing["by_jti"] == [] and missing["last_at"] is None


def test_share_stats_by_jti_top20_limit(tmp_path):
    audit = tmp_path / "many.jsonl"
    rows = []
    for idx in range(25):
        # j00 出现最多（25 次），j24 最少（1 次）
        for _ in range(25 - idx):
            rows.append({"at": "2026-12-28T10:00:00+08:00", "jti": f"j{idx:02d}",
                         "series": "s", "ok": True, "reason": "ok"})
    audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    out = bv.share_stats_series("s", str(audit))
    assert len(out["by_jti"]) == 20
    counts = [x["count"] for x in out["by_jti"]]
    assert counts == sorted(counts, reverse=True)
    assert out["by_jti"][0]["jti"] == "j00" and out["by_jti"][0]["count"] == 25
    assert out["by_jti"][-1]["jti"] == "j19"


# ---------------- API ----------------
def test_api_share_stats(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/business/share/stats?series=alpha")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-share-stats/v1"
        assert data["series"] == "alpha" and data["total"] == 8
        assert data["ok"] == 4 and data["failed"] == 4
        assert data["by_reason"] == {"expired": 1, "revoked": 2, "unknown": 1}
        assert data["last_at"] == "2026-12-28T10:40:00+08:00"
        assert [x["jti"] for x in data["by_jti"]] == ["j1", "j2", "j3", "j4"]
        assert "token" not in body.decode("utf-8").lower()

        # 缺文件/无记录 → 全 0/null/空数组 200
        status, body = _get(srv, "/api/business/share/stats?series=ghost")
        assert status == 200
        data2 = json.loads(body)
        assert data2["total"] == 0 and data2["by_reason"] == {}
        assert data2["by_jti"] == [] and data2["last_at"] is None

        # 缺 series → 400
        status, body = _get(srv, "/api/business/share/stats")
        assert status == 400 and json.loads(body)["error"] == "series_required"
        # 非法 series → 400
        status, body = _get(srv, "/api/business/share/stats?series=Bad%20Name")
        assert status == 400 and json.loads(body)["error"] == "bad_series"

        # 任何带 share 参数 → 403 audit_forbidden
        for q in ("share=anything&series=alpha", "series=alpha&share=", "share=x"):
            status, body = _get(srv, f"/api/business/share/stats?{q}")
            assert status == 403, (q, body)
            assert json.loads(body)["error"] == "audit_forbidden"
            assert b"j1" not in body

        # 既有审计列表接口不受影响
        status, body = _get(srv, "/api/business/audit?series=alpha&limit=5")
        assert status == 200 and json.loads(body)["total"] == 8
    finally:
        _stop(srv, thread)


def test_api_share_stats_missing_audit_file(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "nope.jsonl"))
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/business/share/stats?series=alpha")
        assert status == 200
        assert json.loads(body) == {
            "schema": "hiveteam.business-share-stats/v1", "series": "alpha",
            "total": 0, "ok": 0, "failed": 0, "by_reason": {},
            "by_jti": [], "last_at": None,
        }
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_share_stats_bar():
    assert "/api/business/share/stats?series=" in HTML
    assert 'id="bizShareStats"' in HTML
    assert "总访问：" in HTML and "最近访问：" in HTML
    assert "function renderBusinessShareStats" in HTML
    assert "function loadBusinessShareStats" in HTML
    assert "loadBusinessAudit(groupName);" in HTML

    stats_fn = HTML[HTML.index("function loadBusinessShareStats"):]
    stats_fn = stats_fn[:stats_fn.index("function loadBusinessAudit")]
    assert "if (bizShareValue || !series)" in stats_fn
    assert "renderBusinessShareStats" in stats_fn

    audit_fn = HTML[HTML.index("function loadBusinessAudit"):]
    audit_fn = audit_fn[:audit_fn.index("function bizCopySummaryText")]
    assert "if (bizShareValue)" in audit_fn
    assert "loadBusinessShareStats(s)" in audit_fn

    combined_fn = HTML[HTML.index("function renderBusinessAuditCombined"):]
    combined_fn = combined_fn[:combined_fn.index("function renderBusinessAudit(data)")]
    assert "if (bizShareValue)" in combined_fn
    assert "bizShareStats" in combined_fn
    assert "bizAuditState" in combined_fn