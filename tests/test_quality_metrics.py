# -*- coding: utf-8 -*-
"""T-0822 验收（指标部分）：无数据 unknown、固定 fixture 可重复、假时钟不漂移。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

import quality_metrics as qm  # noqa: E402


def _skill_rec(ok=True, attempts=1, fields=("skill", "idem", "sig", "steps", "output")):
    return {"task": "T-1", "ok": ok, "attempts": attempts,
            "evidence_fields": list(fields), "roles": [], "objections_kept": 0,
            "synthesis_edit_distance": None}


def _debate_rec(roles=("proposer", "challenger", "synthesizer", "judge"), obj=2, edit=7):
    return {"task": "T-2", "ok": True, "attempts": 1,
            "evidence_fields": ["skill", "idem", "sig", "steps", "output"],
            "roles": list(roles), "objections_kept": obj,
            "synthesis_edit_distance": edit}


def test_no_data_is_unknown_not_zero():
    m = qm.compute([], now="2026-12-13T00:00:00+08:00")
    assert m["skill_success_rate"] == "unknown"
    assert m["rework_rate"] == "unknown"
    assert m["evidence_completeness"] == "unknown"
    assert m["stance_coverage"] == "unknown"
    assert m["objections_kept"] == "unknown"
    assert m["synthesis_edit_distance"] == "unknown"
    assert m["scope"]["records"] == 0


def test_rates_from_fixed_fixture():
    recs = [_skill_rec(True), _skill_rec(False), _skill_rec(True, attempts=3),
            _skill_rec(True, fields=("skill", "sig"))]
    m = qm.compute(recs, now=1000)
    assert m["skill_success_rate"] == 0.75          # 3/4
    assert m["rework_rate"] == 0.5                  # 2 次返工 / 4 条
    assert m["evidence_completeness"] == 0.75       # 3/4 齐全
    assert m["scope"]["as_of"] == 1000              # 假时钟原样回填
    # 纯技能记录不谈立场，覆盖率与异议数必须是 unknown
    assert m["stance_coverage"] == "unknown"
    assert m["objections_kept"] == "unknown"


def test_debate_metrics():
    m = qm.compute([_debate_rec(), _debate_rec(roles=("proposer", "judge"), obj=1, edit=3)],
                   now="A")
    assert m["stance_coverage"] == 1.0              # 四个角色都出现过
    assert m["objections_kept"] == 3
    assert m["synthesis_edit_distance"] == 5.0      # (7+3)/2
    assert "人工抽样" in m["synthesis_edit_distance_mode"]


def test_partial_roles_lower_coverage():
    m = qm.compute([_debate_rec(roles=("proposer", "challenger"))], now="A")
    assert m["stance_coverage"] == 0.5


def test_deterministic_and_clock_independent(tmp_path):
    ev = tmp_path / "T-9" / "evidence.json"
    ev.parent.mkdir(parents=True)
    ev.write_text('{"skill": {"id": "x"}, "idem": "i", "sig": "s", "steps": [], "output": {}}',
                  encoding="utf-8")
    a = qm.compute(qm.load_records([ev]), now="T1")
    b = qm.compute(qm.load_records([ev]), now="T1")
    assert a == b
    # 排序无关：换输入顺序结果一致
    recs = [_skill_rec(), _debate_rec()]
    assert qm.compute(recs, now="T1") == qm.compute(list(reversed(recs)), now="T1")


def test_unreadable_evidence_counts_as_failure_not_silent(tmp_path):
    bad = tmp_path / "T-8" / "evidence.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{ not json", encoding="utf-8")
    recs = qm.load_records([bad])
    m = qm.compute(recs, now="T1")
    assert m["scope"]["records"] == 1
    assert m["skill_success_rate"] == 0.0           # 坏证据按失败算，不是"没跑过"
