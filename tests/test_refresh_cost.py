"""T-0872 验收：refresh.log 成本取数（失败轮必须进分母）。

    python -m pytest -q tests/test_refresh_cost.py

覆盖点：
  * 正常日志的轮次/间隔/字节统计
  * `[warn] status 生成失败` 算失败轮，`[warn] git fetch 失败` 只算部分失败（不双计一轮）
  * `--max-gap` 与 `--max-ratio` 两门禁都有牙
  * 空日志 / 文件缺失 → 退 2，不许判 ok
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import refresh_cost as cost  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
OK_LOG = str(FIX / "refresh_ok.log")
SLOW_LOG = str(FIX / "refresh_slow.log")


def run(capsys, *argv):
    code = cost.main(list(argv))
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out else None)


def test_ok_log_statistics(capsys):
    code, info = run(capsys, "--log", OK_LOG, "--json")
    assert code == 0
    assert info["rounds"] == 30
    assert info["ok"] == 25
    assert info["skip"] == 3
    assert info["warn_fatal"] == 2
    assert info["warn_partial"] == 1
    assert info["skip_fetch"] == 2
    assert info["fail_ratio"] == 0.0667      # 2/30，分母是全部轮次
    assert info["median_gap_s"] == 300.0
    assert info["bytes_max"] == 1849000


def test_slow_log_trips_gap_gate(capsys):
    code, info = run(capsys, "--log", SLOW_LOG, "--max-gap", "300", "--json")
    assert code == 1
    assert info["verdict"] == "red"
    assert info["median_gap_s"] == 1800.0
    assert any("中位间隔" in r for r in info["reasons"])


def test_fail_ratio_gate(capsys, tmp_path):
    log = tmp_path / "bad.log"
    lines = []
    for i in range(10):
        lines.append("[ok] 2026-12-14T00:%02d:00+00:00 快照已更新 1845000 bytes" % i)
    for i in range(10, 13):
        lines.append("[warn] 2026-12-14T00:%02d:00+00:00 status 生成失败" % i)
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    code, info = run(capsys, "--log", str(log), "--max-ratio", "0.1", "--json")
    assert code == 1
    assert info["rounds"] == 13
    assert info["fail_ratio"] > 0.1


def test_empty_log_is_unusable(capsys, tmp_path):
    log = tmp_path / "empty.log"
    log.write_text("\n", encoding="utf-8")
    code, info = run(capsys, "--log", str(log), "--json")
    assert code == 2
    assert info["verdict"] == "unusable"


def test_missing_log(capsys):
    code, info = run(capsys, "--log", str(FIX / "nope.log"), "--json")
    assert code == 2
    assert "error" in info


def test_garbage_lines_do_not_crash(capsys, tmp_path):
    log = tmp_path / "mixed.log"
    log.write_text(
        "random garbage\n[ok] 2026-12-14T00:00:00+00:00 快照已更新 1845000 bytes\n"
        "[ok] 2026-12-14T00:05:00+00:00 快照已更新 1845000 bytes\n", encoding="utf-8")
    code, info = run(capsys, "--log", str(log), "--json")
    assert code == 0
    assert info["rounds"] == 2
