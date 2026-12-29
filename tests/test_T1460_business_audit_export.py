# -*- coding: utf-8 -*-
"""T-1460 验收：审计 from/to 过滤 + export(json/csv) + business_audit_prune 清理。"""

from __future__ import annotations

import csv
import http.client
import io
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_audit_prune as bap  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_audit_prune.py"
NOW = "2026-12-28T12:00:00+08:00"


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "alpha",
        "updated_at": NOW, "finished_at": "", "paths": ["scripts"],
        "needs": ["code"], "verify": ["pytest -q"],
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


def _request(srv, method, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        headers = dict(resp.getheaders())
        return resp.status, body, headers
    finally:
        conn.close()


def _get(srv, path):
    status, body, _ = _request(srv, "GET", path)
    return status, body


AUDIT_ROWS = [
    {"at": "2026-12-20T08:00:00+08:00", "jti": "j1", "series": "alpha", "ok": True,
     "reason": "ok", "token_hint": "do-not-expose"},
    {"at": "2026-12-22T10:00:00+08:00", "jti": "j2", "series": "alpha", "ok": False,
     "reason": 'expired, "bad"'},
    {"at": "2026-12-25T09:00:00+08:00", "jti": "j3", "series": "beta", "ok": True,
     "reason": "ok"},
]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    audit.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in AUDIT_ROWS) + "\n",
                     encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "audit": audit, "coord": coord}


def _run_prune(*args, env_map=None):
    env = dict(os.environ)
    if env_map:
        env.update(env_map)
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


# ---------------- /api/business/audit from/to ----------------
def test_audit_from_to_filter_inclusive(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/business/audit?from=2026-12-22&to=2026-12-22")
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 1 and [i["jti"] for i in data["items"]] == ["j2"]

        # 精确到秒且含端点
        status, body = _get(
            srv, "/api/business/audit?from=2026-12-22T10:00:00%2B08:00"
                 "&to=2026-12-22T10:00:00%2B08:00")
        assert status == 200 and json.loads(body)["total"] == 1

        status, body = _get(srv, "/api/business/audit?from=2026-12-23")
        assert status == 200
        assert [i["jti"] for i in json.loads(body)["items"]] == ["j3"]

        status, body = _get(srv, "/api/business/audit?to=2026-12-20")
        assert status == 200
        assert [i["jti"] for i in json.loads(body)["items"]] == ["j1"]

        # 与 series/tenant 组合
        status, body = _get(srv, "/api/business/audit?series=alpha&from=2026-12-21")
        assert status == 200
        data = json.loads(body)
        assert [i["jti"] for i in data["items"]] == ["j2"]

        # 非法/倒置范围 → 400 bad_time_range
        for q in ("from=not-a-date", "to=2026-13-40", "from=2026-12-25&to=2026-12-20",
                  "from=2026-12-22T10:00:00%2B08:00&to=2026-12-22T09:59:59%2B08:00"):
            status, body = _get(srv, f"/api/business/audit?{q}")
            assert status == 400, (q, body)
            assert json.loads(body)["error"] == "bad_time_range"
    finally:
        _stop(srv, thread)


# ---------------- /api/business/audit/export ----------------
def test_audit_export_json_and_filters(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _get(srv, "/api/business/audit/export?format=json&series=alpha")
        assert status == 200
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-audit-export/v1"
        assert data["total"] == 2
        assert [i["jti"] for i in data["items"]] == ["j1", "j2"]
        for item in data["items"]:
            assert set(item) <= {"at", "jti", "series", "ok", "reason"}
            assert "token_hint" not in item

        # 默认 format=json
        status, body = _get(srv, "/api/business/audit/export")
        assert status == 200 and json.loads(body)["total"] == 3

        status, body = _get(srv, "/api/business/audit/export?ok=false&from=2026-12-22")
        assert status == 200
        data = json.loads(body)
        assert data["total"] == 1 and data["items"][0]["jti"] == "j2"

        status, body = _get(srv, "/api/business/audit/export?format=xml")
        assert status == 400 and json.loads(body)["error"] == "bad_format"

        status, body = _get(srv, "/api/business/audit/export?from=2026-12-30&to=2026-12-01")
        assert status == 400 and json.loads(body)["error"] == "bad_time_range"
    finally:
        _stop(srv, thread)


def test_audit_export_csv_and_share_forbidden(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body, headers = _request(
            srv, "GET", "/api/business/audit/export?format=csv&series=alpha")
        assert status == 200
        assert headers.get("Content-Type") == "text/csv; charset=utf-8"
        assert 'attachment; filename="business-audit.csv"' in headers.get("Content-Disposition", "")
        rows = list(csv.reader(io.StringIO(body.decode("utf-8"))))
        assert rows[0] == ["at", "jti", "series", "ok", "reason"]
        assert len(rows) == 3
        assert rows[1][1] == "j1" and rows[1][3] == "true"
        assert rows[2][1] == "j2" and rows[2][3] == "false"
        assert rows[2][4] == 'expired, "bad"'  # CSV 转义后往返一致
        assert "token_hint" not in body.decode("utf-8")

        # 任何 share 参数 → 403 audit_forbidden，不返回审计内容
        for q in ("share=anything", "share=x&format=csv", "share=x&format=json&series=alpha"):
            status, body = _get(srv, f"/api/business/audit/export?{q}")
            assert status == 403
            assert json.loads(body)["error"] == "audit_forbidden"
            assert b"j1" not in body
    finally:
        _stop(srv, thread)


# ---------------- business_audit_prune.py ----------------
def _write_lines(path: Path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_prune_dry_run_apply_and_bad_lines(tmp_path):
    audit = tmp_path / "audit.jsonl"
    old = json.dumps({"at": "2026-12-01T00:00:00+08:00", "jti": "old", "series": "a", "ok": True})
    keep = json.dumps({"at": "2026-12-28T00:00:00+08:00", "jti": "new", "series": "a", "ok": True})
    keep_edge = json.dumps({"at": "2026-12-23T00:00:00+08:00", "jti": "edge", "series": "a", "ok": True})
    bad_json = "{not json"
    bad_at = json.dumps({"at": "nope", "jti": "badat", "series": "a", "ok": True})
    no_at = json.dumps({"jti": "noat", "series": "a", "ok": True})
    original = [old, keep, keep_edge, bad_json, bad_at, no_at]
    _write_lines(audit, original)
    before = audit.read_text(encoding="utf-8")

    # 默认 dry-run（显式 --now=2026-12-29，days=7 → cutoff 2026-12-22）：不改文件
    NOW_ARG = ("--now", "2026-12-29T00:00:00+08:00")
    p1 = _run_prune("--audit", str(audit), "--days", "7", *NOW_ARG, "--json")
    assert p1.returncode == 0, p1.stdout + p1.stderr
    out1 = json.loads(p1.stdout)
    assert out1["schema"] == "hiveteam.business-audit-prune/v1"
    assert out1["dry_run"] is True
    assert out1["total"] == 6 and out1["keep"] == 2 and out1["delete"] == 1 and out1["skipped"] == 3
    assert audit.read_text(encoding="utf-8") == before

    # --dry-run 显式同样不写
    p_dry = _run_prune("--audit", str(audit), "--days", "7", "--dry-run", *NOW_ARG, "--json")
    assert p_dry.returncode == 0 and audit.read_text(encoding="utf-8") == before

    # --apply 只保留新条目（坏行丢弃并计入 skipped）
    p2 = _run_prune("--audit", str(audit), "--days", "7", "--apply", *NOW_ARG, "--json")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    out2 = json.loads(p2.stdout)
    assert out2["dry_run"] is False
    assert out2["total"] == 6 and out2["keep"] == 2 and out2["delete"] == 1 and out2["skipped"] == 3
    remaining = [json.loads(x) for x in audit.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert [r["jti"] for r in remaining] == ["new", "edge"]


def test_prune_missing_file_and_bad_days(tmp_path):
    missing = tmp_path / "nope.jsonl"
    p = _run_prune("--audit", str(missing), "--days", "30",
                   "--now", "2026-12-29T00:00:00+08:00", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["total"] == 0 and out["keep"] == 0 and out["delete"] == 0 and out["skipped"] == 0
    assert out["dry_run"] is True
    assert not missing.exists()

    audit = tmp_path / "a.jsonl"
    audit.write_text("", encoding="utf-8")
    p_bad = _run_prune("--audit", str(audit), "--days", "0",
                       "--now", "2026-12-29T00:00:00+08:00", "--json")
    assert p_bad.returncode == 2
    assert json.loads(p_bad.stdout)["error"] == "bad_days"


def test_prune_python_api_fixed_now(tmp_path):
    audit = tmp_path / "a.jsonl"
    _write_lines(audit, [
        json.dumps({"at": "2026-01-01T00:00:00+08:00", "jti": "old"}),
        json.dumps({"at": "2026-01-10T00:00:00+08:00", "jti": "keep"}),
    ])
    out = bap.prune_audit(str(audit), 5, dry_run=True, now="2026-01-12T00:00:00+08:00")
    assert out["keep"] == 1 and out["delete"] == 1 and out["skipped"] == 0
    assert len(audit.read_text(encoding="utf-8").splitlines()) == 2

    # 单测 helper：时间范围解析
    start, end = bv.parse_audit_time_range("2026-12-22", "2026-12-22")
    assert start.hour == 0 and end.hour == 23 and start <= end
    with pytest.raises(ValueError):
        bv.parse_audit_time_range("2026-12-23", "2026-12-22")