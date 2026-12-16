# -*- coding: utf-8 -*-
"""T-0922 验收：省时账本（est_saved_minutes / est_basis）判据。

跑法：python -m pytest -q tests/test_saved_time.py

覆盖：
1. 字段校验：缺字段 / 非正整数 / 缺口径 → 不计入；口径超长截断；
2. 汇总口径：仅 done 且带有效估算的卡计入，saved_minutes_total / cards_with_estimate /
   cards_done / coverage 一致；无估算时零值 + basis=no_estimates；
3. 索引：从 tasks/*.md 与 tasks/<project>/*.md 只读解析；
4. 空跑脚本：backfill_saved_estimates 默认 dry-run 不写盘，--apply 才写；至少能补 20 张；
5. 不泄露：saved_time 只含白名单字段，不带路径 / 原始卡字段；
6. 页面：dashboard.html / report.html / value.html 有展示口径与空态。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import backfill_saved_estimates as backfill  # noqa: E402
import dashboard_api as api  # noqa: E402

TZ8 = api.timezone(api.timedelta(hours=8))
NOW = api.datetime.now(TZ8).strftime("%Y-%m-%dT01:00:00+08:00")

SAVED_TIME_KEYS = {
    "saved_minutes_total", "saved_hours_total", "cards_with_estimate",
    "cards_done", "coverage", "basis", "note",
}


def _card(tid, state="done", **extra):
    row = {"id": tid, "title": f"卡 {tid}", "state": state, "owner": "agent-a",
           "finished_at": "2026-12-16T00:30:00+08:00" if state == "done" else ""}
    row.update(extra)
    return row


def _write_card(tasks_dir: Path, tid: str, *, state="done", project="hiveteam",
                extra_lines=(), title="示例卡") -> Path:
    folder = tasks_dir / project if project else tasks_dir
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {tid}", f"title: {title}", "repo: hiveteam", f"state: {state}"]
    lines.extend(extra_lines)
    lines.extend(["---", "", f"# {title}", ""])
    path = folder / f"{tid}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# ---------------------------------------------------------------- 字段校验
def test_valid_saved_estimate_accepts_positive_int_and_basis():
    est = api.valid_saved_estimate(30, "人工 30 分钟粗估")
    assert est == {"est_saved_minutes": 30, "est_basis": "人工 30 分钟粗估"}
    assert api.valid_saved_estimate("45", " 带空格口径 ")["est_saved_minutes"] == 45
    assert api.valid_saved_estimate(30.0, "整型 float")["est_saved_minutes"] == 30


def test_valid_saved_estimate_rejects_missing_or_bad_values():
    bad = [
        (None, "口径"), ("", "口径"), (0, "口径"), (-5, "口径"),
        (30, ""), (30, None), (30, "   "), (True, "口径"),
        (30.5, "口径"), ("abc", "口径"), ("30.5", "口径"),
        (api.SAVED_TIME_MAX_MINUTES + 1, "口径"),
    ]
    for minutes, basis in bad:
        assert api.valid_saved_estimate(minutes, basis) is None, (minutes, basis)


def test_basis_is_truncated_to_max_length():
    est = api.valid_saved_estimate(30, "口" * 500)
    assert len(est["est_basis"]) == api.SAVED_TIME_BASIS_MAX


def test_parse_card_saved_time_requires_valid_pair():
    text = "---\nid: T-9001\nstate: done\nest_saved_minutes: 30\nest_basis: 人工粗估\n---\n# x\n"
    row = api.parse_card_saved_time(text)
    assert row == {"id": "T-9001", "est_saved_minutes": 30, "est_basis": "人工粗估"}
    # 缺 est_basis → 整条无效
    no_basis = "---\nid: T-9002\nstate: done\nest_saved_minutes: 30\n---\n"
    assert api.parse_card_saved_time(no_basis) == {}
    # 非正整数 → 无效
    bad_num = "---\nid: T-9003\nstate: done\nest_saved_minutes: 0\nest_basis: 粗估\n---\n"
    assert api.parse_card_saved_time(bad_num) == {}


# ---------------------------------------------------------------- 汇总口径
def test_missing_fields_are_not_counted():
    cards = [
        _card("T-0001", est_saved_minutes=30, est_basis="人工粗估"),
        _card("T-0002"),                                   # 两字段都缺
        _card("T-0003", est_saved_minutes=60),             # 缺口径
        _card("T-0004", est_basis="只有口径"),             # 缺数字
        _card("T-0005", est_saved_minutes=-10, est_basis="坏数"),
    ]
    out = api.aggregate(cards, generated_at=NOW)["saved_time"]
    assert out["saved_minutes_total"] == 30
    assert out["cards_with_estimate"] == 1
    assert out["cards_done"] == 5
    assert out["coverage"] == round(1 / 5, 4)
    assert out["basis"] == api.SAVED_TIME_BASIS_ESTIMATES


def test_only_done_cards_count_toward_ledger():
    cards = [
        _card("T-0001", state="done", est_saved_minutes=30, est_basis="粗估"),
        _card("T-0002", state="running", est_saved_minutes=90, est_basis="粗估"),
        _card("T-0003", state="submitted", est_saved_minutes=45, est_basis="粗估"),
        _card("T-0004", state="shelved", est_saved_minutes=60, est_basis="粗估"),
    ]
    out = api.aggregate(cards, generated_at=NOW)["saved_time"]
    assert out["saved_minutes_total"] == 30
    assert out["cards_with_estimate"] == 1
    assert out["cards_done"] == 1
    assert out["coverage"] == 1.0
    assert out["saved_hours_total"] == 0.5


def test_zero_state_when_no_estimates():
    cards = [_card("T-0001"), _card("T-0002", state="running")]
    out = api.aggregate(cards, generated_at=NOW)["saved_time"]
    assert out["saved_minutes_total"] == 0
    assert out["saved_hours_total"] == 0.0
    assert out["cards_with_estimate"] == 0
    assert out["cards_done"] == 1
    assert out["coverage"] == 0.0
    assert out["basis"] == api.SAVED_TIME_BASIS_NONE
    assert out["basis"] == "no_estimates"
    assert "不猜" in out["note"] or "不估算" in out["note"]


def test_zero_state_even_with_no_done_cards():
    out = api.aggregate([_card("T-0001", state="ready")], generated_at=NOW)["saved_time"]
    assert out["cards_done"] == 0
    assert out["coverage"] == 0.0
    assert out["basis"] == "no_estimates"


def test_estimates_index_dict_is_merged_and_inline_wins():
    cards = [
        _card("T-0001"),
        _card("T-0002"),
        _card("T-0003", est_saved_minutes=15, est_basis="卡内优先"),
    ]
    estimates = {
        "T-0001": {"est_saved_minutes": 30, "est_basis": "索引口径"},
        "T-0002": {"est_saved_minutes": 60},          # 口径不全，不计
        "T-0003": {"est_saved_minutes": 999, "est_basis": "索引不应覆盖卡内"},
    }
    out = api.aggregate(cards, generated_at=NOW, estimates=estimates)["saved_time"]
    assert out["saved_minutes_total"] == 45
    assert out["cards_with_estimate"] == 2
    assert out["cards_done"] == 3
    assert out["coverage"] == round(2 / 3, 4)


def test_saved_time_does_not_leak_sensitive_fields():
    card = _card(
        "T-0001", est_saved_minutes=30, est_basis="C:\\secret\\path 粗估",
        source_path="/home/alice/private", worktree="/tmp/wt-x", owner="real-human-name",
        sync_health={"repo_path": "G:\\secret\\repo"},
    )
    summary = api.aggregate([card], generated_at=NOW)
    saved = summary["saved_time"]
    assert set(saved.keys()) == SAVED_TIME_KEYS
    blob = json.dumps(saved, ensure_ascii=False)
    for needle in ("secret", "alice", "real-human-name", "C:\\\\", "worktree"):
        assert needle not in blob
    assert "est_basis" not in saved            # 口径原文不随汇总外发


# ---------------------------------------------------------------- 索引
def test_saved_time_index_reads_task_cards(tmp_path):
    tasks = tmp_path / "tasks"
    _write_card(tasks, "T-0100", state="done",
                extra_lines=["est_saved_minutes: 30", "est_basis: 人工粗估"])
    _write_card(tasks, "T-0101", state="done", project="hiveteam")
    _write_card(tasks, "T-0102", state="running",
                extra_lines=["est_saved_minutes: 60", "est_basis: 在跑不算"])
    index = api.SavedTimeIndex(tmp_path)
    rows = index.rows()
    assert rows["T-0100"] == {"est_saved_minutes": 30, "est_basis": "人工粗估"}
    # 索引是字段映射（不过滤状态）；是否计入汇总由 aggregate 只看 done 卡决定
    assert rows["T-0102"]["est_saved_minutes"] == 60
    assert "T-0101" not in rows
    assert index.lookup("T-0100")["est_saved_minutes"] == 30
    assert index.lookup("T-9999") == {}

    cards = [_card("T-0100"), _card("T-0101"), _card("T-0102", state="running")]
    out = api.aggregate(cards, generated_at=NOW, estimates=rows)["saved_time"]
    assert out["saved_minutes_total"] == 30
    assert out["cards_with_estimate"] == 1
    assert out["cards_done"] == 2
    assert out["coverage"] == 0.5


def test_dashboard_attaches_saved_time_from_index(tmp_path):
    tasks = tmp_path / "tasks"
    _write_card(tasks, "T-0200", state="done",
                extra_lines=["est_saved_minutes: 90", "est_basis: 补录示例"])
    source = api.StaticStatus([
        _card("T-0200", state="done"),
        _card("T-0201", state="done"),
    ], data_generated_at=NOW)
    dash = api.Dashboard(source, saved_time=api.SavedTimeIndex(tmp_path))
    snap = dash.refresh(force=True)
    saved = snap.summary["saved_time"]
    assert saved["saved_minutes_total"] == 90
    assert saved["cards_with_estimate"] == 1
    assert saved["cards_done"] == 2
    assert saved["coverage"] == 0.5


# ---------------------------------------------------------------- 补录脚本
def _seed_cards(tmp_path, n_done=22, n_other=2):
    tasks = tmp_path / "tasks"
    for i in range(n_done):
        _write_card(tasks, f"T-1{i:03d}", state="done", project="hiveteam" if i % 2 else None,
                    title=f"历史完成卡 {i}")
    for i in range(n_other):
        _write_card(tasks, f"T-2{i:03d}", state="running", project="hiveteam")
    return tasks


def test_backfill_dry_run_by_default_does_not_write(tmp_path):
    tasks = _seed_cards(tmp_path)
    before = {p: p.read_text(encoding="utf-8") for p in tasks.rglob("*.md")}
    result = backfill.run(tasks_dir=str(tasks), apply=False, minutes=30, limit=20)
    assert result["planned"] == 20
    assert result["written"] == 0
    for path, text in before.items():
        assert path.read_text(encoding="utf-8") == text, f"dry-run 改动了 {path}"


def test_backfill_apply_writes_uniform_basis_and_at_least_20(tmp_path):
    tasks = _seed_cards(tmp_path, n_done=22)
    result = backfill.run(tasks_dir=str(tasks), apply=True, minutes=30, limit=25)
    assert result["planned"] == 22
    assert result["written"] == 22
    # 全部写入的卡都能被解析成合法估算，口径统一且明说非实测
    rows = api.SavedTimeIndex(tmp_path).rows()
    assert len(rows) == 22
    bases = {r["est_basis"] for r in rows.values()}
    assert len(bases) == 1
    basis = next(iter(bases))
    assert basis == backfill.basis_text(30)
    assert "示例" in basis and "非实测" in basis
    assert all(r["est_saved_minutes"] == 30 for r in rows.values())
    # 非 done 卡没有被写入
    for path in tasks.rglob("T-2*.md"):
        assert "est_saved_minutes" not in path.read_text(encoding="utf-8")


def test_backfill_skips_cards_with_existing_estimate(tmp_path):
    tasks = _seed_cards(tmp_path, n_done=21)
    human = tasks / "hiveteam" / "T-1001.md"
    text = human.read_text(encoding="utf-8").replace(
        "state: done\n", "state: done\nest_saved_minutes: 45\nest_basis: 人工实测记录\n")
    human.write_text(text, encoding="utf-8")
    plan = backfill.plan_backfill(tasks, minutes=30, limit=50)
    ids = {item["id"] for item in plan}
    assert "T-1001" not in ids
    assert len(plan) == 20


def test_backfill_apply_is_idempotent(tmp_path):
    tasks = _seed_cards(tmp_path, n_done=21)
    first = backfill.run(tasks_dir=str(tasks), apply=True, limit=50)
    assert first["written"] == 21
    second = backfill.plan_backfill(tasks, limit=50)
    assert second == []


def test_backfill_cli_dry_run_outputs_json_and_keeps_files(tmp_path):
    tasks = _seed_cards(tmp_path, n_done=20)
    target = tasks / "T-1000.md"
    before = target.read_text(encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "backfill_saved_estimates.py"),
         "--tasks-dir", str(tasks), "--json"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    payload = json.loads(proc.stdout.decode("utf-8"))
    assert payload["apply"] is False
    assert payload["planned"] == 20
    assert payload["written"] == 0
    assert payload["minutes"] == 30
    assert target.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------- 页面口径
def test_saved_time_hive_dir_supports_direct_and_nested_layout(tmp_path):
    """线上容器 HIVE_DIR=/hive 但协调仓在 /hive/hive：两种布局都要能定位 tasks/。"""
    direct = tmp_path / "direct"
    (direct / "tasks").mkdir(parents=True)
    assert api._saved_time_hive_dir(direct) == direct
    nested = tmp_path / "p3"
    (nested / "hive" / "tasks").mkdir(parents=True)
    assert api._saved_time_hive_dir(nested) == nested / "hive"


def test_dashboard_page_has_saved_time_ledger_and_empty_state():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="savedTime"' in html and 'id="savedTimeText"' in html
    assert "已记录节省" in html and "张完成卡" in html
    assert "renderSavedTime" in html
    assert "est_saved_minutes" in html
    assert "还没有卡填写 est_saved_minutes" in html
    assert "缺字段不参与汇总" in html


def test_report_page_has_saved_time_line_and_placeholder():
    html = (ROOT / "web" / "report.html").read_text(encoding="utf-8")
    assert 'id="savedTime"' in html
    assert "已记录节省 -- 小时（覆盖 -- 张完成卡）" in html
    assert "saved_time" in html
    assert "还没有完成卡填写 est_saved_minutes" in html


def test_value_page_separates_static_example_from_real_ledger():
    html = (ROOT / "web" / "value.html").read_text(encoding="utf-8")
    assert "估算示例" in html
    assert "已记录节省 N 小时" in html
    assert "est_saved_minutes" in html and "est_basis" in html
    assert "本页计算器不参与该账本" in html