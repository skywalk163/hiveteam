# -*- coding: utf-8 -*-
"""T-1568 验收：审计访问统计 GET /api/business/audit/stats?series=&days=7。

覆盖：total/ok/failed 与按 reason 分组 TopN、窗口过滤（days=7）、
schema hiveteam.business-audit-stats/v1、share 403 audit_forbidden、
days 非法 400 bad_days、无审计文件空态。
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

NOW = 1_800_000_000  # 2027-01-15 UTC


def _card():
    return {
        "id": "T-1401", "title": "任务 T-1401", "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "fde-v06",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }


@pytest.fixture()
def env(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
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
        yield srv, audit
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


def test_audit_stats_window_and_top_reasons(env, monkeypatch):
    srv, audit = env
    monkeypatch.setenv("HIVE_BUSINESS_NOW", str(NOW))
    # 近 7 天内 3 失败 2 成功；窗口外 1 失败；跨组 1 失败
    rows = [
        {"series": "fde-v06", "ok": False, "reason": "expired", "at": "2027-01-14T00:00:00Z"},
        {"series": "fde-v06", "ok": False, "reason": "expired", "at": "2027-01-13T00:00:00Z"},
        {"series": "fde-v06", "ok": False, "reason": "revoked", "at": "2027-01-12T00:00:00Z"},
        {"series": "fde-v06", "ok": True, "reason": "ok", "at": "2027-01-14T00:00:00Z"},
        {"series": "fde-v06", "ok": True, "reason": "ok", "at": "2027-01-11T00:00:00Z"},
        {"series": "fde-v06", "ok": False, "reason": "old_fail", "at": "2026-12-01T00:00:00Z"},
        {"series": "other", "ok": False, "reason": "cross", "at": "2027-01-14T00:00:00Z"},
    ]
    audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    code, raw = _get(srv, "/api/business/audit/stats?series=fde-v06")
    assert code == 200
    data = json.loads(raw.decode("utf-8"))
    assert data["schema"] == "hiveteam.business-audit-stats/v1"
    assert data["days"] == 7 and data["total"] == 5
    assert data["ok"] == 2 and data["failed"] == 3
    assert data["by_reason"] == {"expired": 2, "revoked": 1}
    assert data["top_reasons"][0] == {"reason": "expired", "count": 2}

    code, raw = _get(srv, "/api/business/audit/stats?series=fde-v06&days=60")
    assert code == 200 and json.loads(raw)["total"] == 6


def test_audit_stats_guards_and_empty(env):
    srv, audit = env
    code, raw = _get(srv, "/api/business/audit/stats?series=fde-v06&share=tok")
    assert code == 403 and json.loads(raw)["error"] == "audit_forbidden"
    code, raw = _get(srv, "/api/business/audit/stats?series=fde-v06&days=0")
    assert code == 400 and json.loads(raw)["error"] == "bad_days"
    code, raw = _get(srv, "/api/business/audit/stats?series=fde-v06&days=abc")
    assert code == 400 and json.loads(raw)["error"] == "bad_days"
    code, raw = _get(srv, "/api/business/audit/stats")
    assert code == 400 and json.loads(raw)["error"] == "series_required"
    audit.write_text("", encoding="utf-8")
    code, raw = _get(srv, "/api/business/audit/stats?series=fde-v06")
    data = json.loads(raw)
    assert code == 200 and data["total"] == 0 and data["by_reason"] == {}
