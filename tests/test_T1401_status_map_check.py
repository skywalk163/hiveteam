# -*- coding: utf-8 -*-
"""T-1401 验收：业务状态映射表覆盖检查（scripts/business_status_map_check.py）。

覆盖：
  * 真实 config/business-status-map.json 通过 --check（exit 0）；
  * 缺 key / 空文案 / 类型错 各一例 → --check exit 1；
  * --json 结构（ok / errors / warnings / unknown_values / checked）；
  * --hive-dir 扫 FDE 卡并报告未覆盖取值（WARN，不判失败）；
  * --map 覆盖生效；BUSINESS_STATUS_MAP 环境变量同优先级；
  * 只读：检查前后映射表内容不变。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_status_map_check as chk  # noqa: E402

REAL_MAP = ROOT / "config" / "business-status-map.json"


def _write(path: Path, data) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _real_data() -> dict:
    return json.loads(REAL_MAP.read_text(encoding="utf-8"))


def test_real_map_passes_check(capsys, monkeypatch):
    monkeypatch.delenv("BUSINESS_STATUS_MAP", raising=False)
    rc = chk.main(["--check"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[OK]" in out


def test_real_map_json_structure(capsys, monkeypatch):
    monkeypatch.delenv("BUSINESS_STATUS_MAP", raising=False)
    rc = chk.main(["--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["errors"] == []
    assert report["warnings"] == []
    assert report["unknown_values"] == {}
    assert set(report["checked"]) == {"discovery_status", "card_states", "blocked_reasons", "labels"}
    assert report["map_path"].replace("\\", "/").endswith("config/business-status-map.json")
    # 只读：真实映射表未被改动
    assert json.loads(REAL_MAP.read_text(encoding="utf-8")) == _real_data()


def test_missing_top_key_fails_check(tmp_path, capsys):
    data = _real_data()
    data.pop("labels")
    p = _write(tmp_path / "map.json", data)
    rc = chk.main(["--map", str(p), "--check", "--json"])
    assert rc == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert any("labels" in e for e in report["errors"])


def test_empty_copy_fails_check(tmp_path, capsys):
    data = _real_data()
    data["card_states"]["done"] = "  "
    p = _write(tmp_path / "map.json", data)
    rc = chk.main(["--map", str(p), "--check"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "[FAIL]" in out
    assert "card_states.done" in out


def test_empty_blocked_text_fails_check(tmp_path):
    data = _real_data()
    data["blocked_default"]["text"] = ""
    p = _write(tmp_path / "map.json", data)
    report = chk.run(str(p))
    assert report["ok"] is False
    assert any("blocked_default" in e for e in report["errors"])


def test_wrong_type_fails_check(tmp_path, capsys):
    data = _real_data()
    data["discovery_status"] = ["pending"]  # 应为对象
    p = _write(tmp_path / "map.json", data)
    rc = chk.main(["--map", str(p), "--check", "--json"])
    assert rc == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert any("discovery_status 必须是对象" in e for e in report["errors"])

    data2 = _real_data()
    data2["blocked_reasons"]["依赖未满足"]["needs_you"] = "yes"  # 应为布尔
    p2 = _write(tmp_path / "map2.json", data2)
    rc2 = chk.main(["--map", str(p2), "--check"])
    assert rc2 == 1
    assert "needs_you" in capsys.readouterr().out


def test_missing_coverage_fails_check(tmp_path):
    data = _real_data()
    data["card_states"].pop("shelved")
    data["discovery_status"].pop("expired")
    data["blocked_reasons"].pop("外部阻塞")
    data["labels"].pop("acceptance")
    p = _write(tmp_path / "map.json", data)
    report = chk.run(str(p))
    assert report["ok"] is False
    joined = "\n".join(report["errors"])
    for needle in ("shelved", "expired", "外部阻塞", "acceptance"):
        assert needle in joined


def test_map_override_and_env_priority(tmp_path, capsys, monkeypatch):
    data = _real_data()
    data.pop("labels")
    bad = _write(tmp_path / "bad.json", data)
    # --map 覆盖仓库默认
    rc = chk.main(["--map", str(bad), "--check"])
    assert rc == 1
    capsys.readouterr()

    # 环境变量 BUSINESS_STATUS_MAP 同样生效（未传 --map 时）
    monkeypatch.setenv("BUSINESS_STATUS_MAP", str(bad))
    rc = chk.main(["--check"])
    assert rc == 1
    capsys.readouterr()

    # 显式 --map 优先于环境变量
    rc = chk.main(["--map", str(REAL_MAP), "--check"])
    assert rc == 0


def test_hive_dir_reports_unknown_values(tmp_path, capsys):
    hive = tmp_path / "hive"
    tasks = hive / "tasks" / "hiveteam"
    tasks.mkdir(parents=True)
    (tasks / "T-9001.md").write_text(
        "---\n"
        "id: T-9001\n"
        "title: 未知状态样例\n"
        "discovery_ref: discovery/fde-v02.md#signed\n"
        "discovery_status: weird_status\n"
        "blocked_reason: 未知阻塞原因\n"
        "business_outcome: 演示\n"
        "---\n\n# 正文\n",
        encoding="utf-8",
    )
    (tasks / "T-9002.md").write_text(
        "---\n"
        "id: T-9002\n"
        "title: 已知状态样例\n"
        "discovery_ref: discovery/fde-v02.md#signed\n"
        "discovery_status: signed\n"
        "blocked_reason: 等待 Discovery 签字\n"
        "---\n\n# 正文\n",
        encoding="utf-8",
    )
    # 非 FDE 卡不参与扫描
    (tasks / "T-9003.md").write_text(
        "---\nid: T-9003\ntitle: 普通卡\nstate: ready\n---\n",
        encoding="utf-8",
    )
    rc = chk.main(["--check", "--json", "--hive-dir", str(hive)])
    assert rc == 0  # unknown_values 只是 WARN，不判失败
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["unknown_values"] == {
        "discovery_status": ["weird_status"],
        "blocked_reason": ["未知阻塞原因"],
    }
    assert len(report["warnings"]) == 2
    # 已知值不报
    assert "signed" not in report["unknown_values"].get("discovery_status", [])


def test_text_output_mentions_unknown_warn(tmp_path, capsys):
    hive = tmp_path / "hive"
    (hive / "tasks").mkdir(parents=True)
    (hive / "tasks" / "T-9001.md").write_text(
        "---\nid: T-9001\ndiscovery_status: mystery\n---\n",
        encoding="utf-8",
    )
    rc = chk.main(["--hive-dir", str(hive)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "WARN" in out and "mystery" in out


def test_missing_map_file(tmp_path):
    report = chk.run(str(tmp_path / "nope.json"))
    assert report["ok"] is False
    assert any("不存在" in e for e in report["errors"])