"""T-0885 验收：参与漏斗台账（四段计数 / 掉点率 / 首卡耗时 / 交叉校验）。

    python -m pytest -q tests/test_funnel_ledger.py

覆盖点：
  * 按建卡日分桶（cohort），掉点率分母是当天建出的卡，不是当天活动量
  * 分母为 0 → null，不用 0 冒充
  * 未领取 / 领取未提交 / 跨日完成 / finished_at 为空 四种形态
  * git 提交标题里认不出的 T-xxxx 计进 unmatched_commits
  * --events 交叉校验不一致 → 退 2，并列出前 10 条
  * --csv 与 --agent-report 输出可用
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import funnel_ledger as fy  # noqa: E402

CARD = """---
id: {tid}
title: 测试卡 {tid}
repo: hiveteam
state: {state}
owner: {owner}
created: {created}
finished_at: {finished}
---

## 背景
占位。
"""


def make_card(tasks: Path, tid: str, *, created: str, state="ready", owner="", finished="") -> None:
    path = tasks / f"{tid}.md"
    path.write_text(
        CARD.format(tid=tid, state=state, owner=owner, created=created, finished=finished),
        encoding="utf-8",
    )


def make_log(path: Path, events: list[tuple[str, str]]) -> None:
    with path.open("w", encoding="utf-8") as fh:
        for ts, subject in events:
            fh.write(json.dumps({"ts": ts, "subject": subject}, ensure_ascii=False) + "\n")


def run(capsys, *argv):
    code = fy.main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture()
def tree(tmp_path: Path):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    # 12-10 建 3 张：一张正常走完、一张领了没提交、一张没人领
    make_card(tasks, "T-0001", created="2026-12-10T09:00:00+08:00", state="done", owner="a", finished="2026-12-10T13:00:00+08:00")
    make_card(tasks, "T-0002", created="2026-12-10T10:00:00+08:00", state="assigned", owner="b")
    make_card(tasks, "T-0003", created="2026-12-10T11:00:00+08:00")
    # 12-11 建 2 张：一张跨日完成且卡面 finished_at 为空（靠 close 提交补），一张完成
    make_card(tasks, "T-0004", created="2026-12-11T09:30:00+08:00", state="done", owner="a")
    make_card(tasks, "T-0005", created="2026-12-11T15:00:00+08:00", state="done", owner="c", finished="2026-12-12T10:00:00+08:00")
    # 12-12 建 2 张：一张没人领；一张「已完成但没有任何领取证据」（真跑里就撞到过 done>assigned）
    make_card(tasks, "T-0006", created="2026-12-12T08:00:00+08:00")
    make_card(tasks, "T-0007", created="2026-12-12T08:30:00+08:00", state="done", finished="2026-12-12T12:00:00+08:00")
    # 12-13 建 3 张：领取痕迹 3 条，但只有 1 条带提交时间（覆盖率 1/3 → 掉点率必须报 null）
    make_card(tasks, "T-0008", created="2026-12-13T08:00:00+08:00", state="done", owner="d", finished="2026-12-13T18:00:00+08:00")
    make_card(tasks, "T-0009", created="2026-12-13T09:00:00+08:00", state="done", owner="d", finished="2026-12-13T20:00:00+08:00")
    make_card(tasks, "T-0010", created="2026-12-13T10:00:00+08:00", state="done", owner="e", finished="2026-12-14T10:00:00+08:00")
    log = tmp_path / "ev.jsonl"
    make_log(
        log,
        [
            ("2026-12-10T09:10:00+08:00", "take T-0001 -> a"),
            ("2026-12-10T10:20:00+08:00", "take T-0002 -> b"),
            ("2026-12-10T10:00:00+08:00", "submit T-0001"),
            ("2026-12-10T13:00:00+08:00", "close T-0001: land T-0001"),
            ("2026-12-11T10:00:00+08:00", "assign T-0004: a 领取"),
            ("2026-12-11T18:00:00+08:00", "land T-0004: 跨日落地"),
            ("2026-12-11T15:30:00+08:00", "take T-0005 -> c"),
            ("2026-12-12T00:10:00+08:00", "fmt: 顺手改了一下 T-0001 的文件"),
            ("2026-12-13T08:30:00+08:00", "take T-0008 -> d"),
        ],
    )
    return tasks, log


def rows_of(payload: dict) -> dict:
    return {row["date"]: row for row in payload["rows"]}


def test_cohort_counts_and_drop_rates(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--json")
    assert code == 0
    payload = json.loads(out)
    rows = rows_of(payload)

    assert rows["2026-12-10"]["ready"] == 3
    assert rows["2026-12-10"]["assigned"] == 2
    assert rows["2026-12-10"]["submitted"] == 1
    assert rows["2026-12-10"]["done"] == 1
    assert rows["2026-12-10"]["done_after_claim"] == 1
    # 掉点率分母是当天建卡数
    assert rows["2026-12-10"]["drop_rate_claim"] == pytest.approx(1 - 2 / 3, abs=1e-4)
    assert rows["2026-12-10"]["drop_rate_land"] == pytest.approx(0.5, abs=1e-4)

    assert rows["2026-12-11"]["ready"] == 2
    assert rows["2026-12-11"]["done"] == 2          # T-0004 靠 close 补，T-0005 跨日
    assert rows["2026-12-11"]["drop_rate_land"] == 0.0


def test_null_semantics_not_zero(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--json")
    payload = json.loads(out)
    rows = rows_of(payload)
    # 12-12：建 2 张，一张都没有领取证据，但其中一张已经 done
    assert rows["2026-12-12"]["ready"] == 2
    assert rows["2026-12-12"]["assigned"] == 0
    assert rows["2026-12-12"]["done"] == 1
    assert rows["2026-12-12"]["done_after_claim"] == 0
    # 没有任何领取证据 → 既不报 100% 掉点，也不报 0
    assert rows["2026-12-12"]["drop_rate_claim"] is None
    assert "no_claim_evidence" in rows["2026-12-12"]["notes"]
    # 分母 0 → null，且绝不出现负掉点率（首版真跑撞到过 -3.0）
    assert rows["2026-12-12"]["drop_rate_land"] is None


def test_sparse_claim_evidence_fails_loud(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--json")
    payload = json.loads(out)
    row = rows_of(payload)["2026-12-13"]
    assert row["claimed_any"] == 3
    assert row["assigned"] == 1
    assert row["claim_dated_pct"] == pytest.approx(1 / 3, abs=1e-4)
    # 覆盖率不到一半：掉点率报 null 并留痕，不许拿 2/3 当结论
    assert row["drop_rate_claim"] is None
    assert "claim_evidence_sparse" in row["notes"]
    # 落地段仍然可算：3 张都落地了
    assert row["done_after_claim"] == 3
    assert row["drop_rate_land"] == 0.0


def test_first_card_hours_and_unmatched(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--json")
    payload = json.loads(out)
    rows = rows_of(payload)
    # 12-10 队列：T-0001 10 分钟，T-0002 20 分钟 → 中位 0.25h
    assert rows["2026-12-10"]["first_card_hours_p50"] == pytest.approx(0.25, abs=0.01)
    # 「fmt: ... T-0001 ...」既不是 take 也不是 close/land，但要计进未匹配
    assert payload["unmatched_commits"] == 1


def test_agent_report(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--agent-report", "--json")
    payload = json.loads(out)
    report = {row["agent"]: row for row in payload["agent_report"]}
    assert report["a"]["done"] == 2
    assert report["b"]["assigned"] == 1 and report["b"]["done"] == 0
    assert report["c"]["done"] == 1


def test_csv_output(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--csv")
    assert code == 0
    lines = [ln for ln in out.strip().splitlines() if ln]
    assert lines[0].startswith("date,ready,assigned,submitted,done")
    assert len(lines) == 5  # 表头 + 四天
    assert lines[1].split(",")[:2] == ["2026-12-10", "3"]


def test_events_cross_check_pass_and_fail(tree, capsys, tmp_path):
    tasks, log = tree
    good = tmp_path / "summary_ok.json"
    good.write_text(
        json.dumps(
            {
                "events": [
                    {"tid": "T-0001", "from": "submitted", "to": "done", "ts": "2026-12-10T13:00:00+08:00"},
                    {"tid": "T-0005", "from": "submitted", "to": "done", "ts": "2026-12-12T10:00:00+08:00"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--events", str(good), "--json")
    assert code == 0

    bad = tmp_path / "summary_bad.json"
    bad.write_text(
        json.dumps({"events": [{"tid": "T-0001", "to": "done", "ts": "2026-12-19T13:00:00+08:00"}]}),
        encoding="utf-8",
    )
    code, out, err = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--events", str(bad), "--json")
    assert code == 2
    payload = json.loads(out)
    assert payload["events_diff_total"] == 1
    assert "T-0001" in payload["events_diff"][0]
    assert "不一致" in err


def test_missing_tasks_dir_returns_2(capsys, tmp_path):
    code, _, err = run(capsys, "--tasks", str(tmp_path / "nope"), "--log-file", str(tmp_path / "x.jsonl"))
    assert code == 2
    assert "找不到任务卡目录" in err


def test_since_filter(tree, capsys):
    tasks, log = tree
    code, out, _ = run(capsys, "--tasks", str(tasks), "--log-file", str(log), "--since", "2026-12-11", "--json")
    payload = json.loads(out)
    assert [row["date"] for row in payload["rows"]] == ["2026-12-11", "2026-12-12", "2026-12-13"]
