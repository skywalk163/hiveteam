# -*- coding: utf-8 -*-
"""T-1566 验收：周报历史 diff GET /api/business/history/diff?from=&to=[&series=]。

覆盖：卡总数/done/blocked/demo 覆盖率变化与新增完成卡号列表、缺周 404
history_not_found、share 403 audit_forbidden、非法 week 400 bad_week、
既有 /api/business/history 接口不变。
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

import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402


def _card():
    return {
        "id": "T-1401", "title": "任务 T-1401", "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "fde-v06",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }


def _report(metrics):
    return ("【fde-v06 业务进展】\n\n一、正在验证什么\n- 假设：略\n\n"
            "二、已经能用什么\n- 暂无\n\n三、卡在等谁\n- 暂无\n\n"
            "<!-- hiveteam.history.metrics/v1 " + json.dumps(metrics) + " -->\n")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    reports = tmp_path / "reports"
    monkeypatch.setenv("HIVE_BUSINESS_REPORTS_DIR", str(reports))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    bv.write_report_archive("fde-v06", "2026-W52", _report({
        "total": 10, "done": 6, "blocked": 2, "demo_covered": 4,
        "done_ids": ["T-1558", "T-1559"],
    }))
    bv.write_report_archive("fde-v06", "2026-W53", _report({
        "total": 14, "done": 9, "blocked": 1, "demo_covered": 8,
        "done_ids": ["T-1558", "T-1559", "T-1560", "T-1561", "T-1562"],
    }))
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
        yield srv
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


def test_history_diff_metrics_and_new_done_ids(env):
    srv = env
    code, raw = _get(srv, "/api/business/history/diff?from=2026-W52&to=2026-W53&series=fde-v06")
    assert code == 200
    data = json.loads(raw.decode("utf-8"))
    assert data["schema"] == "hiveteam.business-history-diff/v1"
    assert data["from"] == "2026-W52" and data["to"] == "2026-W53"
    assert data["delta"] == {"total": 4, "done": 3, "blocked": -1,
                             "demo_ratio": round(round(8 / 9, 4) - round(4 / 6, 4), 4)}
    assert data["new_done_ids"] == ["T-1560", "T-1561", "T-1562"]
    assert data["to_metrics"]["demo_covered"] == 8
    # 既有 history 接口不变
    code, raw = _get(srv, "/api/business/history?series=fde-v06")
    assert code == 200
    assert [w["week"] for w in json.loads(raw)["weeks"]] == ["2026-W53", "2026-W52"]


def test_history_diff_guards(env):
    srv = env
    code, raw = _get(srv, "/api/business/history/diff?from=2026-W52&to=2026-W51&series=fde-v06")
    assert code == 404 and json.loads(raw)["error"] == "history_not_found"
    code, raw = _get(srv, "/api/business/history/diff?from=bad&to=2026-W53&series=fde-v06")
    assert code == 400 and json.loads(raw)["error"] == "bad_week"
    code, raw = _get(srv, "/api/business/history/diff?from=2026-W52&to=2026-W53&series=fde-v06&share=tok")
    assert code == 403 and json.loads(raw)["error"] == "audit_forbidden"
    code, raw = _get(srv, "/api/business/history/diff?from=2026-W52&to=2026-W53")
    assert code == 400 and json.loads(raw)["error"] == "series_required"


def test_parse_history_metrics_fallback_without_comment():
    md = ("【fde-v06 业务进展】\n\n二、已经能用什么\n"
          "- T-1558 只读守卫（demo: docs/a.md，验收人：甲）\n"
          "- T-1559 运营总览（demo: 暂无，验收人：乙）\n\n"
          "三、卡在等谁\n- 等待签字 —— 需要您确认\n")
    m = bv.parse_history_metrics(md)
    assert m["done"] == 2 and m["blocked"] == 1 and m["total"] == 3
    assert m["demo_covered"] == 1 and m["demo_ratio"] == 0.5
    assert m["done_ids"] == ["T-1558", "T-1559"]
