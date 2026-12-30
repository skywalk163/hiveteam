# -*- coding: utf-8 -*-
"""T-1565 验收：卡片 CSV 导出 GET /api/business/cards/export?format=csv&series=。

覆盖：与 /api/business/cards 同一外部安全字段集（不含 owner/agent/内部字段）、
逗号/换行/UTF-8 正确转义、share 仅允许 token.series（跨组 403 share_scope_denied）、
非法 format 400 bad_format、缺 series 400 series_required。
"""

from __future__ import annotations

import csv
import http.client
import io
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import dashboard_api as api  # noqa: E402

SECRET = "test-secret-for-T1565-0123456789abcdef"
NOW = 1_800_000_000


def _card(tid, **extra):
    c = {
        "id": tid, "title": "工程标题-" + tid, "state": "done", "owner": "secret-owner",
        "agent": "secret-agent", "priority": "P0", "repo": "hiveteam", "series": "fde-v06",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "2026-12-29T10:00:00+08:00",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }
    c.update(extra)
    return c


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("HIVE_BUSINESS_REVOKED", str(tmp_path / "revoked.json"))
    monkeypatch.setenv("HIVE_BUSINESS_NOW", str(NOW))
    monkeypatch.setenv("HIVE_BUSINESS_TENANTS", str(tmp_path / "tenants.json"))
    cards = [
        _card("T-1558", business_outcome="只读守卫，含,逗号与\n换行及中文"),
        _card("T-1559", business_outcome="运营总览 API",
              demo_ref="docs/FDE-v06落地验收.md#t-1559"),
        _card("T-9999", series="other", business_outcome="别的组"),
    ]
    coord = tmp_path / "coord"
    coord.mkdir()
    dash = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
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
        return resp.status, resp.getheader("Content-Type"), resp.read()
    finally:
        conn.close()


def test_csv_export_fields_escaping_and_share_scope(env):
    srv = env
    code, ctype, raw = _get(srv, "/api/business/cards/export?format=csv&series=fde-v06")
    assert code == 200 and "text/csv" in ctype
    text = raw.decode("utf-8")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == 2
    assert set(rows[0]) == {"id", "series", "title", "state_label", "business_outcome",
                            "demo_ref", "demo_status", "updated_at"}
    by_id = {r["id"]: r for r in rows}
    assert by_id["T-1558"]["business_outcome"] == "只读守卫，含,逗号与\n换行及中文"
    assert by_id["T-1559"]["demo_ref"] == "docs/FDE-v06落地验收.md#t-1559"
    assert "secret-owner" not in text and "secret-agent" not in text
    assert "工程标题-" not in text  # 无业务结果时不回落工程标题
    assert "T-9999" not in text

    # share 只允许 token.series
    tok = bs.mint("fde-v06", ttl=3600, now=NOW)["token"]
    code, ctype, raw = _get(srv, "/api/business/cards/export?format=csv&share=" + tok)
    assert code == 200 and len(list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))) == 2
    code, _c, raw = _get(srv, "/api/business/cards/export?format=csv&series=other&share=" + tok)
    assert code == 403 and json.loads(raw)["error"] == "share_scope_denied"

    # 守卫
    code, _c, raw = _get(srv, "/api/business/cards/export?format=json&series=fde-v06")
    assert code == 400 and json.loads(raw)["error"] == "bad_format"
    code, _c, raw = _get(srv, "/api/business/cards/export?format=csv")
    assert code == 400 and json.loads(raw)["error"] == "series_required"
