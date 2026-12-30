# -*- coding: utf-8 -*-
"""T-1560 验收：审计 JSONL 链导出 GET /api/business/audit/export?format=jsonl&include_chain=1。

覆盖：application/x-ndjson、每条含 prev_hash/entry_hash、响应头
X-Hive-Audit-Verify: ok|broken（篡改后 broken）、share → 403 audit_forbidden、
既有 csv/json 导出行为不变、非法 format → 400 bad_format。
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
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402


def _card():
    return {
        "id": "T-1401", "title": "任务 T-1401", "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "fde-v06",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }


@pytest.fixture()
def audit(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(path))
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_LEDGER", raising=False)
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_SECRET", raising=False)
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_REVOKED", raising=False)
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
        bs._append_audit({"at": "2026-12-29T10:00:00+08:00", "jti": "j1",
                          "series": "fde-v06", "ok": True, "reason": "ok"}, str(path))
        bs._append_audit({"at": "2026-12-29T10:01:00+08:00", "jti": "j2",
                          "series": "fde-v06", "ok": False, "reason": "expired"}, str(path))
        bs._append_audit({"at": "2026-12-29T10:02:00+08:00", "jti": "j3",
                          "series": "other", "ok": True, "reason": "ok"}, str(path))
        yield srv, path
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _request(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type"), resp.getheader("X-Hive-Audit-Verify"), resp.read()
    finally:
        conn.close()


def test_jsonl_chain_export_ok_and_tamper_broken(audit):
    srv, path = audit
    code, ctype, verify, raw = _request(
        srv, "/api/business/audit/export?format=jsonl&include_chain=1&series=fde-v06")
    assert code == 200
    assert "application/x-ndjson" in ctype
    assert verify == "ok"
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    assert len(rows) == 2
    assert all(r.get("prev_hash") is not None and r.get("entry_hash") for r in rows)
    assert rows[0]["prev_hash"] == ""
    assert rows[1]["prev_hash"] == rows[0]["entry_hash"]
    assert all(set(r) <= {"at", "jti", "series", "ok", "reason", "prev_hash", "entry_hash"}
               for r in rows)

    # 篡改中间一条 reason → 验链头变 broken
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    lines[0]["reason"] = "tampered"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in lines) + "\n",
                    encoding="utf-8")
    code, ctype, verify, raw = _request(
        srv, "/api/business/audit/export?format=jsonl&include_chain=1&series=fde-v06")
    assert code == 200 and verify == "broken"


def test_jsonl_without_chain_and_existing_csv_json_unchanged(audit):
    srv, _path = audit
    code, ctype, verify, raw = _request(srv, "/api/business/audit/export?format=jsonl")
    assert code == 200 and "application/x-ndjson" in ctype and verify is None
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    assert len(rows) == 3
    assert all("entry_hash" not in r for r in rows)

    code, ctype, _v, raw = _request(srv, "/api/business/audit/export?format=csv")
    assert code == 200 and "text/csv" in ctype
    assert raw.decode("utf-8").splitlines()[0] == "at,jti,series,ok,reason"

    code, ctype, _v, raw = _request(srv, "/api/business/audit/export?format=json")
    assert code == 200 and "application/json" in ctype
    assert json.loads(raw)["total"] == 3


def test_guards_share_and_bad_format(audit):
    srv, _path = audit
    code, _c, _v, raw = _request(
        srv, "/api/business/audit/export?format=jsonl&include_chain=1&share=tok")
    assert code == 403 and json.loads(raw)["error"] == "audit_forbidden"
    code, _c, _v, raw = _request(srv, "/api/business/audit/export?format=xml")
    assert code == 400 and json.loads(raw)["error"] == "bad_format"
