# -*- coding: utf-8 -*-
"""T-1406 验收：post_release_verify 增加 /api/business 与 ?view=business 检查 + 上线清单。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "post_release_verify.py"
DOC = ROOT / "docs" / "业务视图-上线清单.md"
sys.path.insert(0, str(ROOT / "scripts"))

import post_release_verify as prv  # noqa: E402

COMMIT = "a1b2c3d4e5f6"
TID = "T-0890"


def _run(base: str, extra=()) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(SCRIPT), "--base", base,
           "--expect-commit", COMMIT, "--tid", TID, *extra]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=180)


def test_checks_all_green_with_business_endpoints(tmp_path):
    report = tmp_path / "report.json"
    state = prv.StubState(commit=COMMIT, tid=TID)
    with prv.start_stub(state) as base:
        proc = _run(base, extra=["--json", str(report)])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is True
    names = [c["name"] for c in data["checks"]]
    assert "business_api" in names and "business_page" in names
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["business_api"]["ok"] is True
    assert by_name["business_page"]["ok"] is True
    assert "groups=" in by_name["business_api"]["detail"]
    assert "businessApp" in by_name["business_page"]["detail"] or "业务视图" in by_name["business_page"]["detail"]


def test_missing_business_api_turns_red(tmp_path):
    report = tmp_path / "r.json"
    state = prv.StubState(commit=COMMIT, tid=TID, business_api=False)
    with prv.start_stub(state) as base:
        proc = _run(base, extra=["--json", str(report)])
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is False
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["business_api"]["ok"] is False
    assert by_name["business_page"]["ok"] is True


def test_business_page_missing_marker_turns_red(tmp_path):
    report = tmp_path / "r.json"
    state = prv.StubState(commit=COMMIT, tid=TID, business_page=False)
    with prv.start_stub(state) as base:
        proc = _run(base, extra=["--json", str(report)])
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is False
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["business_page"]["ok"] is False
    assert "businessApp" in by_name["business_page"]["detail"]
    assert "bizQValidating" in by_name["business_page"]["detail"]


def test_check_functions_direct_fail_reasons():
    state = prv.StubState(commit=COMMIT, tid=TID, business_api=False, business_page=False)
    with prv.start_stub(state) as base:
        api_check = prv.check_business_api(base)
        page_check = prv.check_business_page(base)
    assert api_check["name"] == "business_api" and api_check["ok"] is False
    assert "404" in api_check["detail"]
    assert page_check["name"] == "business_page" and page_check["ok"] is False
    assert "缺少标识" in page_check["detail"]


def test_selftest_passes_with_business_stub():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout


def test_release_checklist_doc_covers_pre_deploy_verify_rollback():
    assert DOC.is_file(), "缺少业务视图上线清单"
    text = DOC.read_text(encoding="utf-8")
    for token in ("fde_check.py --strict", "deploy/incremental.sh --dry-run",
                  "deploy/incremental.sh --apply", "post_release_verify.py",
                  "--expect-commit", "?view=business&series=",
                  "HIVE_BUSINESS_SHARE_SECRET", "回滚", "revoke"):
        assert token in text, f"上线清单缺少：{token}"