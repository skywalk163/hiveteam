# -*- coding: utf-8 -*-
"""T-0899 验收：每日任务流水线（fetch_jobs.py）。

判据盯三件事：字段没被"补"、失败不写文件、夹具能空跑。
所有与"今天"相关的判断都固定 now=2026-12-15，避免跨天抖动。

跑法：python -m pytest -q tests/test_g6_jobs.py
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "examples" / "g6-jobs" / "fetch_jobs.py"
FIXTURE = ROOT / "examples" / "g6-jobs" / "fixture-sample.json"
NOW = dt.date(2026, 12, 15)


def load_module():
    spec = importlib.util.spec_from_file_location("fetch_jobs_under_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


fj = load_module()


def test_fixture_has_enough_real_shaped_jobs():
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    jobs = data["jobs"]
    assert len(jobs) >= 8
    for j in jobs:
        assert set(j) >= {"id", "title", "org", "url", "deadline"}
        assert j["url"].startswith("https://")
    assert any(j["deadline"] is None for j in jobs), "夹具必须包含一条缺截止的"
    assert any(j["deadline"] and j["deadline"] < NOW.isoformat() for j in jobs), "夹具必须包含一条已过期的"


def test_normalize_counts_and_statuses():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))["jobs"]
    jobs, dropped = fj.normalize(raw, now=NOW)
    assert dropped == 0
    st = fj.stats_of(jobs)
    assert st["total"] == len(raw)
    assert st["missing_deadline"] == 1
    assert st["expired"] == 2
    assert st["due_soon"] == 1
    assert st["open"] == st["total"] - st["expired"] - st["due_soon"] - st["missing_deadline"]


def test_missing_deadline_stays_null():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))["jobs"]
    jobs, _ = fj.normalize(raw, now=NOW)
    missing = [j for j in jobs if j["deadline"] is None]
    assert len(missing) == 1
    assert missing[0]["status"] == "unknown"


def test_sorting_puts_unknown_last():
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))["jobs"]
    jobs, _ = fj.normalize(raw, now=NOW)
    dated = [j["deadline"] for j in jobs if j["deadline"]]
    assert dated == sorted(dated)
    assert jobs[-1]["deadline"] is None


def test_bad_entries_are_dropped_not_repaired():
    raw = [
        {"id": "a", "title": "ok", "org": "o", "url": "https://example.org/a", "deadline": "2026-12-20"},
        {"id": "", "title": "no id", "org": "o", "url": "https://example.org/b", "deadline": "2026-12-20"},
        {"id": "c", "title": "", "org": "o", "url": "https://example.org/c", "deadline": "2026-12-20"},
        {"id": "d", "title": "bad url", "org": "o", "url": "ftp://example.org/d", "deadline": "2026-12-20"},
        {"id": "a", "title": "dup", "org": "o", "url": "https://example.org/dup", "deadline": "2026-12-21"},
        "not-a-dict",
    ]
    jobs, dropped = fj.normalize(raw, now=NOW)
    assert [j["id"] for j in jobs] == ["a"]
    assert dropped == 5


def test_status_boundaries():
    near = (NOW + dt.timedelta(days=7)).isoformat()
    far = (NOW + dt.timedelta(days=8)).isoformat()
    jobs, _ = fj.normalize([
        {"id": "n", "title": "t", "org": "o", "url": "https://example.org/n", "deadline": near},
        {"id": "f", "title": "t", "org": "o", "url": "https://example.org/f", "deadline": far},
        {"id": "x", "title": "t", "org": "o", "url": "https://example.org/x", "deadline": NOW.isoformat()},
    ], now=NOW)
    by_id = {j["id"]: j["status"] for j in jobs}
    assert by_id["n"] == "due_soon"
    assert by_id["f"] == "open"
    assert by_id["x"] == "due_soon"  # 当天到期：还没下班，算"快到期"，不算已过期


def test_cli_writes_canonical_json(tmp_path):
    out = tmp_path / "jobs.json"
    assert fj.run(["--out", str(out), "--now", "2026-12-15"], out_path=out) == 0
    text = out.read_text(encoding="utf-8")
    payload = json.loads(text)
    assert list(payload) == ["generated_at", "jobs", "source", "stats"]
    assert payload["source"].startswith("fixture:")
    assert payload["jobs"][-1]["deadline"] is None
    assert text.endswith("\n")
    assert not list(tmp_path.glob(".jobs-*.tmp"))


def test_dry_run_writes_nothing(tmp_path, capsys):
    out = tmp_path / "jobs.json"
    assert fj.run(["--out", str(out), "--dry-run"], out_path=out) == 0
    assert not out.exists()
    assert "dry-run" in capsys.readouterr().out


def test_limit(tmp_path):
    out = tmp_path / "jobs.json"
    assert fj.run(["--out", str(out), "--limit", "3"], out_path=out) == 0
    assert len(json.loads(out.read_text(encoding="utf-8"))["jobs"]) == 3


def test_log_is_short(tmp_path, capsys):
    out = tmp_path / "jobs.json"
    fj.run(["--out", str(out)], out_path=out)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert 0 < len(lines) <= fj.MAX_LOG_LINES


def test_unreachable_source_exits_3_and_writes_nothing(tmp_path):
    out = tmp_path / "jobs.json"
    code = fj.run(["--url", "http://127.0.0.1:9/jobs.json", "--out", str(out)], out_path=out)
    assert code == 3
    assert not out.exists()


def test_empty_source_is_refused(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text('{"jobs": []}', encoding="utf-8")
    out = tmp_path / "jobs.json"
    code = fj.run(["--fixture", str(empty), "--out", str(out)], out_path=out)
    assert code == 3
    assert not out.exists()


@pytest.mark.parametrize("argv", [["--now", "2026-13-40"], ["--limit", "-1"]])
def test_bad_args_exit_2(tmp_path, argv):
    out = tmp_path / "jobs.json"
    assert fj.run(["--out", str(out), *argv], out_path=out) == 2
    assert not out.exists()


def test_second_run_overwrites_atomically(tmp_path):
    out = tmp_path / "jobs.json"
    assert fj.run(["--out", str(out), "--limit", "2"], out_path=out) == 0
    assert fj.run(["--out", str(out)], out_path=out) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["stats"]["total"] >= 8