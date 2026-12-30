# -*- coding: utf-8 -*-
"""T-1559 验收：运营总览 API GET /api/business/ops + scripts/business_ops.py。

覆盖：schema hiveteam.business-ops/v1、卡完成/阻塞/verify 完成数、demo 覆盖数、
健康状态、近 24h 审计失败数（窗口外不计）、活跃分享令牌数（过期/吊销/跨组不计）、
订阅数；share → 403 audit_forbidden；缺 series → 400 series_required；
非法 tenant 按既有口径 404/403；不改变只读守卫（POST /api/business/ops → 404）。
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

import business_ops as ops  # noqa: E402
import dashboard_api as api  # noqa: E402

NOW = "2026-12-30T10:00:00Z"
OLD = "2026-12-28T10:00:00Z"


def _card(tid, state="done", **extra):
    c = {"id": tid, "title": "任务 " + tid, "state": state, "series": "fde-v06",
         "priority": "P1", "repo": "hiveteam",
         "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": ""}
    c.update(extra)
    return c


def _serve(tmp_path, monkeypatch, cards):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_REVOKED", str(tmp_path / "revoked.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(tmp_path / "subs.json"))
    monkeypatch.setenv("HIVE_BUSINESS_HEALTH_LEDGER", str(tmp_path / "health.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(tmp_path / "snaps.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    coord = tmp_path / "coord"
    coord.mkdir()
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0,
                          hive_dir=str(coord), business_map="")
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, thread


def _request(srv, method, path, body=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path, body=body)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_build_business_ops_aggregates_all_metrics(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_REVOKED", str(tmp_path / "revoked.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(tmp_path / "subs.json"))

    # 近 24h 审计失败 1 条；窗口外失败 1 条；成功 1 条；跨组失败 1 条
    audit_rows = [
        {"series": "fde-v06", "ok": False, "at": "2026-12-29T20:00:00Z"},
        {"series": "fde-v06", "ok": False, "at": OLD},
        {"series": "fde-v06", "ok": True, "at": "2026-12-29T20:00:00Z"},
        {"series": "other", "ok": False, "at": "2026-12-29T20:00:00Z"},
    ]
    (tmp_path / "audit.jsonl").write_text(
        "\n".join(json.dumps(r) for r in audit_rows) + "\n", encoding="utf-8")

    # 活跃分享令牌 1 枚（另 1 枚已过期、1 枚已吊销、1 枚跨组）
    shares = {"schema": "hiveteam.business-shares/v1", "shares": [
        {"jti": "bs_active", "series": "fde-v06", "exp": 1900000000, "revoked_at": None},
        {"jti": "bs_expired", "series": "fde-v06", "exp": 1, "revoked_at": None},
        {"jti": "bs_revoked", "series": "fde-v06", "exp": 1900000000, "revoked_at": "2026-12-29"},
        {"jti": "bs_other", "series": "other", "exp": 1900000000, "revoked_at": None},
    ]}
    (tmp_path / "shares.json").write_text(json.dumps(shares), encoding="utf-8")
    (tmp_path / "revoked.json").write_text(json.dumps({"bs_revoked": {"reason": "manual"}}),
                                           encoding="utf-8")

    subs = {"subscriptions": [
        {"id": "sub-1", "series": "fde-v06", "channel": "webhook",
         "target": "https://example.com/hook", "week": "2026-W53", "created_at": "2026-12-29"},
        {"id": "sub-2", "series": "other", "channel": "webhook",
         "target": "https://example.com/x", "week": "2026-W53", "created_at": "2026-12-29"},
    ]}
    (tmp_path / "subs.json").write_text(json.dumps(subs), encoding="utf-8")

    cards = [
        _card("T-1558", "done", demo_ref="docs/FDE-v06落地验收.md#t-1558"),
        _card("T-1559", "running", demo_ref="docs/FDE-v06落地验收.md#t-1559"),
        _card("T-1560", "blocked", blocked_reason="needs_you", demo_ref=""),
        _card("T-1588", "done", series_role="verify", demo_ref="docs/FDE-v06落地验收.md#t-1588"),
        _card("T-1589", "ready", series_role="verify", demo_ref=""),
        _card("T-9999", "done", series="other", demo_ref="docs/other.md"),
    ]
    out = ops.build_business_ops(cards, "fde-v06", now=NOW)
    assert out["schema"] == "hiveteam.business-ops/v1"
    assert out["series"] == "fde-v06"
    assert out["cards"] == {"total": 5, "done": 2, "blocked": 1,
                            "verify_total": 2, "verify_done": 1}
    assert out["demo"]["covered"] == 3
    assert out["demo"]["total"] == 5
    assert out["audit"]["failed_24h"] == 1
    assert out["share"]["active_tokens"] == 1
    assert out["subscriptions"]["total"] == 1
    assert out["health"]["status"] in ("ok", "warn")
    assert isinstance(out["health"]["failed"], list)


def test_ops_endpoint_and_guards(tmp_path, monkeypatch):
    cards = [
        _card("T-1558", "done", demo_ref="docs/FDE-v06落地验收.md#t-1558"),
        _card("T-1559", "running", demo_ref=""),
    ]
    srv, thread = _serve(tmp_path, monkeypatch, cards)
    try:
        code, raw = _request(srv, "GET", "/api/business/ops?series=fde-v06")
        assert code == 200, raw[:300]
        data = json.loads(raw.decode("utf-8"))
        assert data["schema"] == "hiveteam.business-ops/v1"
        assert data["cards"]["total"] == 2 and data["cards"]["done"] == 1
        assert data["demo"]["covered"] == 1

        code, raw = _request(srv, "GET", "/api/business/ops")
        assert code == 400 and json.loads(raw)["error"] == "series_required"
        code, raw = _request(srv, "GET", "/api/business/ops?series=BAD_SERIES")
        assert code == 400 and json.loads(raw)["error"] == "bad_series"
        code, raw = _request(srv, "GET", "/api/business/ops?series=fde-v06&share=tok")
        assert code == 403 and json.loads(raw)["error"] == "audit_forbidden"
        code, raw = _request(srv, "GET", "/api/business/ops?series=fde-v06&tenant=unknown")
        assert code == 404 and json.loads(raw)["error"] == "tenant_not_found"
        # 只读守卫：不放行 POST
        code, raw = _request(srv, "POST", "/api/business/ops?series=fde-v06", body=b"{}")
        assert code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
