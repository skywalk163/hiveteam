"""G5 门禁（`scripts/g5_gate.py`）的三态与退出码。

规矩：**SKIP 不计 PASS、超时记 FAIL、任一 FAIL → 退出码 2**。这三条是本卡的全部价值，
所以用例围着它们写，不围着「能跑」写。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import g5_gate as gate  # noqa: E402


def _ok_funnel(days=2):
    return json.dumps({"cards": 10, "in_window": 8, "rows": [
        {"date": f"2026-12-0{i+1}", "ready": 3, "assigned": 2, "submitted": 1, "done": 1}
        for i in range(days)
    ]})


def _ok_forge():
    return json.dumps({"mode": "dry-run", "candidates": 4, "written": [
        {"key": "script:a", "title": "补测试：scripts/a.py", "draft": "forge-aaaa.md"},
        {"key": "script:b", "title": "补测试：scripts/b.py", "draft": "forge-bbbb.md"},
    ]})


def _ok_doctor():
    return json.dumps({"verdict": "ok", "checks": [
        {"name": f"c{i}", "status": "OK"} for i in range(7)
    ]})


def _ok_retention():
    return json.dumps({"verdict": "PARTIAL", "reason": "1 人未够格"})


def _ok_pytest():
    return "6 passed, 3 deselected in 1.20s\n"


def make_runner(overrides=None):
    """按命令里的**脚本路径**分派假输出；overrides 可改某段的 (rc, out, err, secs, timeout)。

    注意不能用「子串命中」：⑥ 回归段的参数里含 `tests/test_funnel_ledger.py`，
    一子串匹配就会把 ① 的假输出喂给 ⑥（这个坑真踩过）。
    """
    table = {
        "/scripts/funnel_ledger.py": (0, _ok_funnel(), "", 0.3, False),
        "/scripts/card_forge.py": (0, _ok_forge(), "", 0.2, False),
        "/cli/join.py": (0, _ok_doctor(), "", 0.4, False),
        "/scripts/retention_check.py": (0, _ok_retention(), "", 0.2, False),
        "tests/test_cluster.py": (0, "6 passed, 106 deselected\n", "", 0.9, False),
        "-m pytest": (0, _ok_pytest(), "", 1.0, False),
    }
    if overrides:
        table.update(overrides)

    def runner(cmd, cwd, timeout):
        norm = [str(c).replace("\\", "/") for c in cmd]
        joined = " ".join(norm)
        for key, value in table.items():
            if key == "-m pytest":
                continue
            if any(p.endswith(key) for p in norm):
                return value
        if "-m" in norm and "pytest" in norm:
            return table["-m pytest"]
        return 1, "", "unknown cmd", 0.0, False

    return runner


@pytest.fixture()
def env(tmp_path):
    hive = tmp_path / "hive"
    (hive / "tasks").mkdir(parents=True)
    return gate.Env(
        repo=tmp_path,
        hive_repo=hive,
        tasks=hive / "tasks",
        evidence_dir=tmp_path / "evidence",
    )


def test_all_pass_exit_zero(env):
    report = gate.run_gate(env, runner=make_runner())
    assert report["verdict"] == gate.PASS
    assert report["exit_code"] == 0
    assert report["counts"] == {"pass": 6, "fail": 0, "skip": 0}
    assert report["skipped"] == []
    assert [s["key"] for s in report["segments"]] == [
        "funnel", "forge", "doctor", "retention", "shadow", "regression"]


def test_skip_is_not_pass(env):
    """④ 留存在无名册时如实 SKIP：整体仍 0，但 skip 计数与 skipped 列表必须出现。"""
    runner = make_runner({"/scripts/retention_check.py": (
        3, json.dumps({"verdict": "SKIP", "reason": "没给 --roster"}), "", 0.2, False)})
    report = gate.run_gate(env, runner=runner)
    assert report["verdict"] == gate.PASS
    assert report["exit_code"] == 0
    assert report["counts"] == {"pass": 5, "fail": 0, "skip": 1}
    assert report["skipped"] == ["retention"]
    seg = [s for s in report["segments"] if s["key"] == "retention"][0]
    assert "roster" in seg["note"]


def test_one_fail_gives_exit_two(env):
    runner = make_runner({"/scripts/funnel_ledger.py": (1, "", "boom", 0.1, False)})
    report = gate.run_gate(env, runner=runner)
    assert report["verdict"] == gate.FAIL
    assert report["exit_code"] == 2
    assert report["counts"]["fail"] == 1


def test_timeout_counts_as_fail(env):
    runner = make_runner({"/scripts/card_forge.py": (None, "", "", 240.0, True)})
    report = gate.run_gate(env, runner=runner)
    assert report["verdict"] == gate.FAIL
    seg = [s for s in report["segments"] if s["key"] == "forge"][0]
    assert seg["status"] == gate.FAIL
    assert "超时" in seg["note"]


def test_missing_hive_repo_skips_shadow(env):
    env.hive_repo = None
    report = gate.run_gate(env, runner=make_runner())
    assert report["skipped"] == ["shadow"]
    assert report["exit_code"] == 0
    seg = [s for s in report["segments"] if s["key"] == "shadow"][0]
    assert seg["cmd"] == [] and "--hive-repo" in seg["note"]


def test_cmd_not_runnable_is_skip(env):
    runner = make_runner({"/cli/join.py": (None, "", "no such file", 0.0, False)})
    report = gate.run_gate(env, runner=runner)
    assert report["skipped"] == ["doctor"]
    assert report["exit_code"] == 0


def test_only_runs_selected_segments(env):
    report = gate.run_gate(env, only=["funnel", "doctor"], runner=make_runner())
    assert [s["key"] for s in report["segments"]] == ["funnel", "doctor"]
    assert report["exit_code"] == 0


@pytest.mark.parametrize("bad, reason", [
    (json.dumps({"verdict": "ok", "checks": [{"name": "c"}] * 6}), "7 条"),
    (json.dumps({"verdict": "weird", "checks": [{"name": "c"}] * 7}), "verdict 不明"),
    ("not json", "不是 JSON"),
])
def test_doctor_shape_is_enforced(env, bad, reason):
    runner = make_runner({"/cli/join.py": (0, bad, "", 0.2, False)})
    report = gate.run_gate(env, only=["doctor"], runner=runner)
    assert report["exit_code"] == 2
    assert reason in report["segments"][0]["note"]


@pytest.mark.parametrize("bad, reason", [
    (json.dumps({"rows": []}), "日表为空"),
    (json.dumps({"rows": [{"date": "2026-12-01", "ready": 1}]}), "缺字段"),
])
def test_funnel_shape_is_enforced(env, bad, reason):
    runner = make_runner({"/scripts/funnel_ledger.py": (0, bad, "", 0.2, False)})
    report = gate.run_gate(env, only=["funnel"], runner=runner)
    assert report["exit_code"] == 2
    assert reason in report["segments"][0]["note"]


def test_forge_zero_candidates_is_fail(env):
    bad = json.dumps({"candidates": 0, "written": []})
    report = gate.run_gate(env, only=["forge"],
                           runner=make_runner({"/scripts/card_forge.py": (0, bad, "", 0.2, False)}))
    assert report["exit_code"] == 2
    assert "0 个候选" in report["segments"][0]["note"]


def test_forge_accepts_count_only_payload(env):
    """老形态只给计数：也必须能判，而不是白跑一遍。"""
    report = gate.run_gate(env, only=["forge"],
                           runner=make_runner({"/scripts/card_forge.py": (
                               0, json.dumps({"candidates": 3, "written": 2}), "", 0.2, False)}))
    assert report["exit_code"] == 0
    assert "落盘 2 份" in report["segments"][0]["note"]


def test_known_red_is_skip_not_pass(env):
    """⑥ 只剩预存环境红：判 SKIP（说清哪条），不当 PASS 也不当 FAIL。"""
    out = ("FAILED tests/test_cli_join.py::test_selftest_exits_zero - AssertionError: 结...\n"
           "1 failed, 142 passed, 10 skipped in 34.65s\n")
    report = gate.run_gate(env, only=["regression"],
                           runner=make_runner({"-m pytest": (1, out, "", 34.0, False)}))
    assert report["exit_code"] == 0
    seg = report["segments"][0]
    assert seg["status"] == gate.SKIP
    assert "预存环境红" in seg["note"]


def test_new_red_is_fail(env):
    """⑥ 出现不在预存清单里的红：必须 FAIL，不能拿「有预存红」当挡箭牌。"""
    out = ("FAILED tests/test_cli_join.py::test_selftest_exits_zero - x\n"
           "FAILED tests/test_dashboard_api.py::test_counts_group_by_state - y\n")
    report = gate.run_gate(env, only=["regression"],
                           runner=make_runner({"-m pytest": (1, out, "", 5.0, False)}))
    assert report["exit_code"] == 2
    assert "test_counts_group_by_state" in report["segments"][0]["note"]


def test_evidence_written_per_segment(env):
    report = gate.run_gate(env, only=["funnel"], runner=make_runner())
    path = Path(report["segments"][0]["evidence"])
    assert path.is_file()
    assert "funnel_ledger.py" in path.read_text(encoding="utf-8")


def test_report_is_json_serializable(env):
    report = gate.run_gate(env, runner=make_runner())
    blob = json.dumps(report, ensure_ascii=False)
    assert '"verdict"' in blob


def test_table_marks_skip_separately(env):
    runner = make_runner({"/scripts/retention_check.py": (
        3, json.dumps({"verdict": "SKIP", "reason": "无 roster"}), "", 0.2, False)})
    table = gate.render_table(gate.run_gate(env, runner=runner))
    assert "SKIP 不计 PASS" in table
    assert "retention" in table
    assert "④ 留存可判" in table


def test_main_rejects_non_hiveteam_repo(tmp_path):
    assert gate.main(["--repo", str(tmp_path)]) == gate.EXIT_CRASH


def test_main_json_exit_semantics(env, monkeypatch):
    monkeypatch.setattr(gate, "run_gate", lambda *a, **k: {
        "generated_at": "x", "verdict": gate.FAIL, "exit_code": 2, "total_s": 1.0,
        "counts": {"pass": 5, "fail": 1, "skip": 0}, "skipped": [], "segments": []})
    (env.repo / "scripts").mkdir(parents=True, exist_ok=True)
    (env.repo / "scripts" / "funnel_ledger.py").write_text("", encoding="utf-8")
    assert gate.main(["--repo", str(env.repo)]) == 2