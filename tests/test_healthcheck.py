"""T-0869 验收：看板数据面新鲜度判据（离线三态）。

全部离线：只读 tests/fixtures 下四份小 json，时钟用 `--now` 固定，因此
Windows / Linux / FreeBSD 结果一致，不需要 ECS、不需要网络、不写任何文件。

    python -m pytest -q tests/test_healthcheck.py

覆盖点：
  * ok / warn / critical 三态与阈值边界
  * 坏输入（文件不存在、坏 JSON、空列表）必须 critical，绝不许给 ok
  * summary 模式（meta.data_age_s 优先）与 quiet 模式（只留退出码）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import healthcheck as hc  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
FRESH = str(FIX / "status_fresh.json")
STALE = str(FIX / "status_stale.json")
EMPTY = str(FIX / "status_empty.json")
BROKEN = str(FIX / "status_broken.json")


def run(capsys, *argv):
    code = hc.main(list(argv))
    out = capsys.readouterr().out.strip()
    payload = json.loads(out) if out else None
    return code, payload, out


def test_ok_五分钟后仍为_ok(capsys):
    code, payload, _ = run(capsys, "--status-file", FRESH, "--now", "2026-12-14T00:05:00+00:00", "--json")
    assert code == 0
    assert payload["level"] == "ok"
    assert payload["data_age_s"] == pytest.approx(300.0)
    assert payload["cards_total"] == 3
    assert payload["cards_ready"] == 1
    assert payload["source"] == "status:generated_at"


def test_warn_十五分钟后降为_warn(capsys):
    code, payload, _ = run(capsys, "--status-file", FRESH, "--now", "2026-12-14T00:15:00+00:00", "--json")
    assert code == 1
    assert payload["level"] == "warn"
    assert any("warn" in r for r in payload["reasons"])


def test_critical_超过三十分钟(capsys):
    code, payload, _ = run(capsys, "--status-file", FRESH, "--now", "2026-12-14T01:00:00+00:00", "--json")
    assert code == 2
    assert payload["level"] == "critical"


def test_hours_覆盖阈值(capsys):
    code, payload, _ = run(
        capsys, "--status-file", FRESH, "--now", "2026-12-14T01:00:00+00:00",
        "--warn-hours", "1", "--critical-hours", "2", "--json",
    )
    assert code == 1, payload
    assert payload["level"] == "warn"


def test_陈旧_fixture_永远是_critical(capsys):
    code, payload, _ = run(capsys, "--status-file", STALE, "--json")
    assert code == 2
    assert payload["level"] == "critical"
    assert payload["data_age_s"] > 1800


def test_文件不存在必须_critical(capsys):
    code, payload, _ = run(capsys, "--status-file", str(FIX / "no_such_file.json"), "--json")
    assert code == 2
    assert payload["level"] == "critical"
    assert any("不存在" in r for r in payload["reasons"])


def test_坏_json必须_critical(capsys):
    code, payload, _ = run(capsys, "--status-file", BROKEN, "--json")
    assert code == 2
    assert payload["level"] == "critical"


def test_空列表必须_critical(capsys):
    code, payload, _ = run(capsys, "--status-file", EMPTY, "--json")
    assert code == 2
    assert payload["level"] == "critical"


def test_什么都不给必须_critical(capsys):
    code, payload, _ = run(capsys, "--json")
    assert code == 2
    assert payload["level"] == "critical"


def test_quiet_只留退出码(capsys):
    code = hc.main(["--status-file", STALE, "--quiet"])
    out = capsys.readouterr().out
    assert code == 2
    assert out.strip() == ""


def test_summary_模式优先用_data_age_s(capsys, tmp_path):
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps({
        "meta": {"data_age_s": 200},
        "counts": {"total": 324, "ready": 17},
    }), encoding="utf-8")
    code, payload, _ = run(capsys, "--status-file", STALE, "--summary", str(summary), "--json")
    assert code == 0
    assert payload["level"] == "ok"
    assert payload["source"] == "summary:meta.data_age_s"
    assert payload["cards_total"] == 324
    assert payload["cards_ready"] == 17


def test_summary_超阈值仍要红(capsys, tmp_path):
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps({"meta": {"data_age_s": 3600}, "counts": {"total": 324}}), encoding="utf-8")
    code, payload, _ = run(capsys, "--summary", str(summary), "--json")
    assert code == 2
    assert payload["level"] == "critical"


def test_命令行入口可独立跑():
    """卡面判据命令必须真能跑（不是只有 pytest 能过）。"""
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "healthcheck.py"), "--status-file", STALE, "--json"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["level"] == "critical"
