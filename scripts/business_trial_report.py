#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务视图试测反馈汇总报告（T-1431）。

只读业务视图试测台账（schema `hiveteam.business-view-trial/v1`），汇总成一页
Markdown 或 JSON 报告；0 条/文件不存在如实输出空态，不造百分比。

CLI
    python scripts/business_trial_report.py [--ledger FILE] [--json] [--out FILE]

纯标准库；不改台账、不改 business_view_trial.py 与其 schema。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import business_view_trial as _trial  # noqa: E402

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER_PATH = ROOT_DIR / "docs" / "业务视图-试用记录.json"
LEDGER_ENV = _trial.LEDGER_ENV
TRIAL_SCHEMA = _trial.SCHEMA
REPORT_SCHEMA = "hiveteam.business-trial-report/v1"
NA_RATE = "—（暂无数据）"
NA_TIME = "—（暂无数据）"
NA_RECORDS = "暂无试测记录"
_QS = ("q1", "q2", "q3")
Q_LABELS = {"q1": "问一", "q2": "问二", "q3": "问三"}


class TrialReportError(ValueError):
    """台账不可读或结构不符合预期；CLI 应非零退出，不静默当 0 条。"""


def resolve_ledger(ledger_path=None) -> Path:
    if ledger_path:
        return Path(ledger_path)
    env = (os.environ.get(LEDGER_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_LEDGER_PATH


def load_trials(ledger_path=None) -> list[dict]:
    """读取并校验试测台账；文件不存在/空文件 → []；坏 JSON/schema 不符 → 抛错。"""
    p = resolve_ledger(ledger_path)
    if p.is_file():
        raw = p.read_text(encoding="utf-8").strip()
        if raw:
            try:
                data = json.loads(raw)
            except ValueError as exc:
                raise TrialReportError(f"台账不是合法 JSON：{p}（{exc}）") from exc
            if not isinstance(data, dict):
                raise TrialReportError(f"台账顶层必须是对象（含 schema/trials）：{p}")
            if data.get("schema") != TRIAL_SCHEMA:
                raise TrialReportError(
                    f"台账 schema 不符合预期：{data.get('schema')!r}（应为 {TRIAL_SCHEMA}）")
            trials = data.get("trials")
            if not isinstance(trials, list):
                raise TrialReportError(f"台账结构不对（trials 必须是数组）：{p}")
            return [t for t in trials if isinstance(t, dict)]
    else:
        return []
    return []


def _clean_text(value, limit=120) -> str:
    if value is None:
        return ""
    try:
        text = _trial.redact_note(str(value))
    except Exception:  # noqa: BLE001 - 脱敏失败时宁可不输出原文
        text = "[已脱敏]"
    text = " ".join(text.split())
    if limit and len(text) > limit:
        text = text[:limit] + "…"
    return text


def _seconds_value(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    return float(value)


def rate_for(trials: list[dict], key: str):
    """返回 (rate, yes, answered)；仅统计明确 yes/no 的回答，分母 0 → rate None。"""
    yes = 0
    answered = 0
    for t in trials:
        val = str(t.get(key, "") or "").strip().lower()
        if val in ("yes", "no"):
            answered += 1
            if val == "yes":
                yes += 1
    if answered == 0:
        return None, 0, 0
    return round(yes / answered, 4), yes, answered


def _distribution(trials: list[dict], field: str) -> dict:
    counts: dict[str, int] = {}
    for t in trials:
        raw = t.get(field)
        name = _clean_text(raw, limit=64) if raw is not None else ""
        if not name:
            name = "未填写"
        counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def _recent_rows(trials: list[dict], limit=5) -> list[dict]:
    rows = []
    for idx, t in enumerate(trials):
        rows.append((str(t.get("date") or ""), idx, t))
    # 最近优先按日期倒序；同日期保持台账原顺序（稳定）
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    out = []
    for _, _, t in rows[:limit]:
        secs = _seconds_value(t.get("seconds"))
        out.append({
            "role": _clean_text(t.get("role"), limit=64),
            "group": _clean_text(t.get("group"), limit=64),
            "q1": str(t.get("q1") or "").strip().lower(),
            "q2": str(t.get("q2") or "").strip().lower(),
            "q3": str(t.get("q3") or "").strip().lower(),
            "seconds": int(secs) if secs is not None and secs.is_integer() else secs,
            "note": _clean_text(t.get("note"), limit=300),
            "date": str(t.get("date") or ""),
        })
    return out


def build_report(ledger_path=None) -> dict:
    trials = load_trials(ledger_path)
    total = len(trials)
    rates = {}
    counts = {}
    for key in _QS:
        rate, yes, answered = rate_for(trials, key)
        rates[key] = rate
        counts[key] = {"yes": yes, "answered": answered}
    secs = [v for v in (_seconds_value(t.get("seconds")) for t in trials) if v is not None]
    avg_seconds = round(sum(secs) / len(secs), 2) if secs else None
    if avg_seconds is not None and float(avg_seconds).is_integer():
        avg_seconds = int(avg_seconds)
    return {
        "schema": REPORT_SCHEMA,
        "total": total,
        "q1": rates["q1"],
        "q2": rates["q2"],
        "q3": rates["q3"],
        "counts": counts,
        "avg_seconds": avg_seconds,
        "by_group": _distribution(trials, "group") if total else {},
        "by_role": _distribution(trials, "role") if total else {},
        "recent": _recent_rows(trials) if total else [],
    }


def _pct(rate) -> str:
    if rate is None:
        return NA_RATE
    return f"{round(rate * 100, 1)}%"


def render_markdown(report: dict) -> str:
    total = int(report.get("total") or 0)
    lines = ["# 业务视图试测反馈汇总", ""]
    if total == 0:
        lines.append(f"{NA_RECORDS}。")
        lines.append("")
        lines.append(f"- 总试测次数：0")
        lines.append(f"- 三问通过率：{NA_RATE}")
        lines.append(f"- 平均耗时：{NA_TIME}")
        lines.append("- 按组分布：暂无数据")
        lines.append("- 按角色分布：暂无数据")
        lines.append(f"- 最近 5 条记录：{NA_RECORDS}")
        return "\n".join(lines) + "\n"

    lines.append(f"- 总试测次数：{total}")
    lines.append(f"- 平均耗时：{report['avg_seconds']} 秒" if report.get("avg_seconds") is not None
                 else f"- 平均耗时：{NA_TIME}")
    lines.append("")
    lines.append("## 三问通过率")
    counts = report.get("counts") or {}
    for key in _QS:
        c = counts.get(key) or {}
        lines.append(f"- {Q_LABELS[key]}：{_pct(report.get(key))}（{c.get('yes', 0)} / {c.get('answered', 0)}）")
    lines.append("")
    lines.append("## 平均耗时")
    if report.get("avg_seconds") is not None:
        lines.append(f"{report['avg_seconds']} 秒")
    else:
        lines.append("—（暂无数据）")
    lines.append("")
    lines.append("## 按组分布")
    by_group = report.get("by_group") or {}
    if by_group:
        for name, n in by_group.items():
            lines.append(f"- {name}：{n} 次")
    else:
        lines.append("暂无数据")
    lines.append("")
    lines.append("## 按角色分布")
    by_role = report.get("by_role") or {}
    if by_role:
        for name, n in by_role.items():
            lines.append(f"- {name}：{n} 次")
    else:
        lines.append("暂无数据")
    lines.append("")
    lines.append("## 最近 5 条记录")
    recent = report.get("recent") or []
    if recent:
        for row in recent:
            answers = " / ".join(str(row.get(k) or "—") for k in _QS)
            secs = row.get("seconds")
            sec_txt = f"{secs} 秒" if secs is not None else "耗时未记录"
            note = row.get("note") or ""
            lines.append(
                f"- {row.get('date') or '日期未记录'} · {row.get('group') or '未填写'} · "
                f"{row.get('role') or '未填写'} · 三问 {answers} · {sec_txt}"
                + (f" · 备注：{note}" if note else "")
            )
    else:
        lines.append(NA_RECORDS)
    return "\n".join(lines) + "\n"


def run(ledger_path=None) -> int:
    report = build_report(ledger_path)
    print(render_markdown(report), end="")
    return 0


def _write_out(path_text: str, content: str) -> None:
    p = Path(path_text)
    if p.parent and not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="业务视图试测反馈汇总报告（只读台账，空态如实）")
    parser.add_argument("--ledger", default=None,
                        help=f"台账路径（默认 {DEFAULT_LEDGER_PATH}，可用 {LEDGER_ENV} 覆盖）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON 报告")
    parser.add_argument("--out", default=None, help="把报告写入 UTF-8 文件")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.ledger)
        content = (json.dumps(report, ensure_ascii=False, indent=2) + "\n") if args.as_json \
            else render_markdown(report)
        if args.out:
            _write_out(args.out, content)
        print(content, end="")
        return 0
    except (TrialReportError, _trial.BusinessViewTrialError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
