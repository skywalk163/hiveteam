#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""质量指标（T-0822）。

两层，别混：

**可自动门禁**（进 G2 门禁，超界即失败）
    skill_success_rate   技能成功次数 / 执行次数
    rework_rate          返工次数 / 首次执行次数（返工=同一卡重跑）
    evidence_completeness 证据包字段齐全的比例
    stance_coverage      辩论中出现的角色数 / 期望角色数（默认 4）
    objections_kept      未被综合稿吞掉的异议条数

**人工抽样**（只展示，不参与自动判据）
    synthesis_edit_distance  人改综合稿的编辑距离

原则：
- 没有数据就 `unknown`，**不补零**——0% 和「没跑过」是两件事；
- 时间一律由调用方传入（假时钟），不读系统时钟，换机器不漂移；
- 指标只用于改进，不当绩效、不自动裁决。
"""
from __future__ import annotations

import json
from pathlib import Path

EXPECTED_ROLES = ("proposer", "challenger", "synthesizer", "judge")
REQUIRED_EVIDENCE = ("skill", "idem", "sig", "steps", "output")
UNKNOWN = "unknown"


def _ratio(num: int, den: int):
    return UNKNOWN if den == 0 else round(num / den, 4)


def record_from_evidence(pack: dict, *, task: str = "", ok: bool = True,
                         attempts: int = 1) -> dict:
    """把一次执行压成一条指标记录。技能侧与辩论侧都走这一个形状。"""
    roles = sorted({s.get("role") for s in (pack.get("steps") or []) if s.get("role")})
    return {
        "task": task or pack.get("idem", ""),
        "ok": bool(ok),
        "attempts": max(1, int(attempts)),
        "evidence_fields": [k for k in REQUIRED_EVIDENCE if pack.get(k)],
        "roles": roles,
        "objections_kept": len(pack.get("objections") or []),
        "synthesis_edit_distance": pack.get("synthesis_edit_distance"),
    }


def compute(records, *, now: str | int | None = None, expected_roles=EXPECTED_ROLES) -> dict:
    """算五个可门禁指标 + 一个人工抽样指标；无数据一律 unknown。"""
    recs = list(records or [])
    total = len(recs)
    ok = sum(1 for r in recs if r.get("ok"))
    rework = sum(max(0, int(r.get("attempts") or 1) - 1) for r in recs)
    complete = sum(1 for r in recs
                   if len(set(r.get("evidence_fields") or []) & set(REQUIRED_EVIDENCE))
                   == len(REQUIRED_EVIDENCE))
    # 立场/异议只对「辩论记录」有意义；纯技能执行没有立场可言，报 unknown 而不是 0，
    # 否则技能跑得越多，覆盖率看起来越差。
    debate_recs = [r for r in recs if r.get("roles")]
    roles = set()
    for r in debate_recs:
        roles |= set(r.get("roles") or [])
    objections = (sum(int(r.get("objections_kept") or 0) for r in debate_recs)
                  if debate_recs else UNKNOWN)
    edits = [r.get("synthesis_edit_distance") for r in recs
             if isinstance(r.get("synthesis_edit_distance"), int)]

    return {
        "scope": {"records": total, "as_of": now if now is not None else UNKNOWN},
        "skill_success_rate": _ratio(ok, total),
        "rework_rate": _ratio(rework, total),
        "evidence_completeness": _ratio(complete, total),
        "stance_coverage": (_ratio(len(roles & set(expected_roles)), len(expected_roles))
                            if debate_recs else UNKNOWN),
        "objections_kept": objections,
        "synthesis_edit_distance": (round(sum(edits) / len(edits), 2) if edits else UNKNOWN),
        "synthesis_edit_distance_mode": "v0 人工抽样（只展示，不进自动判据）",
    }


def load_records(paths) -> list[dict]:
    """从 evidence.json 列表恢复记录；坏文件跳过并留 count，不静默当 0 条。"""
    recs, bad = [], 0
    for p in paths or []:
        try:
            data = json.loads(Path(p).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            bad += 1
            continue
        recs.append(record_from_evidence(data, task=Path(p).parent.name))
    if bad:
        recs.append({"task": "__unreadable__", "ok": False, "attempts": 1,
                     "evidence_fields": [], "roles": [], "objections_kept": 0,
                     "_unreadable": bad})
    return recs


def render(metrics: dict) -> str:
    lines = [f"as_of={metrics['scope']['as_of']}  records={metrics['scope']['records']}"]
    for key in ("skill_success_rate", "rework_rate", "evidence_completeness",
                "stance_coverage", "objections_kept"):
        lines.append(f"  {key:24s} {metrics[key]}")
    lines.append(f"  {'synthesis_edit_distance':24s} {metrics['synthesis_edit_distance']}"
                 f"   ({metrics['synthesis_edit_distance_mode']})")
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover - 手动查看用
    import sys
    print(render(compute(load_records(sys.argv[1:]))))
