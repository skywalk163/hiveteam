# -*- coding: utf-8 -*-
"""T-1502 验收：scripts/business_openapi.py + GET /api/business/openapi。"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_api as api  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_openapi.py"
DOC_FILE = ROOT / "docs" / "业务视图-openapi-v0.5.json"
EXPECTED_PATHS = (
    "/api/business", "/api/business/diff", "/api/business/metrics",
    "/api/business/audit", "/api/business/report", "/api/business/history",
    "/api/business/health", "/api/business/card", "/api/business/share/stats",
    "/api/business/cards", "/api/business/subscriptions", "/api/business/openapi",
)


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


def _get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def _run_script(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60)


def _param_names(op):
    return {p.get("name") for p in (op.get("parameters") or [])}


def test_script_generates_valid_openapi(tmp_path):
    out = tmp_path / "openapi.json"
    p = _run_script("--out", str(out))
    assert p.returncode == 0, p.stdout + p.stderr
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["openapi"] == "3.0.3"
    assert doc["info"]["title"] and doc["info"]["version"].startswith("0.5")
    schemas = doc["components"]["schemas"]
    for path in EXPECTED_PATHS:
        assert path in doc["paths"], path
        op = doc["paths"][path]["get"]
        assert isinstance(op.get("parameters"), list), path
        ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        name = ref.rsplit("/", 1)[-1]
        assert name in schemas, (path, name)
        assert isinstance(schemas[name], dict)
    # 关键 query 参数齐全
    assert {"series", "tenant", "share"} <= _param_names(doc["paths"]["/api/business"]["get"])
    assert "id" in _param_names(doc["paths"]["/api/business/card"]["get"])
    assert {"from", "to", "jti", "ok", "limit", "offset"} <= _param_names(
        doc["paths"]["/api/business/audit"]["get"])
    assert {"series", "state", "q", "limit", "offset", "tenant"} <= _param_names(
        doc["paths"]["/api/business/cards"]["get"])
    assert "series" in _param_names(doc["paths"]["/api/business/subscriptions"]["get"])
    # --json 输出与文件结构一致
    pj = _run_script("--json")
    assert pj.returncode == 0
    assert json.loads(pj.stdout) == doc


def test_committed_doc_matches_generator():
    p = _run_script("--json")
    assert p.returncode == 0
    generated = json.loads(p.stdout)
    assert DOC_FILE.is_file(), "应提交 docs/业务视图-openapi-v0.5.json"
    committed = json.loads(DOC_FILE.read_text(encoding="utf-8"))
    assert committed == generated


def test_api_openapi_and_share_forbidden(tmp_path):
    srv, thread = _serve([_card()], tmp_path)
    try:
        status, body = _get(srv, "/api/business/openapi")
        assert status == 200, body[:300]
        data = json.loads(body)
        p = _run_script("--json")
        assert data == json.loads(p.stdout)

        for q in ("share=anything", "share=x&series=alpha", "share="):
            status, body = _get(srv, f"/api/business/openapi?{q}")
            assert status == 403, (q, status)
            assert json.loads(body)["error"] in ("audit_forbidden", "share_scope_denied")
    finally:
        _stop(srv, thread)