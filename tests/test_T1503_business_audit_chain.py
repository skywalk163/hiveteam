# -*- coding: utf-8 -*-
"""T-1503 验收：审计哈希链写入 + GET /api/business/audit/verify。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

SECRET = "test-secret-for-T1503-0123456789abcdef"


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


def _append_three(audit_path):
    bs._append_audit({"at": "2026-12-29T10:00:00+08:00", "jti": "j1", "series": "alpha",
                      "ok": True, "reason": "ok"}, str(audit_path))
    bs._append_audit({"at": "2026-12-29T10:01:00+08:00", "jti": "j2", "series": "alpha",
                      "ok": False, "reason": "expired"}, str(audit_path))
    bs._append_audit({"at": "2026-12-29T10:02:00+08:00", "jti": "j3", "series": "beta",
                      "ok": True, "reason": "ok"}, str(audit_path))


def _read_lines(audit_path):
    return [json.loads(x) for x in Path(audit_path).read_text(encoding="utf-8").splitlines()
            if x.strip()]


def _write_lines(audit_path, rows):
    Path(audit_path).write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def test_append_writes_hash_chain_fields(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _append_three(audit)
    rows = _read_lines(audit)
    assert len(rows) == 3
    assert rows[0]["prev_hash"] == ""
    assert len(rows[0]["entry_hash"]) == 64
    assert rows[1]["prev_hash"] == rows[0]["entry_hash"]
    assert rows[2]["prev_hash"] == rows[1]["entry_hash"]
    # 手工重算第一条：sha256("" + canonical(json))
    canonical = json.dumps(
        {k: v for k, v in rows[0].items() if k not in ("entry_hash", "prev_hash")},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    import hashlib
    assert rows[0]["entry_hash"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    out = bv.verify_audit_chain(audit_path=str(audit))
    assert out["schema"] == "hiveteam.business-audit-chain/v1"
    assert out["ok"] is True and out["checked"] == 3 and out["broken_index"] is None
    # series 过滤：alpha 两条
    out_a = bv.verify_audit_chain(series="alpha", audit_path=str(audit))
    assert out_a["ok"] is True and out_a["checked"] == 2


def test_api_verify_ok_tamper_and_legacy(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    coord = tmp_path / "coord"
    coord.mkdir()
    _append_three(audit)

    srv, thread = _serve([_card()], coord)
    try:
        status, body = _get(srv, "/api/business/audit/verify?series=alpha")
        assert status == 200, body[:200]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-audit-chain/v1"
        assert data["ok"] is True and data["checked"] == 2 and data["broken_index"] is None

        # 不带 series：校验全文件 3 条
        status, body = _get(srv, "/api/business/audit/verify")
        assert status == 200
        data = json.loads(body)
        assert data["ok"] is True and data["checked"] == 3

        # share → 403 audit_forbidden
        for q in ("share=x", "share=x&series=alpha"):
            status, body = _get(srv, f"/api/business/audit/verify?{q}")
            assert status == 403
            assert json.loads(body)["error"] == "audit_forbidden"

        # legacy 旧条目（无哈希字段）跳过，不计入 checked，不判破链
        rows = _read_lines(audit)
        legacy = {"at": "2026-12-20T00:00:00+08:00", "jti": "old", "series": "alpha",
                  "ok": True, "reason": "ok"}
        _write_lines(audit, [legacy] + rows)
        status, body = _get(srv, "/api/business/audit/verify?series=alpha")
        assert status == 200
        data = json.loads(body)
        assert data["ok"] is True and data["checked"] == 2

        # 篡改某行 jti → ok False broken_index=1
        rows = _read_lines(audit)[1:]  # 去掉 legacy，回到 3 条有哈希记录
        rows[1]["jti"] = "tampered"
        _write_lines(audit, rows)
        status, body = _get(srv, "/api/business/audit/verify?series=alpha")
        data = json.loads(body)
        assert data["ok"] is False and data["broken_index"] == 1 and data["checked"] == 2

        # 篡改 at 同样检出
        _write_lines(audit, [rows[0], {**rows[1], "jti": "j2", "at": "2026-12-30T00:00:00+08:00"},
                              rows[2]])
        status, body = _get(srv, "/api/business/audit/verify")
        data = json.loads(body)
        assert data["ok"] is False and data["broken_index"] == 1

        # 删中间行 → ok False broken_index=1 (alpha 只剩第一条 + 第三条)
        _write_lines(audit, [rows[0], rows[2]])
        status, body = _get(srv, "/api/business/audit/verify?series=alpha")
        data = json.loads(body)
        assert data["ok"] is False and data["broken_index"] == 1 and data["checked"] == 2
    finally:
        _stop(srv, thread)


def test_legacy_only_chain_ok(tmp_path):
    audit = tmp_path / "legacy.jsonl"
    _write_lines(audit, [
        {"at": "2026-12-20T00:00:00+08:00", "jti": "j1", "series": "alpha", "ok": True},
        {"at": "2026-12-21T00:00:00+08:00", "jti": "j2", "series": "alpha", "ok": False},
    ])
    out = bv.verify_audit_chain(series="alpha", audit_path=str(audit))
    assert out["ok"] is True and out["checked"] == 0 and out["broken_index"] is None