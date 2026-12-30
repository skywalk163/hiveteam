# -*- coding: utf-8 -*-
"""T-1558 守护：T-1383 旧只读断言收敛为「除健康台账 POST 外不放行 /api/business 写路由」。

固化两层语义：
  1. 静态层：`do_POST` 中唯一允许的 `/api/business` 路由是 `/api/business/health/record`；
     业务视图脚本仍保持只读（无 POST/PUT/DELETE/PATCH、无 method:、无写按钮）。
  2. 运行层：真实 dashboard_api HTTP 服务上，POST 白名单路由成功，
     其余 `/api/business/*` POST 一律 404（不放行写路由），GET 只读接口仍 200。
不改业务代码。
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_api as api  # noqa: E402

HTML = ROOT / "web" / "dashboard.html"
API_SRC = ROOT / "scripts" / "dashboard_api.py"
WHITELIST = "/api/business/health/record"


def _post_body() -> str:
    src = API_SRC.read_text(encoding="utf-8")
    return src.split("def do_POST", 1)[1].split("def _handle_tasks", 1)[0]


def _biz_js() -> str:
    html = HTML.read_text(encoding="utf-8")
    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I)
    script = "\n".join(blocks)
    start = script.find("T-1383：业务视图")
    assert start >= 0
    end = script.find("function boot()", start)
    assert end > start
    return script[start:end]


def test_do_post_whitelist_only_health_record():
    body = _post_body()
    assert '"%s"' % WHITELIST in body
    assert "def _handle_business_health_record_post" in API_SRC.read_text(encoding="utf-8")
    # 去掉白名单字面量后，do_POST 中不得再出现任何 /api/business 写路由
    assert "/api/business" not in body.replace('"%s"' % WHITELIST, "")


def test_business_view_read_only_assertions_retained():
    biz_js = _biz_js()
    for forbidden in ("POST", "PUT", "DELETE", "PATCH",
                      "/api/sandbox/claim", "/api/sandbox/submit", "/api/agent/report",
                      "/api/proposals", "method:"):
        assert forbidden not in biz_js, f"业务视图脚本出现写痕迹：{forbidden}"
    assert "只读" in HTML.read_text(encoding="utf-8")


def _serve(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_HEALTH_LEDGER", str(tmp_path / "health.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(tmp_path / "snaps.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    coord = tmp_path / "coord"
    coord.mkdir()
    dashboard = api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None,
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


def test_post_whitelist_allowed_and_other_business_writes_rejected(tmp_path, monkeypatch):
    srv, thread = _serve(tmp_path, monkeypatch)
    try:
        # 白名单 POST 成功（健康台账 POST 不受影响）
        code, raw = _request(srv, "POST", WHITELIST + "?series=fde-v06", body=b"{}")
        assert code == 200, raw[:300]
        data = json.loads(raw.decode("utf-8"))
        assert data.get("ok") is True
        assert data.get("record")

        # 非白名单 /api/business 写路由一律 404（不放行）
        for path in (
            "/api/business/ops",
            "/api/business/audit/export",
            "/api/business/audit/stats",
            "/api/business/share/tokens",
            "/api/business/subscriptions",
            "/api/business/cards/export",
            "/api/business/history/diff",
            "/api/business/health/history",
        ):
            code, raw = _request(srv, "POST", path, body=b"{}")
            assert code == 404, f"不应放行 POST {path}，实际 {code}: {raw[:200]}"

        # 业务视图只读 GET 入口仍可用
        code, raw = _request(srv, "GET", "/api/business?series=fde-v06")
        assert code == 200, raw[:300]
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
