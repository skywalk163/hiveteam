# -*- coding: utf-8 -*-
"""T-1157：README 过期口径纠偏的纯文本回归（不联网、不读外部状态）。

跑法：python -m pytest -q tests/test_readme_claims.py
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_readme_does_not_claim_tasks_json_never_existed():
    text = _read(README)
    lines = [ln for ln in text.splitlines()
             if "tasks.json" in ln and "从来不存在" in ln]
    assert not lines, f"README 仍把 /api/tasks.json 写成从来不存在：{lines}"


def test_readme_records_tasks_json_200_and_fields():
    text = _read(README)
    assert "/api/tasks.json" in text
    assert "实测 200" in text
    for field in ("total_ready", "generated_at", "data_generated_at", "count", "tasks"):
        assert field in text, f"README 缺少 /api/tasks.json 字段口径：{field}"
    assert "examples/demo-agent/agent.py" in text
    assert "client/hiveteam.py" in text


def test_readme_records_proposals_file_mount_convention():
    text = _read(README)
    assert "--proposals-file" in text
    assert "deploy/proposals.seed.json" in text
    assert "/var/lib/hive-proposals/proposals.json" in text
    assert "503" in text  # 历史 503 根因/对照实测
    assert "2026-12-21" in text
    assert "2026-12-22" in text and "实测 200" in text  # 线上修复后口径


def test_readme_records_2026_12_21_scale_snapshot():
    text = _read(README)
    assert "2026-12-21" in text
    assert "total=606" in text and "done=584" in text
    assert "total=615" in text and "done=590" in text
    assert "随任务推进变化" in text
    assert "total=356" in text and "已过期" in text


def test_deploy_config_carries_proposals_file():
    seed = ROOT / "deploy" / "proposals.seed.json"
    assert seed.exists()
    assert _read(seed).strip() == "[]"
    for name in (".env.example", ".env.hardened.example"):
        text = _read(ROOT / "deploy" / name)
        assert "--proposals-file /var/lib/hive-proposals/proposals.json" in text, name
    compose = _read(ROOT / "deploy" / "compose.dashboard.yml")
    assert "dashboard-proposals-state:/var/lib/hive-proposals" in compose
    assert "deploy/proposals.seed.json" in compose
    incremental = _read(ROOT / "deploy" / "incremental.sh")
    assert "deploy/proposals.seed.json" in incremental
    assert "/api/proposals" in incremental


def test_synced_docs_no_longer_leave_proposals_as_open_blank():
    index = _read(ROOT / "docs" / "治理与部署-索引.md")
    assert "T-1157" in index and "--proposals-file" in index
    d7 = _read(ROOT / "docs" / "d7-ecs-上线记录.md")
    assert "T-1157" in d7 and "proposals.seed.json" in d7
