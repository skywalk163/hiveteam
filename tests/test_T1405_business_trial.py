# -*- coding: utf-8 -*-
"""T-1405 验收：业务视图试测反馈台账（scripts/business_view_trial.py）。

覆盖：
  * 0 条空态 / 文件不存在：summary 正常输出 0 条，通过率 null，不造百分比；
  * add → summary / --json：总次数、三问通过率、三问全过率、中位用时；
  * 枚举非法（q1/q2/q3 非 yes|no）、负数秒数、非法组名、非法日期拒绝；
  * note 脱敏：路径 / 内网 IP / 内网主机名 → [已脱敏]；
  * ledger 路径覆盖：--ledger（子命令前后）/ HIVE_BUSINESS_TRIAL_LEDGER。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_view_trial as bvt  # noqa: E402


def test_empty_missing_ledger_summary(tmp_path, capsys):
    ledger = tmp_path / "none.json"
    assert bvt.summarize(str(ledger)) == {
        "schema": "hiveteam.business-view-trial/v1",
        "trials": 0,
        "pass_rate": {"q1": None, "q2": None, "q3": None, "all": None},
        "median_seconds": None,
    }

    rc = bvt.main(["--ledger", str(ledger), "summary", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["trials"] == 0
    assert out["pass_rate"]["q1"] is None
    assert out["pass_rate"]["all"] is None
    assert out["median_seconds"] is None

    rc = bvt.main(["summary", "--ledger", str(ledger)])
    assert rc == 0
    text = capsys.readouterr().out
    assert "0" in text and "不造百分比" in text


def test_empty_ledger_file_summary(tmp_path):
    ledger = tmp_path / "empty.json"
    ledger.write_text('{"schema":"hiveteam.business-view-trial/v1","trials":[]}', encoding="utf-8")
    out = bvt.summarize(str(ledger))
    assert out["trials"] == 0
    assert out["pass_rate"] == {"q1": None, "q2": None, "q3": None, "all": None}
    assert out["median_seconds"] is None


def test_add_and_summary(tmp_path, capsys):
    ledger = tmp_path / "trials.json"
    r1 = bvt.add_trial("业务负责人", "fde-v02", "yes", "yes", "yes", 25,
                       note="一屏能答三问", date="2026-12-29", ledger_path=str(ledger))
    assert r1["role"] == "业务负责人"
    assert r1["group"] == "fde-v02"
    assert r1["seconds"] == 25
    assert r1["date"] == "2026-12-29"

    bvt.add_trial("协调人", "fde-v02", "yes", "no", "yes", 35, ledger_path=str(ledger))
    bvt.add_trial("业务负责人", "internal-light", "yes", "yes", "no", 45, ledger_path=str(ledger))

    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert data["schema"] == "hiveteam.business-view-trial/v1"
    assert len(data["trials"]) == 3
    assert set(data["trials"][0]) == {"role", "group", "q1", "q2", "q3", "seconds", "note", "date"}

    summary = bvt.summarize(str(ledger))
    assert summary["trials"] == 3
    assert summary["pass_rate"]["q1"] == 1.0
    assert summary["pass_rate"]["q2"] == round(2 / 3, 4)
    assert summary["pass_rate"]["q3"] == round(2 / 3, 4)
    assert summary["pass_rate"]["all"] == round(1 / 3, 4)
    assert summary["median_seconds"] == 35

    rc = bvt.main(["--ledger", str(ledger), "summary", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == summary

    rc = bvt.main(["--ledger", str(ledger), "summary"])
    assert rc == 0
    text = capsys.readouterr().out
    assert "试用次数：3" in text and "35" in text and "中位用时" in text


def test_add_cli_and_default_date(tmp_path, capsys):
    ledger = tmp_path / "cli.json"
    rc = bvt.main(["--ledger", str(ledger), "add", "--role", "财务", "--group", "fde-v02",
                   "--q1", "yes", "--q2", "yes", "--q3", "yes", "--seconds", "18",
                   "--note", "顺利"])
    assert rc == 0
    data = json.loads(ledger.read_text(encoding="utf-8"))
    row = data["trials"][0]
    assert row["role"] == "财务"
    assert row["seconds"] == 18
    assert len(row["date"]) == 10 and row["date"][4] == "-"  # 默认当天 YYYY-MM-DD
    assert "已记录" in capsys.readouterr().out


def test_invalid_enum_rejected(tmp_path, capsys):
    ledger = tmp_path / "bad.json"
    for bad in ("maybe", "YES", "", "1"):
        with pytest.raises(bvt.BusinessViewTrialError):
            bvt.add_trial("业务", "fde-v02", bad, "yes", "yes", 10, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "maybe", "yes", 10, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "yes", "nope", 10, ledger_path=str(ledger))
    assert not ledger.exists(), "非法输入不得写台账"

    rc = bvt.main(["--ledger", str(ledger), "add", "--role", "业务", "--group", "fde-v02",
                   "--q1", "maybe", "--q2", "yes", "--q3", "yes", "--seconds", "10"])
    assert rc != 0
    assert not ledger.exists()


def test_invalid_seconds_group_role_date_rejected(tmp_path):
    ledger = tmp_path / "bad.json"
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", -1, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", "12.5", ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", True, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "FDE V02", "yes", "yes", "yes", 10, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "../etc", "yes", "yes", "yes", 10, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("", "fde-v02", "yes", "yes", "yes", 10, ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", 10, date="2026/12/29",
                      ledger_path=str(ledger))
    with pytest.raises(bvt.BusinessViewTrialError):
        bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", 10, date="2026-13-40",
                      ledger_path=str(ledger))
    # 0 秒合法（非负）
    row = bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", 0, ledger_path=str(ledger))
    assert row["seconds"] == 0


def test_note_redaction(tmp_path):
    note = ("打开 /Users/skywalk/dswork/hive.py 看到 192.168.1.5:3000 和 10.0.0.8，"
            "还有 C:\\Users\\alice\\secret.txt 与 host.local，其它内容保留")
    cleaned = bvt.redact_note(note)
    assert "/Users/skywalk" not in cleaned
    assert "192.168.1.5" not in cleaned
    assert "10.0.0.8" not in cleaned
    assert "C:\\Users\\alice" not in cleaned
    assert "host.local" not in cleaned
    assert cleaned.count("[已脱敏]") >= 5
    assert "其它内容保留" in cleaned

    ledger = tmp_path / "redact.json"
    row = bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", 20,
                        note="日志在 /var/log/app.log，服务 172.16.0.9",
                        ledger_path=str(ledger))
    assert "/var/log" not in row["note"]
    assert "172.16.0.9" not in row["note"]
    stored = json.loads(ledger.read_text(encoding="utf-8"))["trials"][0]["note"]
    assert stored == row["note"]


def test_ledger_env_and_path_override(tmp_path, monkeypatch, capsys):
    env_ledger = tmp_path / "env.json"
    other = tmp_path / "other.json"
    monkeypatch.setenv("HIVE_BUSINESS_TRIAL_LEDGER", str(env_ledger))

    bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", 12)
    assert env_ledger.is_file()
    assert bvt.summarize()["trials"] == 1

    bvt.add_trial("业务", "fde-v02", "yes", "yes", "yes", 12, ledger_path=str(other))
    assert other.is_file() and bvt.summarize(str(other))["trials"] == 1
    assert bvt.summarize()["trials"] == 1  # 环境变量台账未被污染

    rc = bvt.main(["--ledger", str(other), "add", "--role", "业务", "--group", "fde-v02",
                   "--q1", "no", "--q2", "yes", "--q3", "yes", "--seconds", "20"])
    assert rc == 0
    assert bvt.summarize(str(other))["trials"] == 2
    assert bvt.summarize()["trials"] == 1


def test_bad_ledger_structure_raises(tmp_path):
    ledger = tmp_path / "bad.json"
    ledger.write_text('{"schema":"x","trials":"oops"}', encoding="utf-8")
    with pytest.raises(bvt.BusinessViewTrialError) as ei:
        bvt.summarize(str(ledger))
    assert ei.value is not None