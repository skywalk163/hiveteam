#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务视图试测反馈台账（T-1405）。

业务方按「30 秒三问自测」试用 `?view=business&series=<组>` 后，把结果如实记到本地 JSON 台账：
  * 台账默认 `docs/业务视图-试用记录.json`（可用 --ledger 或 HIVE_BUSINESS_TRIAL_LEDGER 覆盖）；
  * schema：`{"schema":"hiveteam.business-view-trial/v1","trials":[...]}`；
  * 0 条 / 文件不存在 → summary 正常输出 0 条（通过率 null，**不造百分比**）。

CLI
    python scripts/business_view_trial.py add --role <角色> --group <组> \
        --q1 yes|no --q2 yes|no --q3 yes|no --seconds <N> [--note ...] [--date YYYY-MM-DD]
    python scripts/business_view_trial.py summary [--json]

纯标准库；只写本地台账，不改业务视图页面 / 接口，不造虚假反馈。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER_PATH = ROOT_DIR / "docs" / "业务视图-试用记录.json"
LEDGER_ENV = "HIVE_BUSINESS_TRIAL_LEDGER"
SCHEMA = "hiveteam.business-view-trial/v1"
GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YES_NO = ("yes", "no")

# 脱敏口径：路径 / 内网 IP 一律打码为 [已脱敏]（与业务视图的脱敏口径一致）
_MASK = "[已脱敏]"
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s，。；,;]*")
_POSIX_PATH_RE = re.compile(r"(?<![\w/])(?:/(?:Users|home|opt|var|etc|tmp|root|srv|private|Volumes|mnt|data)/|~/)[^\s，。；,;]*")
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|127\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|169\.254\.\d{1,3}\.\d{1,3})\b"
)
_LOCAL_HOST_RE = re.compile(r"\b[a-zA-Z0-9][a-zA-Z0-9-]*\.local\b")


class BusinessViewTrialError(ValueError):
    """输入或台账不合法；调用方应据此拒绝，不静默改值。"""


def _resolve_ledger(ledger_path=None) -> Path:
    if ledger_path:
        return Path(ledger_path)
    env = (os.environ.get(LEDGER_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_LEDGER_PATH


def valid_group(group) -> bool:
    return isinstance(group, str) and bool(GROUP_RE.fullmatch(group))


def redact_note(note) -> str:
    """把备注里的路径 / 内网 IP / 内部主机名打码；其余原样保留（去首尾空白）。"""
    if note is None:
        return ""
    if not isinstance(note, str):
        raise BusinessViewTrialError("note 必须是字符串")
    text = note.strip()
    if not text:
        return ""
    text = _WIN_PATH_RE.sub(_MASK, text)
    text = _POSIX_PATH_RE.sub(_MASK, text)
    text = _PRIVATE_IP_RE.sub(_MASK, text)
    text = _LOCAL_HOST_RE.sub(_MASK, text)
    return text


def load_ledger(ledger_path=None) -> dict:
    """读台账；文件不存在/空内容 → 返回空台账（不报错）；结构坏 → 抛错。"""
    p = _resolve_ledger(ledger_path)
    empty = {"schema": SCHEMA, "trials": []}
    if not p.is_file():
        return empty
    raw = p.read_text(encoding="utf-8").strip()
    if not raw:
        return empty
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise BusinessViewTrialError(f"台账不是合法 JSON：{p}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("trials"), list):
        raise BusinessViewTrialError(f"台账结构不对（应为 {{schema, trials: []}}）：{p}")
    data.setdefault("schema", SCHEMA)
    return data


def _save_ledger(data: dict, ledger_path=None) -> None:
    p = _resolve_ledger(ledger_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _validate_seconds(seconds) -> int:
    if isinstance(seconds, bool):
        raise BusinessViewTrialError("seconds 必须是非负整数")
    if isinstance(seconds, str):
        if not re.fullmatch(r"\d+", seconds.strip()):
            raise BusinessViewTrialError("seconds 必须是非负整数")
        seconds = int(seconds.strip())
    if not isinstance(seconds, int) or seconds < 0:
        raise BusinessViewTrialError("seconds 必须是非负整数")
    return seconds


def _validate_date(date_text) -> str:
    if date_text is None:
        return dt.date.today().isoformat()
    if not isinstance(date_text, str) or not DATE_RE.fullmatch(date_text):
        raise BusinessViewTrialError("date 格式必须是 YYYY-MM-DD")
    try:
        dt.datetime.strptime(date_text, "%Y-%m-%d")
    except ValueError as exc:
        raise BusinessViewTrialError(f"date 不是合法日期：{date_text}") from exc
    return date_text


def add_trial(role, group, q1, q2, q3, seconds, note="", date=None, ledger_path=None) -> dict:
    """校验并写入一条试测记录，返回写入的行。"""
    if not isinstance(role, str) or not role.strip():
        raise BusinessViewTrialError("role 不能为空")
    role = role.strip()
    if len(role) > 64:
        raise BusinessViewTrialError("role 太长（最多 64 字符）")
    if not valid_group(group):
        raise BusinessViewTrialError(f"group 不合法：{group!r}（应匹配 {GROUP_RE.pattern}）")
    answers = {}
    for name, val in (("q1", q1), ("q2", q2), ("q3", q3)):
        if val not in YES_NO:
            raise BusinessViewTrialError(f"{name} 只能是 yes 或 no（收到 {val!r}）")
        answers[name] = val
    secs = _validate_seconds(seconds)
    day = _validate_date(date)
    clean_note = redact_note(note)

    row = {
        "role": role,
        "group": group,
        "q1": answers["q1"],
        "q2": answers["q2"],
        "q3": answers["q3"],
        "seconds": secs,
        "note": clean_note,
        "date": day,
    }
    ledger = load_ledger(ledger_path)
    ledger["schema"] = SCHEMA
    ledger["trials"].append(row)
    _save_ledger(ledger, ledger_path)
    return row


def summarize(ledger_path=None) -> dict:
    """汇总台账：总次数、三问通过率（0 次为 null，不造百分比）、中位用时。"""
    ledger = load_ledger(ledger_path)
    trials = [t for t in ledger.get("trials", []) if isinstance(t, dict)]
    total = len(trials)
    if total == 0:
        return {
            "schema": SCHEMA,
            "trials": 0,
            "pass_rate": {"q1": None, "q2": None, "q3": None, "all": None},
            "median_seconds": None,
        }

    def _rate(key):
        yes = sum(1 for t in trials if str(t.get(key, "")).lower() == "yes")
        return round(yes / total, 4)

    all_yes = sum(
        1 for t in trials
        if all(str(t.get(k, "")).lower() == "yes" for k in ("q1", "q2", "q3"))
    )
    secs = [t.get("seconds") for t in trials if isinstance(t.get("seconds"), (int, float))
            and not isinstance(t.get("seconds"), bool)]
    median = statistics.median(secs) if secs else None
    if isinstance(median, float) and median.is_integer():
        median = int(median)
    return {
        "schema": SCHEMA,
        "trials": total,
        "pass_rate": {"q1": _rate("q1"), "q2": _rate("q2"), "q3": _rate("q3"),
                      "all": round(all_yes / total, 4)},
        "median_seconds": median,
    }


def _format_summary(summary: dict) -> str:
    total = summary["trials"]
    if total == 0:
        return ("试用次数：0\n"
                "三问通过率：暂无（0 条试测，不造百分比）\n"
                "中位用时：暂无")
    pr = summary["pass_rate"]

    def _pct(v):
        return "—" if v is None else f"{round(v * 100, 1)}%"

    med = summary["median_seconds"]
    return (f"试用次数：{total}\n"
            f"三问通过率：问一 {_pct(pr['q1'])} · 问二 {_pct(pr['q2'])} · 问三 {_pct(pr['q3'])}"
            f" · 三问全过 {_pct(pr['all'])}\n"
            f"中位用时：{med if med is not None else '暂无'} 秒")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="业务视图试测反馈台账（30 秒三问自测，如实空态）")
    parser.add_argument("--ledger", default=None, help=f"台账路径（默认 {DEFAULT_LEDGER_PATH}）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="追加一条试测记录")
    p_add.add_argument("--ledger", default=argparse.SUPPRESS)
    p_add.add_argument("--role", required=True)
    p_add.add_argument("--group", required=True)
    p_add.add_argument("--q1", required=True, help="yes|no")
    p_add.add_argument("--q2", required=True, help="yes|no")
    p_add.add_argument("--q3", required=True, help="yes|no")
    p_add.add_argument("--seconds", required=True)
    p_add.add_argument("--note", default="")
    p_add.add_argument("--date", default=None)

    p_sum = sub.add_parser("summary", help="汇总（0 条如实输出 0 条）")
    p_sum.add_argument("--ledger", default=argparse.SUPPRESS)
    p_sum.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)
    ledger = args.ledger

    try:
        if args.cmd == "add":
            row = add_trial(args.role, args.group, args.q1, args.q2, args.q3,
                            args.seconds, args.note, args.date, ledger_path=ledger)
            print(f"已记录：{row['date']} · {row['role']} · {row['group']} · "
                  f"三问={'/'.join([row['q1'], row['q2'], row['q3']])} · {row['seconds']} 秒")
            return 0
        summary = summarize(ledger)
        if args.as_json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(_format_summary(summary))
        return 0
    except BusinessViewTrialError as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())