# -*- coding: utf-8 -*-
"""T-1431 验收：试测反馈汇总报告 scripts/business_trial_report.py。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "business_trial_report.py"
sys.path.insert(0, str(ROOT / "scripts"))

import business_trial_report as rpt  # noqa: E402

SCHEMA = "hiveteam.business-view-trial/v1"


def _write(path: Path, data) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _trial(role="业务负责人", group="alpha", q1="yes", q2="yes", q3="no",
           seconds=30, note="", date="2026-12-20"):
    return {"role": role, "group": group, "q1": q1, "q2": q2, "q3": q3,
            "seconds": seconds, "note": note, "date": date}


def test_missing_file_empty_state(tmp_path):
    missing = tmp_path / "nope.json"
    report = rpt.build_report(missing)
    assert report["schema"] == "hiveteam.business-trial-report/v1"
    assert report["total"] == 0
    assert report["q1"] is None and report["q2"] is None and report["q3"] is None
    assert report["avg_seconds"] is None
    assert report["by_group"] == {} and report["by_role"] == {}
    assert report["recent"] == []
    md = rpt.render_markdown(report)
    assert "暂无试测记录" in md
    assert "—（暂无数据）" in md
    assert "%" not in md


def test_empty_trials_file(tmp_path):
    ledger = _write(tmp_path / "ledger.json", {"schema": SCHEMA, "trials": []})
    report = rpt.build_report(ledger)
    assert report["total"] == 0
    assert report["avg_seconds"] is None
    md = rpt.render_markdown(report)
    assert "暂无试测记录" in md and "总试测次数：0" in md


def test_rates_average_distribution_and_recent(tmp_path):
    trials = [
        _trial(role="老板", group="alpha", q1="yes", q2="yes", q3="yes", seconds=20,
               note="路径 /Users/skywalk/secret 和内网 192.168.1.5 不该出现", date="2026-12-20"),
        _trial(role="业务", group="alpha", q1="yes", q2="no", q3="yes", seconds=40,
               note="ok", date="2026-12-21"),
        _trial(role="老板", group="beta", q1="no", q2="yes", q3="no", seconds=60,
               note="", date="2026-12-22"),
        _trial(role="业务", group="beta", q1="yes", q2="", q3="yes", seconds=None,
               note="没计时", date="2026-12-23"),
        _trial(role="客户", group="alpha", q1="yes", q2="yes", q3="yes", seconds=30,
               note="", date="2026-12-19"),
        _trial(role="客户", group="alpha", q1="no", q2="yes", q3="yes", seconds=50,
               note="", date="2026-12-18"),
        _trial(role="业务", group="beta", q1="yes", q2="no", q3="no", seconds=10,
               note="C:\\Users\\foo\\bar", date="2026-12-17"),
    ]
    ledger = _write(tmp_path / "ledger.json", {"schema": SCHEMA, "trials": trials})
    report = rpt.build_report(ledger)
    assert report["total"] == 7
    # q1: 5 yes / 7 answered; q2: 4 yes / 6 answered（有一条空值不计入分母）; q3: 5 yes / 7
    assert report["q1"] == round(5 / 7, 4)
    assert report["q2"] == round(4 / 6, 4)
    assert report["q3"] == round(5 / 7, 4)
    # 平均耗时只算有值 6 条：(20+40+60+30+50+10)/6 = 35
    assert report["avg_seconds"] == 35
    assert report["by_group"] == {"alpha": 4, "beta": 3}
    assert report["by_role"]["业务"] == 3
    assert report["by_role"]["老板"] == 2 and report["by_role"]["客户"] == 2
    # 最近 5 条按日期倒序
    recent = report["recent"]
    assert len(recent) == 5
    assert [r["date"] for r in recent] == ["2026-12-23", "2026-12-22", "2026-12-21",
                                           "2026-12-20", "2026-12-19"]
    # 脱敏：最近记录里不能出现路径/内网 IP
    blob = json.dumps(report, ensure_ascii=False)
    assert "/Users/skywalk" not in blob and "192.168.1.5" not in blob
    assert "[已脱敏]" in blob
    md = rpt.render_markdown(report)
    assert "总试测次数：7" in md
    assert "问一：71.4%" in md and "问二：66.7%" in md and "问三：71.4%" in md
    assert "35 秒" in md
    assert "按组分布" in md and "alpha：4 次" in md
    assert "按角色分布" in md and "老板：2 次" in md
    assert "最近 5 条记录" in md
    assert "/Users/skywalk" not in md and "192.168.1.5" not in md


def test_rate_none_when_question_has_no_answers(tmp_path):
    ledger = _write(tmp_path / "l.json", {"schema": SCHEMA, "trials": [
        _trial(q1="", q2="yes", q3="maybe", seconds="30"),
    ]})
    report = rpt.build_report(ledger)
    assert report["q1"] is None and report["q2"] == 1.0 and report["q3"] is None
    assert report["avg_seconds"] is None  # 字符串秒数不算有效数值
    md = rpt.render_markdown(report)
    assert "问一：—（暂无数据）" in md and "问三：—（暂无数据）" in md


def test_cli_json_out_and_env(tmp_path, capsys, monkeypatch):
    ledger = _write(tmp_path / "ledger.json", {"schema": SCHEMA, "trials": [
        _trial(group="alpha", seconds=25, date="2026-12-20"),
        _trial(group="beta", q1="no", seconds=35, date="2026-12-21"),
    ]})
    out = tmp_path / "out" / "report.json"
    rc = rpt.main(["--ledger", str(ledger), "--json", "--out", str(out)])
    assert rc == 0
    stdout = capsys.readouterr().out
    data = json.loads(stdout)
    assert data["schema"] == "hiveteam.business-trial-report/v1"
    assert data["total"] == 2
    assert data["q1"] == 0.5 and data["avg_seconds"] == 30
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved == data

    # 环境变量覆盖默认台账；--out 写 Markdown
    monkeypatch.setenv("HIVE_BUSINESS_TRIAL_LEDGER", str(ledger))
    md_out = tmp_path / "report.md"
    rc = rpt.main(["--out", str(md_out)])
    assert rc == 0
    assert "总试测次数：2" in md_out.read_text(encoding="utf-8")


def test_cli_empty_exit_zero(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--ledger", str(tmp_path / "missing.json")],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0
    assert "暂无试测记录" in proc.stdout
    assert "%" not in proc.stdout


def test_bad_json_and_bad_schema_nonzero(tmp_path, capsys):
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    rc = rpt.main(["--ledger", str(bad_json)])
    assert rc != 0
    assert "错误" in capsys.readouterr().err

    bad_schema = _write(tmp_path / "schema.json", {"schema": "other/v9", "trials": []})
    rc = rpt.main(["--ledger", str(bad_schema), "--json"])
    assert rc != 0
    captured = capsys.readouterr()
    assert "错误" in captured.err
    assert captured.out == ""

    bad_trials = _write(tmp_path / "trials.json", {"schema": SCHEMA, "trials": {}})
    rc = rpt.main(["--ledger", str(bad_trials)])
    assert rc != 0

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--ledger", str(bad_json)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode != 0
    assert "错误" in proc.stderr
