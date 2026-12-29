# -*- coding: utf-8 -*-
"""T-1429 验收：业务健康度指标 compute_metrics + GET /api/business/metrics + 页面指标条。"""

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

NOW = "2026-12-28T12:00:00+08:00"
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
METRIC_KEYS = {"schema", "series", "cards_total", "done", "blocked",
               "demo_covered_done", "demo_coverage", "avg_done_seconds",
               "stale_signed_days"}


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "alpha",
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


def _write_sign(coord: Path, series: str, at: str, action: str = "sign"):
    folder = coord / "discovery"
    folder.mkdir(parents=True, exist_ok=True)
    rec = {"schema": "fde.sign/v1", "series": series, "doc": f"discovery/{series}.md",
           "events": [{"seq": 1, "action": action, "signer": "skywalk", "role": "项目负责人",
                       "at": at, "hash": "h1"}]}
    (folder / f"{series}.sign.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")


# ---------------- compute_metrics 纯函数 ----------------
def test_compute_metrics_done_zero_gives_nulls():
    out = bv.compute_metrics({"series": "alpha", "task_count": 2,
                              "ready": [], "pending_demo": [], "blocked": []})
    assert set(out) == METRIC_KEYS
    assert out["schema"] == "hiveteam.business-metrics/v1"
    assert out["series"] == "alpha"
    assert out["cards_total"] == 2
    assert out["done"] == 0
    assert out["blocked"] == 0
    assert out["demo_covered_done"] == 0
    assert out["demo_coverage"] is None
    assert out["avg_done_seconds"] is None
    assert out["stale_signed_days"] is None


def test_compute_metrics_empty_data_no_crash():
    out = bv.compute_metrics({})
    assert set(out) == METRIC_KEYS
    assert out["series"] is None
    assert out["cards_total"] == 0 and out["done"] == 0 and out["blocked"] == 0
    assert out["demo_coverage"] is None
    assert out["avg_done_seconds"] is None
    assert out["stale_signed_days"] is None
    assert bv.compute_metrics(None)["demo_coverage"] is None


def test_compute_metrics_payload_shape_coverage_avg_age():
    data = {
        "series": "alpha",
        "task_count": 5,
        "ready": [
            {"id": "T-1", "duration_s": 100},
            {"id": "T-2", "lead_seconds": 50},
        ],
        "pending_demo": [{"id": "T-3", "duration_s": 25}],
        "blocked": [{"id": "T-4"}],
        "signed_at": "2026-12-20T00:00:00+08:00",
        "now": "2026-12-28T00:00:00+08:00",
    }
    out = bv.compute_metrics(data)
    assert out["cards_total"] == 5
    assert out["done"] == 3
    assert out["blocked"] == 1
    assert out["demo_covered_done"] == 2
    assert out["demo_coverage"] == round(2 / 3, 4) == 0.6667
    assert out["avg_done_seconds"] == round((100 + 50 + 25) / 3, 2) == 58.33
    assert out["stale_signed_days"] == 8
    # 不修改入参
    assert data["ready"] == [{"id": "T-1", "duration_s": 100}, {"id": "T-2", "lead_seconds": 50}]


def test_compute_metrics_cards_shape_and_discovery_signed_at():
    cards = [
        _card("T-1", state="done", demo_ref="https://example.com/demo/1", duration_s=120),
        _card("T-2", state="verified", demo_ref="docs/demo.md", lead_seconds=240),
        _card("T-3", state="done", demo_ref="", duration_s=60),
        _card("T-4", state="blocked", blocked_reason="等待确认"),
        _card("T-5", state="running"),
        _card("T-6", state="done", demo_ref="javascript:alert(1)"),  # 非法 demo 不算覆盖
        _card("T-9", state="done", series="beta", demo_ref="docs/b.md", duration_s=999),  # 他组不计
    ]
    data = {
        "series": "alpha",
        "cards": cards,
        "discovery": {"signed_at": "2026-12-25T00:00:00+08:00"},
        "now": "2026-12-29T00:00:00+08:00",
    }
    out = bv.compute_metrics(data)
    assert out["cards_total"] == 6
    assert out["done"] == 4
    assert out["blocked"] == 1
    assert out["demo_covered_done"] == 2
    assert out["demo_coverage"] == 0.5
    # 仅 done 卡有 duration 字段的 120/240/60 → 平均 140（T-6 无时长不计）
    assert out["avg_done_seconds"] == 140.0
    assert out["stale_signed_days"] == 4

    # cards 为 id→card 映射也支持
    out2 = bv.compute_metrics({"series": "alpha",
                               "cards": {c["id"]: c for c in cards}})
    assert out2["cards_total"] == 6 and out2["done"] == 4
    assert out2["avg_done_seconds"] == 140.0
    assert out2["demo_coverage"] == 0.5


def test_compute_metrics_timestamp_duration_fallback():
    cards = [
        _card("T-1", state="done", demo_ref="docs/demo.md",
              created="2026-12-28T10:00:00+08:00", finished_at="2026-12-28T10:01:40+08:00"),
        _card("T-2", state="done",
              created="2026-12-28T10:00:00+08:00", finished_at=""),
    ]
    out = bv.compute_metrics({"series": "alpha", "cards": cards})
    assert out["avg_done_seconds"] == 100.0
    assert out["demo_coverage"] == 0.5


def test_compute_metrics_missing_duration_and_bad_signed_at():
    out = bv.compute_metrics({
        "series": "alpha",
        "ready": [{"id": "T-1"}],
        "pending_demo": [],
        "blocked": [],
        "signed_at": "not-a-date",
    })
    assert out["done"] == 1
    assert out["demo_coverage"] == 1.0
    assert out["avg_done_seconds"] is None
    assert out["stale_signed_days"] is None


def test_load_signed_at(tmp_path):
    assert bv.load_signed_at(tmp_path, "alpha") is None
    _write_sign(tmp_path, "alpha", "2026-12-20T00:00:00+08:00")
    assert bv.load_signed_at(tmp_path, "alpha") == "2026-12-20T00:00:00+08:00"
    # 坏 JSON → None
    (tmp_path / "discovery" / "bad.sign.json").write_text("{oops", encoding="utf-8")
    assert bv.load_signed_at(tmp_path, "bad") is None
    # 有 sign + expire 时取最新 sign 事件的 at
    rec = {"schema": "fde.sign/v1", "series": "beta", "events": [
        {"seq": 1, "action": "sign", "at": "2026-12-01T00:00:00+08:00"},
        {"seq": 2, "action": "expire", "at": "2026-12-10T00:00:00+08:00"},
    ]}
    (tmp_path / "discovery" / "beta.sign.json").write_text(json.dumps(rec), encoding="utf-8")
    assert bv.load_signed_at(tmp_path, "beta") == "2026-12-01T00:00:00+08:00"


# ---------------- API ----------------
@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1429-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    tenants = tmp_path / "tenants.json"
    tenants.write_text(json.dumps({
        "schema": "hiveteam.tenants/v1",
        "tenants": [
            {"tenant": "t1", "name": "租户一", "series": ["alpha"]},
            {"tenant": "t2", "name": "租户二", "series": ["beta"]},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tenants))
    coord = tmp_path / "coord"
    coord.mkdir()
    signed_at = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(days=2, hours=1)).isoformat(timespec="seconds")
    _write_sign(coord, "alpha", signed_at)
    def _span(sec):
        end = datetime.datetime(2026, 12, 28, 12, 0, 0, tzinfo=datetime.timezone.utc)
        start = end - datetime.timedelta(seconds=sec)
        return {"created": start.isoformat(timespec="seconds"),
                "finished_at": end.isoformat(timespec="seconds")}
    cards = [
        _card("T-1", state="done", demo_ref="https://example.com/demo/1", **_span(100)),
        _card("T-2", state="done", demo_ref="", **_span(200)),
        _card("T-3", state="verified", demo_ref="docs/demo.md", **_span(300)),
        _card("T-4", state="running"),
        _card("T-5", state="blocked", blocked_reason="等待确认"),
        _card("B-1", state="done", series="beta", demo_ref="docs/b.md", **_span(999)),
    ]
    return {"coord": coord, "cards": cards, "signed_at": signed_at}


def test_api_metrics_normal(env):
    srv, thread = _serve(env["cards"], env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business/metrics?series=alpha")
        assert status == 200, body[:300]
        out = json.loads(body)
        assert set(out) == METRIC_KEYS
        assert out["schema"] == "hiveteam.business-metrics/v1"
        assert out["series"] == "alpha"
        assert out["cards_total"] == 5
        assert out["done"] == 3
        assert out["blocked"] == 1
        assert out["demo_covered_done"] == 2
        assert out["demo_coverage"] == 0.6667
        assert out["avg_done_seconds"] == 200.0
        assert out["stale_signed_days"] == 2
    finally:
        _stop(srv, thread)


def test_api_metrics_validation_and_empty_series(env):
    srv, thread = _serve(env["cards"], env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business/metrics")
        assert status == 400
        assert json.loads(body)["error"] == "series_required"

        status, body = _request(srv, "GET", "/api/business/metrics?series=Bad%20Series")
        assert status == 400
        assert json.loads(body)["error"] == "bad_series"

        # 格式合法但无数据：如实全零/null，不造数
        status, body = _request(srv, "GET", "/api/business/metrics?series=ghost")
        assert status == 200
        out = json.loads(body)
        assert out["series"] == "ghost"
        assert out["cards_total"] == 0 and out["done"] == 0 and out["blocked"] == 0
        assert out["demo_covered_done"] == 0
        assert out["demo_coverage"] is None
        assert out["avg_done_seconds"] is None
        assert out["stale_signed_days"] is None

        # tenant 透传：未知租户 404，越组 403，合法租户 200
        status, body = _request(srv, "GET", "/api/business/metrics?series=alpha&tenant=ghost")
        assert status == 404 and json.loads(body)["error"] == "tenant_not_found"
        status, body = _request(srv, "GET", "/api/business/metrics?series=alpha&tenant=t2")
        assert status == 403 and json.loads(body)["error"] == "tenant_scope_denied"
        status, body = _request(srv, "GET", "/api/business/metrics?series=alpha&tenant=t1")
        assert status == 200 and json.loads(body)["series"] == "alpha"
    finally:
        _stop(srv, thread)


def test_api_metrics_share_scope(env):
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve(env["cards"], env["coord"])
    try:
        status, body = _request(srv, "GET", f"/api/business/metrics?share={token_alpha}")
        assert status == 200, body[:300]
        out = json.loads(body)
        assert out["series"] == "alpha"
        assert out["done"] == 3 and out["demo_coverage"] == 0.6667
        assert "owner" not in json.dumps(out) and "paths" not in json.dumps(out)

        # 跨组请求拒绝
        status, body = _request(srv, "GET", f"/api/business/metrics?share={token_alpha}&series=beta")
        assert status == 403
        assert json.loads(body)["error"] == "share_scope_denied"

        # 无效 share
        status, body = _request(srv, "GET", "/api/business/metrics?share=bad-token")
        assert status == 401
        assert json.loads(body)["error"] == "share_invalid"

        # share+tenant：token.series 不在租户内拒绝
        status, body = _request(srv, "GET", f"/api/business/metrics?share={token_alpha}&tenant=t2")
        assert status == 403
        assert json.loads(body)["error"] == "share_scope_denied"
        status, body = _request(srv, "GET", f"/api/business/metrics?share={token_alpha}&tenant=t1")
        assert status == 200 and json.loads(body)["series"] == "alpha"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_has_metrics_bar_and_share_support():
    for token in ('id="bizMetricsBar"', 'id="bizMetricDone"', 'id="bizMetricBlocked"',
                  'id="bizMetricDemo"', 'id="bizMetricAvg"', "demo 覆盖率", "平均交付",
                  "/api/business/metrics", "renderBusinessMetrics", "loadBusinessMetrics"):
        assert token in HTML
    assert "loadBusinessMetrics(groupName)" in HTML

    load_fn = HTML[HTML.index("function loadBusinessMetrics"):]
    load_fn = load_fn[:load_fn.index("function renderBusinessDiff")]
    assert "bizShareValue" in load_fn
    assert "/api/business/metrics?share=" in load_fn
    assert "/api/business/metrics?series=" in load_fn

    # 指标渲染只用业务字段，不暴露工程字段
    render_fn = HTML[HTML.index("function renderBusinessMetrics"):]
    render_fn = render_fn[:render_fn.index("function loadBusinessMetrics")]
    for forbidden in ("blocked_reason", "card_title", "owner", ".paths", "verify", "commit"):
        assert forbidden not in render_fn
