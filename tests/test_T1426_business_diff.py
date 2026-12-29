# -*- coding: utf-8 -*-
"""T-1426 验收：业务快照与周对比（business_snapshot.py record + GET /api/business/diff + 页面本周变化）。"""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import business_snapshot as snap  # noqa: E402
import dashboard_api as api  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_snapshot.py"
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
NOW = "2026-12-28T12:00:00+08:00"


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "internal-light",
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


def _write_task(coord: Path, tid: str, series: str, state: str, demo_ref: str = ""):
    folder = coord / "tasks" / "hiveteam"
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {tid}", f"title: 任务 {tid}", "repo: hiveteam", "base: main",
             f"state: {state}", f"series: {series}"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# {tid}", ""]
    (folder / f"{tid}.md").write_text("\n".join(lines), encoding="utf-8")


def _make_coord(coord: Path):
    _write_task(coord, "T-0001", "alpha", "running")
    _write_task(coord, "T-0002", "alpha", "done", "https://example.com/demo/a2")
    _write_task(coord, "T-0003", "alpha", "done", "")
    _write_task(coord, "T-0004", "beta", "blocked")
    _write_task(coord, "T-0005", "beta", "done", "docs/demo.md")


def _run_cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60)


# ---------------- record / ledger ----------------
def test_record_writes_ledger_format_and_is_idempotent(tmp_path):
    coord = tmp_path / "coord"
    _make_coord(coord)
    ledger = tmp_path / "snaps.jsonl"
    proc = _run_cli("record", "--hive-dir", str(coord), "--ledger", str(ledger),
                    "--at", "2026-12-21T09:00:00+08:00", "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = json.loads(proc.stdout)
    assert out["schema"] == "hiveteam.business-snapshot/v1"
    assert sorted(out["recorded"]) == ["alpha", "beta"]

    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) == 2
    by_series = {r["series"]: r for r in rows}
    alpha = by_series["alpha"]
    assert set(alpha) == {"at", "series", "done", "blocked", "demo_covered", "cards"}
    assert alpha["at"] == "2026-12-21T09:00:00+08:00"
    assert alpha["done"] == 2 and alpha["blocked"] == 0 and alpha["demo_covered"] == 1
    assert alpha["cards"] == {
        "T-0001": {"state": "running", "demo_ok": False},
        "T-0002": {"state": "done", "demo_ok": True},
        "T-0003": {"state": "done", "demo_ok": False},
    }
    beta = by_series["beta"]
    assert beta["done"] == 1 and beta["blocked"] == 1 and beta["demo_covered"] == 1
    # 不写敏感路径/token
    raw = ledger.read_text(encoding="utf-8")
    assert str(coord) not in raw and "token" not in raw

    # 同 (at, series) 重复 record 幂等跳过
    proc2 = _run_cli("record", "--hive-dir", str(coord), "--ledger", str(ledger),
                     "--at", "2026-12-21T09:00:00+08:00", "--json")
    assert proc2.returncode == 0
    out2 = json.loads(proc2.stdout)
    assert out2["recorded"] == [] and sorted(out2["skipped"]) == ["alpha", "beta"]
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 2

    # 带 --series 只写单组；新 at 追加
    proc3 = _run_cli("record", "--hive-dir", str(coord), "--series", "alpha",
                     "--ledger", str(ledger), "--at", "2026-12-28T09:00:00+08:00", "--json")
    assert proc3.returncode == 0
    assert json.loads(proc3.stdout)["recorded"] == ["alpha"]
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[-1])["series"] == "alpha"


def test_record_rejects_bad_series(tmp_path):
    coord = tmp_path / "coord"
    _make_coord(coord)
    proc = _run_cli("record", "--hive-dir", str(coord), "--series", "Bad Series!",
                    "--ledger", str(tmp_path / "l.jsonl"))
    assert proc.returncode != 0
    assert "bad_series" in proc.stdout


def test_record_env_ledger_default(tmp_path, monkeypatch):
    coord = tmp_path / "coord"
    _make_coord(coord)
    ledger = tmp_path / "env-ledger.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(ledger))
    out = snap.record_snapshots(hive_dir=str(coord), series="alpha",
                                at="2026-12-21T09:00:00+08:00")
    assert out["recorded"] == ["alpha"]
    assert ledger.is_file()


# ---------------- diff_snapshots ----------------
def test_diff_snapshots_fields_positive_and_negative():
    prev = {"at": "t1", "series": "alpha", "cards": {
        "T-1": {"state": "running", "demo_ok": False},
        "T-2": {"state": "done", "demo_ok": True},
        "T-3": {"state": "ready", "demo_ok": False},
        "T-4": {"state": "running", "demo_ok": True},
    }}
    cur = {"at": "t2", "series": "alpha", "cards": {
        "T-1": {"state": "done", "demo_ok": True},
        "T-2": {"state": "done", "demo_ok": False},
        "T-3": {"state": "blocked", "demo_ok": False},
        "T-4": {"state": "running", "demo_ok": True},
        "T-5": {"state": "blocked", "demo_ok": False},
    }}
    out = snap.diff_snapshots(prev, cur)
    assert out["schema"] == "hiveteam.business-diff/v1"
    assert out["available"] is True
    assert out["from"] == "t1" and out["to"] == "t2"
    assert out["cards_added"] == ["T-5"]
    assert out["cards_done"] == ["T-1"]
    assert out["newly_blocked"] == ["T-3", "T-5"]
    assert out["demo_added"] == ["T-1"]
    assert out["demo_removed"] == ["T-2"]

    # 无变化 / 反向：不造假
    same = snap.diff_snapshots(prev, prev)
    assert same["cards_added"] == [] and same["cards_done"] == []
    assert same["newly_blocked"] == [] and same["demo_added"] == [] and same["demo_removed"] == []
    empty = snap.diff_snapshots({}, {})
    assert empty["available"] is True
    assert empty["cards_added"] == [] and empty["from"] is None and empty["to"] is None


# ---------------- API ----------------
@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1426-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    ledger = tmp_path / "snaps.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SNAPSHOT_LEDGER", str(ledger))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "ledger": ledger, "coord": coord}


def _append(ledger: Path, series: str, at: str, cards: dict):
    rec = {"at": at, "series": series,
           "cards": cards}
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def test_api_diff_insufficient_and_validation(env):
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business/diff?series=alpha")
        assert status == 200
        assert json.loads(body) == {"available": False, "reason": "insufficient_snapshots"}

        _append(env["ledger"], "alpha", "2026-12-21T09:00:00+08:00",
                {"T-1": {"state": "running", "demo_ok": False}})
        status, body = _request(srv, "GET", "/api/business/diff?series=alpha")
        assert status == 200
        assert json.loads(body) == {"available": False, "reason": "insufficient_snapshots"}

        status, body = _request(srv, "GET", "/api/business/diff")
        assert status == 400
        assert json.loads(body)["error"] == "series_required"

        status, body = _request(srv, "GET", "/api/business/diff?series=Bad%20Series")
        assert status == 400
        assert json.loads(body)["error"] == "bad_series"
    finally:
        _stop(srv, thread)


def test_api_diff_normal_and_cross_series_isolation(env):
    _append(env["ledger"], "alpha", "2026-12-21T09:00:00+08:00",
            {"T-1": {"state": "running", "demo_ok": False},
             "T-2": {"state": "done", "demo_ok": True}})
    _append(env["ledger"], "beta", "2026-12-21T09:00:00+08:00",
            {"B-1": {"state": "running", "demo_ok": False}})
    _append(env["ledger"], "alpha", "2026-12-28T09:00:00+08:00",
            {"T-1": {"state": "done", "demo_ok": True},
             "T-2": {"state": "done", "demo_ok": False},
             "T-3": {"state": "blocked", "demo_ok": False}})
    _append(env["ledger"], "beta", "2026-12-28T09:00:00+08:00",
            {"B-1": {"state": "blocked", "demo_ok": False},
             "B-2": {"state": "done", "demo_ok": True}})
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _request(srv, "GET", "/api/business/diff?series=alpha")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-diff/v1"
        assert data["available"] is True
        assert data["from"] == "2026-12-21T09:00:00+08:00"
        assert data["to"] == "2026-12-28T09:00:00+08:00"
        assert data["cards_added"] == ["T-3"]
        assert data["cards_done"] == ["T-1"]
        assert data["newly_blocked"] == ["T-3"]
        assert data["demo_added"] == ["T-1"]
        assert data["demo_removed"] == ["T-2"]
        # 跨组隔离：alpha 结果不含 beta 的 B-*
        assert "B-1" not in json.dumps(data)

        status, body = _request(srv, "GET", "/api/business/diff?series=beta")
        assert status == 200
        data = json.loads(body)
        assert data["cards_added"] == ["B-2"]
        assert data["newly_blocked"] == ["B-1"]
        assert data["cards_done"] == []
        assert "T-1" not in json.dumps(data)
    finally:
        _stop(srv, thread)


def test_api_diff_share_readonly_and_scope(env):
    _append(env["ledger"], "alpha", "2026-12-21T09:00:00+08:00",
            {"T-1": {"state": "running", "demo_ok": False}})
    _append(env["ledger"], "alpha", "2026-12-28T09:00:00+08:00",
            {"T-1": {"state": "done", "demo_ok": True}})
    token = bs.mint("alpha", minutes=30)["token"]
    srv, thread = _serve([_card()], env["coord"])
    try:
        status, body = _request(srv, "GET", f"/api/business/diff?share={token}")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["available"] is True and data["cards_done"] == ["T-1"]
        # 不含工程字段
        assert "state" not in json.dumps(data)
        assert "blocked_reason" not in json.dumps(data)
        assert "card_title" not in json.dumps(data)

        status, body = _request(srv, "GET", f"/api/business/diff?share={token}&series=beta")
        assert status == 403
        assert json.loads(body)["error"] == "share_scope_denied"

        status, body = _request(srv, "GET", "/api/business/diff?share=bad-token")
        assert status == 401
        assert json.loads(body)["error"] == "share_invalid"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_has_weekly_diff_block():
    assert 'id="bizDiffWrap"' in HTML
    assert "本周变化" in HTML
    assert "/api/business/diff" in HTML
    assert "快照不足，暂无周对比" in HTML
    assert "renderBusinessDiff" in HTML
    assert "loadBusinessDiff" in HTML
    fn = HTML[HTML.index("function loadBusinessDiff"):]
    fn = fn[:fn.index("function renderBusinessAudit")]
    assert "bizShareValue" in fn
    assert "/api/business/diff?share=" in fn
    assert "/api/business/diff?series=" in fn
    # 页面渲染只用业务字段，不引用工程字段
    render_fn = HTML[HTML.index("function renderBusinessDiff"):]
    render_fn = render_fn[:render_fn.index("function loadBusinessDiff")]
    for forbidden in ("blocked_reason", "card_title", ".state", "owner"):
        assert forbidden not in render_fn
