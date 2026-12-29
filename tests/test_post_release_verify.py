# -*- coding: utf-8 -*-
"""T-1022 验收：发布后核验自动化（版本戳 7 项 + 数据新鲜度）。

全部离线：`127.0.0.1:0` 起真实 HTTP stub，CLI 以子进程方式跑（和线上同一条命令），
覆盖「该绿的绿、该红的红」以及报告字段。

跑法：python3 -m pytest -q tests/test_post_release_verify.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "post_release_verify.py"
sys.path.insert(0, str(ROOT / "scripts"))

import post_release_verify as prv  # noqa: E402

COMMIT = "a1b2c3d4e5f6"
TID = "T-0890"


def _run(base: str, expect: str = COMMIT, extra=()) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), "--base", base,
           "--expect-commit", expect, "--tid", TID, *extra]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def test_selftest_passes():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=240)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout


def test_green_and_json_report(tmp_path):
    report = tmp_path / "report.json"
    state = prv.StubState(commit=COMMIT, tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base, extra=["--json", str(report)])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["schema"] == prv.SCHEMA
    assert data["ok"] is True
    assert data["expected_commit"] == COMMIT
    assert data["generated_at"]
    assert data["age_s"] is not None and data["age_s"] < 3600
    assert data["data_level"] == "ok"
    names = [c["name"] for c in data["checks"]]
    assert names == ["release_verify", "freshness", "business_api", "business_page",
                    "business_diff", "business_metrics", "business_health",
                    "business_openapi", "business_audit_chain"]
    assert all(c["ok"] for c in data["checks"])


def test_commit_mismatch_turns_red():
    state = prv.StubState(commit=COMMIT, version_commit="ffffffffffff", tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "FAIL" in proc.stdout


def test_unknown_stamp_never_green():
    state = prv.StubState(commit="unknown", version_commit="unknown", tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base)
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_stale_data_turns_red():
    state = prv.StubState(commit=COMMIT, gen_offset_s=7200, level="critical", tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "数据过期" in proc.stdout or "critical" in proc.stdout


def test_fresh_time_but_critical_level_turns_red():
    state = prv.StubState(commit=COMMIT, gen_offset_s=30, level="critical", tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "critical" in proc.stdout


def test_missing_generated_at_never_green():
    state = prv.StubState(commit=COMMIT, generated_at="", tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base)
    assert proc.returncode == 1, proc.stdout + proc.stderr


def test_max_age_boundary():
    # 阈值 60 分钟：3500s 内算新鲜，3700s 外算过期
    fresh = prv.StubState(commit=COMMIT, gen_offset_s=3500, tid=TID)
    with prv.start_stub(fresh) as base:
        _check, info = prv.check_freshness(base, 60)
    assert info["age_s"] < 3600

    stale = prv.StubState(commit=COMMIT, gen_offset_s=3700, tid=TID)
    with prv.start_stub(stale) as base:
        check, info = prv.check_freshness(base, 60)
    assert check["ok"] is False
    assert info["age_s"] > 3600


def test_summary_unreachable_turns_red():
    state = prv.StubState(commit=COMMIT, tid=TID)
    with prv.start_stub(state) as base:
        # 换个不存在的 tid 不影响 summary；直接断掉服务模拟不可达
        pass
    check, info = prv.check_freshness(base, 60)
    assert check["ok"] is False
    assert info["generated_at"] == ""


def test_usage_error_exit_code():
    proc = subprocess.run([sys.executable, str(SCRIPT)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2

def test_incremental_files_includes_build_info():
    """T-1024 回归：FILES 漏 web/build-info.json 会让 /api/version 恒 unknown。"""
    import re
    script = (ROOT / "deploy" / "incremental.sh").read_text(encoding="utf-8")
    m = re.search(r"^FILES=\((.*?)\)", script, re.S | re.M)
    assert m, "deploy/incremental.sh 缺 FILES 定义"
    files = m.group(1).split()
    assert "web/build-info.json" in files, "FILES 漏了 web/build-info.json"
    # src_path / targets_for 也要有对应分支，两头缺一不可
    assert re.search(r"web/build-info\.json\)", script), "缺 src_path/targets_for 分支"
