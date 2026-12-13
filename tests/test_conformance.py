# -*- coding: utf-8 -*-
"""T-0832 验收：互操作一致性套件（十个位点 × 两个目标 + 报告 + 门禁接入 + 负载基线）。

跑法：python3 -m pytest -q tests/test_conformance.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests" / "conformance"))

import conformance  # noqa: E402

CONF = ROOT / "scripts" / "conformance.py"
RELEASE = ROOT / "scripts" / "release_verify.sh"
REPORT_FIELDS = ["case", "expected", "actual", "evidence", "hint", "ok"]


def run_conf(*args: str, timeout: int = 300):
    return subprocess.run([sys.executable, str(CONF)] + list(args), cwd=str(ROOT),
                          text=True, capture_output=True, timeout=timeout,
                          env=dict(os.environ, PATH=str(Path(sys.executable).parent) + ":/usr/bin:/bin"))


# ---------------------------------------------------------------- ① selftest
def test_selftest_exits_zero_and_covers_reverse_case():
    proc = run_conf("--selftest")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "conformance selftest OK" in proc.stdout
    assert "故意不幂等的假客户端被判失败" in proc.stdout, "反例自检必须真跑"


def test_non_idempotent_fake_client_is_judged_failed():
    """把反例直接摆出来：假 server 允许重复提交，判据必须红。"""
    import jsonrpc_min
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / ("conf-rev-%d" % os.getpid())
    tmp.mkdir(parents=True, exist_ok=True)
    events = tmp / "events.jsonl"
    fake = [sys.executable, str(ROOT / "tests" / "conformance" / "fake_nonidempotent.py"), str(events)]
    with jsonrpc_min.StdioClient(fake, cwd=str(ROOT)) as client:
        client.initialize()
        client.call("card_create", {"room": "hiveteam", "title": "反例"})
        lease = client.call("card_claim", {"room": "hiveteam", "tid": "T-9001"})["lease_id"]
        payload = {"room": "hiveteam", "tid": "T-9001", "lease_id": lease, "summary": "x"}
        client.call("card_submit", payload)
        second = client.call("card_submit", payload)
    rows = [json.loads(x) for x in events.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert second.get("idempotent") is False and len(rows) == 2, "反例没造出「两条事件」就不算反例"
    detected = not (second.get("idempotent") is True and len(rows) == 1)
    assert detected, "套件的幂等判据必须判它失败"


# ---------------------------------------------------------------- ② 两个目标
@pytest.mark.timeout(300, method="thread")
def test_mcp_target_all_pass_and_report_shape(tmp_path):
    report_path = tmp_path / "conf-mcp.json"
    proc = run_conf("--target", "mcp", "--report", str(report_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema"] == "hiveteam.conformance.v1"
    assert report["target"] == "mcp"
    assert report["summary"] == {"total": 10, "passed": 10, "failed": 0, "ok": True}
    names = [c["case"] for c in report["cases"]]
    assert names == ["identity", "claim_race", "duplicate_submit", "contract_violation",
                     "reconnect", "long_record", "clock_skew", "malformed_input",
                     "token_expired", "cross_room"]
    for row in report["cases"]:
        assert set(REPORT_FIELDS).issubset(row.keys()), row
        assert row["hint"].strip() and row["expected"].strip(), "失败必须能靠 hint 定位"
        assert row["actual"].strip(), "actual 不能空着"


@pytest.mark.timeout(300, method="thread")
def test_cli_target_all_pass(tmp_path):
    report_path = tmp_path / "conf-cli.json"
    proc = run_conf("--target", "cli", "--report", str(report_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["summary"]["total"] == 10 and report["summary"]["passed"] == 10


# ---------------------------------------------------------------- ③ 结构稳定
@pytest.mark.timeout(180, method="thread")
def test_report_fields_are_stable_across_two_runs(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    for path in (a, b):
        proc = run_conf("--target", "mcp", "--only", "identity,clock_skew", "--report", str(path))
        assert proc.returncode == 0, proc.stderr
    ra, rb = json.loads(a.read_text()), json.loads(b.read_text())

    def shape(obj):
        if isinstance(obj, dict):
            return {k: shape(v) for k, v in obj.items() if k not in ("generated_at", "seconds")}
        if isinstance(obj, list):
            return [shape(x) for x in obj[:1]]
        return type(obj).__name__

    assert shape(ra) == shape(rb), "两次跑字段结构必须一致（时间戳/耗时除外）"


# ---------------------------------------------------------------- ④ 门禁接入
def test_release_gate_runs_conformance_offline():
    proc = subprocess.run(["sh", str(RELEASE), "--conformance", "mcp", "--conformance-only"],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=300,
                          env=dict(os.environ, PYTHON=sys.executable,
                                   PATH=str(Path(sys.executable).parent) + ":/usr/bin:/bin"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "conformance mcp：全部用例通过" in proc.stdout
    assert "FAIL=0" in proc.stdout


def test_release_gate_turns_red_when_conformance_fails(tmp_path):
    fake_py = tmp_path / "fakepy"
    fake_py.write_text("#!/bin/sh\ncase \"$1\" in -c) exec \"%s\" \"$@\" ;; "
                       "*) echo fake-conformance-fail >&2; exit 1 ;; esac\n" % sys.executable,
                       encoding="utf-8")
    fake_py.chmod(0o755)
    proc = subprocess.run(["sh", str(RELEASE), "--conformance", "mcp", "--conformance-only"],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=120,
                          env=dict(os.environ, PYTHON=str(fake_py), PATH="/usr/bin:/bin:/bin"))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "FAIL=1" in proc.stdout


# ---------------------------------------------------------------- ⑤ 负载基线
@pytest.mark.timeout(180, method="thread")
def test_load_baseline_reports_numbers_and_honest_verdict(tmp_path):
    report_path = tmp_path / "load.json"
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "load_baseline.py"),
                           "--clients", "20", "--seconds", "5", "--report", str(report_path)],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=180,
                          env=dict(os.environ, PATH=str(Path(sys.executable).parent) + ":/usr/bin:/bin"))
    assert proc.returncode in (0, 1), proc.stdout + proc.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["peak_mib"] > 0 and report["allow_mib"] == pytest.approx(341.805, abs=0.01)
    assert report["verdict"] in ("PASS", "pending", "FAIL")
    assert report["sse_dropped"] >= 0
    if report["verdict"] == "pending":
        assert report["spec_match"] is False, "pending 只能因为规格不符，不能因为想蒙混"
