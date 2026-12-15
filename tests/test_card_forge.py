"""T-0886 验收：卡源信号盘点（只统计，不产卡）。

    python -m pytest -q tests/test_card_forge.py

覆盖点：
  * reports/leaks-*.json 解析（detail / title 两个桶）
  * 活体审计与报告撞车时的跨信号去重
  * 文档阈值与代码常量不一致要被抓出来；一致时不误报
  * 没有测试引用的脚本进 test_gap；取不到的信号标 unavailable 而不是 0
  * 根目录不像代码仓 → 退 2
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import card_forge as forge  # noqa: E402

DASH = """DEFAULT_DATA_WARN_S = 600.0      # 10 分钟
DEFAULT_DATA_CRITICAL_S = 1800.0  # 30 分钟
"""

DOC_OK = "# 看板新鲜度口径\n\nwarn 600 秒，critical 1800 秒。\n"
DOC_DRIFT = "# 看板新鲜度口径\n\nwarn 900 秒，critical 3600 秒。\n"


@pytest.fixture()
def repo(tmp_path: Path):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "docs").mkdir()
    (root / "reports").mkdir()
    (root / "scripts" / "dashboard_api.py").write_text(DASH, encoding="utf-8")
    (root / "docs" / "看板-新鲜度口径.md").write_text(DOC_DRIFT, encoding="utf-8")
    (root / "scripts" / "lonely.py").write_text("print('no test')\n", encoding="utf-8")
    (root / "scripts" / "covered.py").write_text("print('ok')\n", encoding="utf-8")
    (root / "tests" / "test_covered.py").write_text("import covered\n", encoding="utf-8")
    (root / "reports" / "leaks-2026-12-14.json").write_text(
        json.dumps(
            {
                "detail": [{"id": "T-0001", "reason": "detail.verify[0] 含主目录路径"}],
                "title": [{"id": "T-0001", "reason": "title 桶命中"}, {"id": "T-0002", "reason": "title 桶命中"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def test_audit_report_parses_both_buckets(repo):
    sig = forge.survey_audit_report(repo, repo / "reports")
    assert sig["available"] is True
    assert sig["samples"] == 3          # 两条来自 title，一条来自 detail
    assert sig["candidates"] == 2       # T-0001 被判两次，只算一张卡


def test_cross_signal_dedupe(repo, monkeypatch):
    def fake(root):
        return {"detail": [{"id": "T-0001", "reason": "活体命中"}, {"id": "T-0003", "reason": "活体命中"}], "title": []}

    monkeypatch.setattr(forge, "_run_leaks_audit", fake)
    (repo / "tasks").mkdir()
    doc = forge.run_survey(repo, repo / "reports", repo)
    by_name = {sig["signal"]: sig for sig in doc["signals"]}
    assert by_name["audit_live"]["available"] is True
    assert by_name["audit_live"]["candidates"] == 2
    # T-0001 同时出现在报告与活体审计里，去重后只算一条
    assert doc["candidates_raw"] == 2 + 2 + 2 + 2     # 报告2 + 活体2 + 文档漂移2 + 脚本缺口2
    assert doc["deduped_total"] == 2 + 2 + 2 + 2 - 1  # 只有 T-0001 撞车


def test_doc_drift_detected(repo):
    sig = forge.survey_doc_drift(repo)
    assert sig["available"] is True
    assert sig["samples"] == 2        # 两组对照都用上了
    assert sig["candidates"] == 2     # 900/3600 与代码的 600/1800 都不一致
    assert "600" in sig["items"][0]["reason"]


def test_doc_drift_quiet_when_aligned(repo):
    (repo / "docs" / "看板-新鲜度口径.md").write_text(DOC_OK, encoding="utf-8")
    sig = forge.survey_doc_drift(repo)
    assert sig["candidates"] == 0


def test_test_gap_lists_only_uncovered(repo):
    sig = forge.survey_test_gap(repo)
    assert sig["available"] is True
    assert sig["samples"] == 3                   # dashboard_api.py + lonely.py + covered.py
    keys = [item["key"] for item in sig["items"]]
    assert "script:lonely" in keys
    assert "script:covered" not in keys
    assert "script:dashboard_api" in keys        # 夹具里没有它的测试文件
    assert sig["candidates"] == len(sig["items"])


def test_unavailable_is_not_zero(tmp_path):
    sig = forge.survey_audit_report(tmp_path, tmp_path / "reports")
    assert sig["available"] is False
    assert sig["candidates"] == 0
    assert "没有 leaks" in sig["reason"]

    sig2 = forge.survey_audit_live(None)
    assert sig2["available"] is False
    assert "leaks-root" in sig2["reason"]


def test_main_rejects_non_repo(tmp_path, capsys):
    code = forge.main(["--root", str(tmp_path), "--survey", "--json"])
    assert code == 2
    assert "不像代码仓" in capsys.readouterr().err


def test_table_renders(repo, capsys):
    code = forge.main(["--root", str(repo), "--survey"])
    assert code == 0
    out = capsys.readouterr().out
    assert "audit_report" in out and "doc_drift" in out and "去重后" in out
# ---------------------------------------------------------------- T-0887 出草稿


def _emit(repo, drafts, capsys, *extra):
    code = forge.main(
        ["--root", str(repo), "--emit", "--drafts-dir", str(drafts),
         "--tasks-dir", str(drafts.parent / "tasks"), *extra]
    )
    out = capsys.readouterr()
    return code, out.out, out.err


def _candidates(repo):
    doc = forge.run_survey(repo, repo / "reports", None)
    return forge.build_candidates(repo, doc["signals"])[0]


def test_emit_dry_run_writes_nothing(repo, tmp_path, capsys):
    drafts = tmp_path / "work" / "drafts"
    code, out, _ = _emit(repo, drafts, capsys, "--json", "--dry-run", "--limit", "20")
    assert code == 0
    payload = json.loads(out)
    assert payload["mode"] == "dry-run"
    assert not any(drafts.glob("*.md"))      # 预演不落盘
    assert 0 < len(payload["written"]) <= 20


def test_emit_writes_lintable_draft(repo, tmp_path, capsys):
    drafts = tmp_path / "work" / "drafts"
    code, out, _ = _emit(repo, drafts, capsys, "--json")
    payload = json.loads(out)
    path = drafts / payload["written"][0]["draft"]
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    for key in ("title:", "repo: hiveteam", "state: draft", "verify:", "paths:", "needs:"):
        assert key in text
    # verify 必须是纯 ASCII 命令（中文会被 lint 当口径说明），且含 pytest 这类强验收
    verify_cmds = [ln.strip()[2:] for ln in text.splitlines() if ln.strip().startswith("- ") and "-m pytest" in ln]
    assert verify_cmds and all(cmd.isascii() for cmd in verify_cmds)
    assert verify_cmds[0].startswith("python -m pytest")


def test_emit_skips_similar_existing_card(repo, tmp_path, capsys):
    cand = _candidates(repo)[0]
    tasks = tmp_path / "work" / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "T-0100.md").write_text(
        f"---\nid: T-0100\ntitle: {cand['title']}\n---\n", encoding="utf-8"
    )
    drafts = tmp_path / "work" / "drafts"
    code, out, _ = _emit(repo, drafts, capsys, "--json")
    payload = json.loads(out)
    assert cand["key"] not in [item["key"] for item in payload["written"]]
    assert any("相似" in item["reason"] for item in payload["skipped"])


def test_emit_limit_truncates(repo, tmp_path, capsys):
    drafts = tmp_path / "work" / "drafts"
    code, out, _ = _emit(repo, drafts, capsys, "--json", "--limit", "1")
    payload = json.loads(out)
    assert len(payload["written"]) == 1
    assert any("上限" in item["reason"] for item in payload["skipped"])


def test_emit_state_blocks_repeat_within_24h(repo, tmp_path, capsys):
    drafts = tmp_path / "work" / "drafts"
    code, out, _ = _emit(repo, drafts, capsys, "--json", "--limit", "20")
    assert len(json.loads(out)["written"]) > 0

    # 模拟「草稿已被 adopt」：文件没了，但状态还在
    for old in drafts.glob("forge-*.md"):
        old.unlink()
    code, out, _ = _emit(repo, drafts, capsys, "--json")
    payload = json.loads(out)
    assert payload["written"] == []          # 同一信号 24 小时内不再出草稿
    assert all("24 小时" in item["reason"] for item in payload["skipped"])


def test_emit_without_drafts_dir_is_error(repo, capsys, monkeypatch):
    monkeypatch.delenv("HIVE_DRAFTS_DIR", raising=False)
    code = forge.main(["--root", str(repo), "--emit", "--json"])
    assert code == 2
    assert "不猜路径" in capsys.readouterr().err


def test_audit_candidates_blocked_by_strong_verify(repo, monkeypatch):
    (repo / "tasks").mkdir()

    def fake(root):
        return {"detail": [{"id": "T-0001", "reason": "含主目录路径"}], "title": []}

    monkeypatch.setattr(forge, "_run_leaks_audit", fake)
    doc = forge.run_survey(repo, repo / "reports", repo)
    ok, blocked = forge.build_candidates(repo, doc["signals"])
    assert all(c["signal"] != "audit_report" for c in ok)
    assert any("强验收" in item["reason"] for item in blocked)


def test_test_gap_yields_strong_verify_candidate(repo):
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "demo_tool.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "scripts" / "e2e_run.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    doc = forge.run_survey(repo, repo / "reports", None)
    ok, blocked = forge.build_candidates(repo, doc["signals"])
    gaps = [c for c in ok if c["signal"] == "test_gap"]
    keys = [c["key"] for c in gaps]
    assert "script:demo_tool" in keys
    demo = next(c for c in gaps if c["key"] == "script:demo_tool")
    assert demo["verify"] == ["python -m pytest -q tests/test_demo_tool.py"]
    assert "script:e2e_run" in [b["key"] for b in blocked]   # 端到端脚本不出假单测卡
