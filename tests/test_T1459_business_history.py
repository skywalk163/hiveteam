# -*- coding: utf-8 -*-
"""T-1459 验收：周报历史归档 + GET /api/business/history + 页面历史周报区。"""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_notify as bn  # noqa: E402
import business_share as bs  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_notify.py"
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
NOW = "2026-12-28T12:00:00+08:00"


def _write_task(coord: Path, tid: str, series: str, state: str,
                demo_ref: str = "", outcome: str = ""):
    folder = coord / "tasks" / "hiveteam"
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {tid}", f"title: 任务 {tid}", "repo: hiveteam", "base: main",
             f"state: {state}", f"series: {series}", "owner: alice"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    if outcome:
        lines.append(f"business_outcome: {outcome}")
    lines += ["---", "", f"# {tid}", ""]
    (folder / f"{tid}.md").write_text("\n".join(lines), encoding="utf-8")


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
        headers = dict(resp.getheaders())
        return resp.status, body, headers
    finally:
        conn.close()


def _get(srv, path):
    status, body, _ = _request(srv, "GET", path)
    return status, body


def _run_cli(*args, env_map=None):
    env = dict(os.environ)
    if env_map:
        env.update(env_map)
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    subs = tmp_path / "subs.json"
    outbox = tmp_path / "outbox.jsonl"
    reports = tmp_path / "reports"
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(subs))
    monkeypatch.setenv("HIVE_BUSINESS_OUTBOX", str(outbox))
    monkeypatch.setenv("HIVE_BUSINESS_REPORTS_DIR", str(reports))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1459-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    coord = tmp_path / "coord"
    _write_task(coord, "T-3001", "alpha", "done",
                "https://example.com/demo/a", "周报里能一眼看到可用结果")
    _write_task(coord, "T-3002", "alpha", "blocked")
    _write_task(coord, "T-3003", "beta", "done", "docs/demo.md", "另一组结果")
    return {"tmp": tmp_path, "subs": subs, "outbox": outbox, "reports": reports, "coord": coord}


# ---------------- 归档纯函数 / run 归档 ----------------
def test_archive_helper_actions(tmp_path):
    d = tmp_path / "reports"
    p1 = bv.write_report_archive("alpha", "2026-W52", "# v1\n", reports_dir=d)
    assert p1["action"] == "written" and p1["bytes"] == len("# v1\n".encode("utf-8"))
    dest = Path(p1["path"])
    assert dest == d / "alpha" / "2026-W52.md" and dest.read_text(encoding="utf-8") == "# v1\n"

    p2 = bv.write_report_archive("alpha", "2026-W52", "# v1\n", reports_dir=d)
    assert p2["action"] == "unchanged"

    p3 = bv.write_report_archive("alpha", "2026-W52", "# v2\n", reports_dir=d)
    assert p3["action"] == "conflict"
    assert dest.read_text(encoding="utf-8") == "# v1\n"

    p4 = bv.write_report_archive("alpha", "2026-W52", "# v2\n", reports_dir=d, force=True)
    assert p4["action"] == "overwritten"
    assert dest.read_text(encoding="utf-8") == "# v2\n"

    p5 = bv.write_report_archive("alpha", "2026-W01", "# dry\n", reports_dir=d, dry_run=True)
    assert p5["action"] == "dry_run"
    assert not (d / "alpha" / "2026-W01.md").exists()


def test_run_archives_written_unchanged_conflict_force_dryrun(env):
    # 首次 run → written
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--label", "l1", "--json")
    p1 = _run_cli("run", "--week", "2026-W52", "--hive-dir", str(env["coord"]), "--json")
    assert p1.returncode == 0, p1.stdout + p1.stderr
    out1 = json.loads(p1.stdout)
    arch = out1["results"][0]["archive"]
    assert arch["action"] == "written"
    dest = env["reports"] / "alpha" / "2026-W52.md"
    assert Path(arch["path"]) == dest and dest.is_file()
    assert arch["bytes"] == dest.stat().st_size
    content1 = dest.read_text(encoding="utf-8")
    assert "【alpha 业务进展 · 2026-W52】" in content1

    # 新订阅同组同周（相同正文）→ unchanged
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--label", "l2", "--json")
    p2 = _run_cli("run", "--week", "2026-W52", "--hive-dir", str(env["coord"]), "--json")
    assert p2.returncode == 0
    out2 = json.loads(p2.stdout)
    arch2 = [r for r in out2["results"] if r.get("status") == "written"][0]["archive"]
    assert arch2["action"] == "unchanged"
    assert dest.read_text(encoding="utf-8") == content1

    # 手工改归档内容 → 默认 conflict 不覆盖
    dest.write_text("旧内容不同\n", encoding="utf-8")
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--label", "l3", "--json")
    p3 = _run_cli("run", "--week", "2026-W52", "--hive-dir", str(env["coord"]), "--json")
    assert p3.returncode == 0
    out3 = json.loads(p3.stdout)
    arch3 = [r for r in out3["results"] if r.get("status") == "written"][0]["archive"]
    assert arch3["action"] == "conflict"
    assert dest.read_text(encoding="utf-8") == "旧内容不同\n"

    # --force → overwritten
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--label", "l4", "--json")
    p4 = _run_cli("run", "--week", "2026-W52", "--hive-dir", str(env["coord"]),
                  "--force", "--json")
    assert p4.returncode == 0
    out4 = json.loads(p4.stdout)
    arch4 = [r for r in out4["results"] if r.get("status") == "written"][0]["archive"]
    assert arch4["action"] == "overwritten"
    assert dest.read_text(encoding="utf-8") == content1

    # --dry-run 不写归档文件
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--label", "l5", "--json")
    p5 = _run_cli("run", "--week", "2026-W01", "--hive-dir", str(env["coord"]),
                  "--dry-run", "--json")
    assert p5.returncode == 0
    out5 = json.loads(p5.stdout)
    arch5 = out5["results"][-1]["archive"]
    assert arch5["action"] == "dry_run"
    assert not (env["reports"] / "alpha" / "2026-W01.md").exists()
    assert out5["written"] == 0


def test_run_week_python_api_reports_dir(tmp_path, monkeypatch):
    coord = tmp_path / "coord"
    _write_task(coord, "T-3101", "alpha", "done")
    reports = tmp_path / "r"
    subs = tmp_path / "subs.json"
    outbox = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(subs))
    monkeypatch.setenv("HIVE_BUSINESS_OUTBOX", str(outbox))
    bn.subscribe("alpha", "dry-run", label="api")
    out = bn.run_week("2026-W10", hive_dir=str(coord), reports_dir=str(reports))
    assert out["written"] == 1
    assert out["results"][0]["archive"]["action"] == "written"
    assert (reports / "alpha" / "2026-W10.md").is_file()


# ---------------- API ----------------
@pytest.fixture()
def api_env(env):
    d = env["reports"] / "alpha"
    d.mkdir(parents=True, exist_ok=True)
    (d / "2026-W52.md").write_text("# alpha 第52周\n", encoding="utf-8")
    (d / "2026-W51.md").write_text("# alpha 第51周\n", encoding="utf-8")
    (d / "2026-W50.md").write_text("# alpha 第50周\n", encoding="utf-8")
    (d / "not-a-week.md").write_text("ignore\n", encoding="utf-8")
    beta = env["reports"] / "beta"
    beta.mkdir(parents=True, exist_ok=True)
    (beta / "2026-W52.md").write_text("# beta 第52周\n", encoding="utf-8")
    return env


def test_history_list_order_limit_and_empty(api_env):
    srv, thread = _serve([_card(), _card("T-1402", series="beta")], api_env["coord"])
    try:
        status, body = _get(srv, "/api/business/history?series=alpha")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["schema"] == "hiveteam.business-history/v1"
        assert data["series"] == "alpha"
        assert [w["week"] for w in data["weeks"]] == ["2026-W52", "2026-W51", "2026-W50"]
        for w in data["weeks"]:
            assert set(w) == {"week", "bytes", "updated_at"}
            assert w["bytes"] > 0 and w["updated_at"]

        status, body = _get(srv, "/api/business/history?series=alpha&limit=2")
        assert status == 200
        data = json.loads(body)
        assert [w["week"] for w in data["weeks"]] == ["2026-W52", "2026-W51"]

        # 目录不存在 → 空列表 200
        status, body = _get(srv, "/api/business/history?series=ghost")
        assert status == 200
        assert json.loads(body) == {"schema": "hiveteam.business-history/v1",
                                    "series": "ghost", "weeks": []}

        status, body = _get(srv, "/api/business/history")
        assert status == 400 and json.loads(body)["error"] == "series_required"

        status, body = _get(srv, "/api/business/history?series=Bad%20Series")
        assert status == 400 and json.loads(body)["error"] == "bad_series"

        status, body = _get(srv, "/api/business/history?series=alpha&limit=0")
        assert status == 400 and json.loads(body)["error"] == "bad_limit"
    finally:
        _stop(srv, thread)


def test_history_single_week_markdown_and_errors(api_env):
    srv, thread = _serve([_card()], api_env["coord"])
    try:
        status, body, headers = _request(
            srv, "GET", "/api/business/history?series=alpha&week=2026-W52")
        assert status == 200
        assert "text/markdown" in headers.get("Content-Type", "")
        assert "charset=utf-8" in headers.get("Content-Type", "").lower()
        assert body.decode("utf-8") == "# alpha 第52周\n"

        status, body = _get(srv, "/api/business/history?series=alpha&week=2026-W01")
        assert status == 404 and json.loads(body)["error"] == "report_not_found"

        status, body = _get(srv, "/api/business/history?series=alpha&week=2026-52")
        assert status == 400 and json.loads(body)["error"] == "bad_week"

        status, body = _get(srv, "/api/business/history?series=alpha&week=../../etc/passwd")
        assert status == 400 and json.loads(body)["error"] == "bad_week"
    finally:
        _stop(srv, thread)


def test_history_share_scope(api_env):
    token_alpha = bs.mint("alpha", minutes=30)["token"]
    token_beta = bs.mint("beta", minutes=30)["token"]
    srv, thread = _serve([_card()], api_env["coord"])
    try:
        status, body = _get(srv, f"/api/business/history?series=alpha&share={token_alpha}")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["series"] == "alpha" and data["weeks"][0]["week"] == "2026-W52"

        # share 不带 series → 用 token.series
        status, body = _get(srv, f"/api/business/history?share={token_alpha}")
        assert status == 200 and json.loads(body)["series"] == "alpha"

        status, body = _get(srv,
                            f"/api/business/history?series=alpha&week=2026-W52&share={token_alpha}")
        assert status == 200 and body.decode("utf-8") == "# alpha 第52周\n"

        # 跨组 → 403 share_scope_denied
        status, body = _get(srv, f"/api/business/history?series=beta&share={token_alpha}")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"
        status, body = _get(srv, f"/api/business/history?series=alpha&share={token_beta}")
        assert status == 403 and json.loads(body)["error"] == "share_scope_denied"

        status, body = _get(srv, "/api/business/history?share=bad-token")
        assert status == 401 and json.loads(body)["error"] == "share_invalid"

        # 内部无 share 可看任意组
        status, body = _get(srv, "/api/business/history?series=beta")
        assert status == 200 and json.loads(body)["series"] == "beta"
    finally:
        _stop(srv, thread)


# ---------------- 页面静态断言 ----------------
def test_dashboard_html_has_history_block_and_share_support():
    assert 'id="bizHistoryWrap"' in HTML
    assert "历史周报" in HTML
    assert "/api/business/history" in HTML
    assert "renderBusinessHistory" in HTML
    assert "loadBusinessHistory" in HTML
    assert "loadBusinessHistory(groupName)" in HTML
    assert 'id="bizHistory"' in HTML
    fn = HTML[HTML.index("function bizHistoryUrl"):]
    fn = fn[:fn.index("function renderBusinessAudit")]
    assert "bizShareValue" in fn
    assert '"/api/business/history?series="' in fn
    assert "share=" in fn
    assert "week=" in fn