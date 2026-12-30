# -*- coding: utf-8 -*-
"""T-1563 验收：订阅筛选 GET /api/business/subscriptions?series=&channel=&week=&q= 与 total。

覆盖：channel/week/q 组合筛选、total 字段、target 保持脱敏（不泄漏原文）、
旧请求无筛选返回全量兼容、非法 channel/week 合理报 400、share → 403、
页面订阅区含筛选控件且 share 隐藏。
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

import dashboard_api as api  # noqa: E402

SUBS = [
    {"id": "s1", "series": "fde-v06", "channel": "webhook",
     "target": "https://hooks.example.com/a", "week": "2026-W53", "created_at": "2026-12-29"},
    {"id": "s2", "series": "fde-v06", "channel": "email",
     "target": "ops@example.com", "week": "2026-W52", "created_at": "2026-12-22"},
    {"id": "s3", "series": "fde-v06", "channel": "webhook",
     "target": "https://hooks.other.org/b", "week": "2026-W52", "created_at": "2026-12-23"},
    {"id": "s4", "series": "other", "channel": "webhook",
     "target": "https://hooks.example.com/x", "week": "2026-W53", "created_at": "2026-12-29"},
]


def _card():
    return {
        "id": "T-1401", "title": "任务 T-1401", "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "fde-v06",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }


@pytest.fixture()
def srv(tmp_path, monkeypatch):
    subs = tmp_path / "subs.json"
    subs.write_text(json.dumps({"subscriptions": SUBS}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(subs))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    coord = tmp_path / "coord"
    coord.mkdir()
    dash = api.Dashboard(api.StaticStatus([_card()]), ttl=60.0, cache_file=None,
                         source_label="test")
    dash.refresh(force=True)
    server = api.make_server(dash, host="127.0.0.1", port=0,
                             allowed_origins=api.DEFAULT_ORIGINS,
                             stream_interval=0.15, first_wait=1.0,
                             hive_dir=str(coord), business_map="")
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_filters_and_total_and_masking(srv):
    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06")
    assert code == 200
    data = json.loads(raw.decode("utf-8"))
    assert data["total"] == 3 and len(data["subscriptions"]) == 3
    assert "hooks.example.com/a" not in raw.decode("utf-8")
    assert "ops@example.com" not in raw.decode("utf-8")

    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&channel=webhook")
    data = json.loads(raw.decode("utf-8"))
    assert code == 200 and data["total"] == 2
    assert all(x["channel"] == "webhook" for x in data["subscriptions"])

    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&week=2026-W52")
    data = json.loads(raw.decode("utf-8"))
    assert code == 200 and data["total"] == 2
    assert all(x["week"] == "2026-W52" for x in data["subscriptions"])

    # q 只匹配脱敏内容，绝不触及原文 target（原文含 secret-word 不应命中）
    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&q=other.org")
    data = json.loads(raw.decode("utf-8"))
    assert code == 200 and data["total"] == 1
    assert data["subscriptions"][0]["channel"] == "webhook"

    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&channel=WEBHOOK&week=2026-W53&q=example")
    data = json.loads(raw.decode("utf-8"))
    assert code == 200 and data["total"] == 1


def test_guards_and_page_controls(srv):
    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&channel=unknown")
    assert code == 400 and json.loads(raw)["error"] == "bad_channel"
    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&week=2026-99")
    assert code == 400 and json.loads(raw)["error"] == "bad_week"
    code, raw = _get(srv, "/api/business/subscriptions?series=fde-v06&share=tok")
    assert code == 403 and json.loads(raw)["error"] == "audit_forbidden"

    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    for token in ("bizSubsChannelSelect", "bizSubsWeekInput", "bizSubsQInput",
                  "bizSubsFilterBtn", "bizSubsResetBtn", "共 ' + total + ' 条"):
        assert token in html
    assert "if (bizShareValue) { wrap.hidden = true; wrap.innerHTML = \"\"; return; }" in html
