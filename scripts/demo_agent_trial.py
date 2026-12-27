#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HiveTeam Demo Agent · 外部试用记录与转化汇总（T-1338）。

为什么要有这个脚本
------------------
Demo Agent 已做到零配置可跑、`/agents.html` 已有三种接入方式，但没有**外部试用记录与转化口径**：
回答不了「谁试用了、卡在哪一步、转化多少」。本脚本用标准库、离线可跑、不依赖任何外部平台，
把人工/引导者录入的试用结果记成 JSONL，并汇总成漏斗与失败 Top（markdown / json）。

子命令
------
- ``record``：追加一条试用记录到 JSONL（时间/来源页面/方式 A|B|C/步骤 login,list,claim,submit/
  结果 success|failed/失败码/备注）。写入前自动脱敏：任何 ``hv_`` 形态令牌与
  ``Bearer ...`` 凭据一律替换为 ``<redacted>``，**绝不让 token 落盘**。
- ``summary``：按来源页面 / 接入方式 / 步骤汇总转化漏斗与失败 Top，支持 ``--json`` 和
  ``--out report.md``（默认打印 markdown）。日志不存在或为空时输出全 0 的正常报告（不报错、
  不伪造）；坏行跳过并计入 ``invalid_lines``。
- ``template``：生成空白反馈模板；默认打印到 stdout，只有显式 ``--out PATH`` 才写文件
  （目标已存在且非空时拒绝覆盖，避免覆盖真人反馈）；**默认不碰仓库数据**。

口径（与 docs/demo-agent-试用与转化.md 一致）
------------------------------------------
- 漏斗步骤固定顺序：``login`` → ``list`` → ``claim`` → ``submit``；``/agents.html`` 访问与
  「打开 Demo Web/CLI」不作为脚本步骤，因为**不埋第三方追踪**，只能人工观察/口头确认（已知限制）。
- 漏斗计数 = 各步骤 ``result=success`` 的记录数；步骤间转化率 = 本步成功数 / 上一步成功数，
  分母为 0 或缺失时输出 ``null``（不用 0 冒充）。
- 失败 Top = 按 (step, error) 聚合 ``result=failed`` 的记录，按次数降序、同次数按 step/error 字典序。
- 数据来源仅限人工/引导者通过本脚本录入，不自动埋点、不联网。

用法
----
    python scripts/demo_agent_trial.py record --log D:\\tmp\\trial.jsonl \\
        --source /agents.html --way A --step login --result success
    python scripts/demo_agent_trial.py record --log D:\\tmp\\trial.jsonl \\
        --source /agents.html --way A --step submit --result failed \\
        --error E_NOT_CLAIMED --note "忘了先 claim"
    python scripts/demo_agent_trial.py summary --log D:\\tmp\\trial.jsonl --json
    python scripts/demo_agent_trial.py summary --log D:\\tmp\\trial.jsonl --out report.md
    python scripts/demo_agent_trial.py template --out feedback-template.md

退出码：0 成功；2 参数/写入错误（非法 way/step/result、拒绝覆盖已有模板等）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "hiveteam.demo_agent_trial.v1"
STEPS = ("login", "list", "claim", "submit")
WAYS = ("A", "B", "C")
RESULTS = ("success", "failed")
SOURCES = ("/agents.html", "/try.html", "/dashboard", "/value.html", "other")

# 令牌/凭据脱敏：hv_ 形态（含任何后缀）与 Bearer 后跟长串；宁可多脱，不可漏脱
TOKEN_RE = re.compile(r"hv_[A-Za-z0-9._\-]{6,}")
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{6,}", re.I)
REDACTED = "<redacted>"

TEMPLATE_TEXT = """# HiveTeam Demo Agent · 外部试用反馈模板（空白）

> 本模板为空白模板，不含任何真实试用数据；请勿在反馈里填写真实令牌/密码。

| 项 | 填写 |
| --- | --- |
| 试测者化名 / 称呼 |  |
| 试测日期 |  |
| 来源页面（如 /agents.html） |  |
| 接入方式（A / B / C） |  |
| 运行环境（OS / Python 版本 / 浏览器） |  |

## 逐步结果

| 步骤 | 结果（success / failed） | 失败码（如 E_TOKEN_MISSING） | 备注 / 卡点原话 |
| --- | --- | --- | --- |
| login |  |  |  |
| list |  |  |  |
| claim |  |  |  |
| submit |  |  |  |

## 文字反馈

1. 最卡的一步是哪一步？当时期望发生什么、实际发生了什么？
2. 有没有哪一步让你不确定「操作是否生效」？
3. 安全顾虑（公开演示凭据边界是否清楚、是否担心误改卡状态等）：
4. 最想要改进的 1–3 个点：
5. 是否愿意继续试用 / 推荐给朋友（1–5 分 + 原因）：

> 录入提示（引导者用，不发给外部试测者）：
> `python scripts/demo_agent_trial.py record --log <jsonl> --source /agents.html --way A --step login --result success`
"""

SUMMARY_NOTES = (
    "数据仅来自人工/引导者录入的 JSONL，不埋第三方追踪、不联网；",
    "漏斗步骤固定为 login → list → claim → submit，/agents.html 访问与打开 Demo Web/CLI 只能人工确认；",
    "转化率分母为 0 时输出 null，不用 0 冒充；失败 Top 按 (step, error) 聚合；",
    "模板与汇总不包含任何真实 token（record 写入前已脱敏 hv_ 形态与 Bearer 凭据）。",
)


def _now_iso(ts: str | None = None) -> str:
    if ts:
        return str(ts).strip()
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def redact_text(text) -> str:
    """脱敏字符串：hv_ 形态 token 与 Bearer 凭据一律替换为 <redacted>。"""
    value = "" if text is None else str(text)
    value = TOKEN_RE.sub("hv_" + REDACTED, value)
    value = BEARER_RE.sub(lambda m: m.group(1) + REDACTED, value)
    return value


def redact_obj(obj):
    """递归脱敏 dict/list 中的所有字符串，保证任何入口都不会把 token 落盘。"""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    return obj


def _validate_record(source: str, way: str, step: str, result: str) -> dict:
    src = str(source or "").strip()
    w = str(way or "").strip().upper()
    st = str(step or "").strip().lower()
    res = str(result or "").strip().lower()
    if not src:
        raise ValueError("--source 不能为空（如 /agents.html）")
    if w not in WAYS:
        raise ValueError("--way 只能是 A / B / C")
    if st not in STEPS:
        raise ValueError("--step 只能是 login / list / claim / submit")
    if res not in RESULTS:
        raise ValueError("--result 只能是 success / failed")
    return {"source": src, "way": w, "step": st, "result": res}


def append_record(log_path: str | Path, *, source: str, way: str, step: str,
                  result: str, error: str = "", note: str = "",
                  trial_id: str = "", ts: str | None = None) -> dict:
    """追加一条试用记录到 JSONL，返回落盘后的记录（已脱敏）。"""
    fields = _validate_record(source, way, step, result)
    record = {
        "schema": SCHEMA,
        "ts": redact_text(_now_iso(ts)),
        "source": redact_text(fields["source"]),
        "way": fields["way"],
        "step": fields["step"],
        "result": fields["result"],
        "error": redact_text(str(error or "").strip()) if fields["result"] == "failed" else "",
        "note": redact_text(str(note or "").strip()),
    }
    if trial_id:
        record["trial_id"] = redact_text(str(trial_id).strip())
    record = redact_obj(record)
    p = Path(log_path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def load_records(log_path: str | Path) -> tuple[list[dict], int]:
    """读 JSONL；文件不存在返回 ([], 0)；坏行跳过并计数 invalid_lines。"""
    p = Path(log_path).expanduser()
    if not p.is_file():
        return [], 0
    records: list[dict] = []
    invalid = 0
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            invalid += 1
            continue
        if not isinstance(item, dict):
            invalid += 1
            continue
        step = str(item.get("step") or "").strip().lower()
        result = str(item.get("result") or "").strip().lower()
        if step not in STEPS or result not in RESULTS:
            invalid += 1
            continue
        records.append({
            "ts": str(item.get("ts") or ""),
            "source": str(item.get("source") or "other").strip() or "other",
            "way": str(item.get("way") or "?").strip().upper() or "?",
            "step": step,
            "result": result,
            "error": str(item.get("error") or "").strip(),
            "note": str(item.get("note") or ""),
            "trial_id": str(item.get("trial_id") or ""),
        })
    return records, invalid


def _rate(num: int, den: int):
    if not den:
        return None
    return round(num / den, 3)


def _empty_bucket() -> dict:
    return {
        "total": 0, "success": 0, "failed": 0,
        "steps": {s: {"success": 0, "failed": 0} for s in STEPS},
    }


def build_summary(log_path: str | Path) -> dict:
    records, invalid = load_records(log_path)
    total = len(records)
    success = sum(1 for r in records if r["result"] == "success")
    failed = total - success
    step_success = {s: 0 for s in STEPS}
    step_failed = {s: 0 for s in STEPS}
    by_source: dict[str, dict] = {}
    by_way: dict[str, dict] = {w: _empty_bucket() for w in WAYS}
    failure_counts: dict[tuple[str, str], int] = {}
    for r in records:
        step = r["step"]
        if r["result"] == "success":
            step_success[step] += 1
        else:
            step_failed[step] += 1
            err = r["error"] or "unknown"
            failure_counts[(step, err)] = failure_counts.get((step, err), 0) + 1
        src = by_source.setdefault(r["source"], _empty_bucket())
        way = r["way"] if r["way"] in WAYS else "?"
        wb = by_way.setdefault(way, _empty_bucket())
        for bucket in (src, wb):
            bucket["total"] += 1
            bucket["success" if r["result"] == "success" else "failed"] += 1
            bucket["steps"][step][r["result"]] += 1
    conversion = {}
    for prev, cur in zip(STEPS, STEPS[1:]):
        conversion[f"{prev}->{cur}"] = _rate(step_success[cur], step_success[prev])
    funnel = {
        "order": list(STEPS),
        "success": step_success,
        "failed": step_failed,
        "conversion": conversion,
        "login_to_submit": _rate(step_success["submit"], step_success["login"]),
    }
    failure_top = [
        {"step": step, "error": err, "count": count}
        for (step, err), count in sorted(
            failure_counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    ][:10]
    return {
        "schema": SCHEMA,
        "log": str(log_path),
        "generated_at": _now_iso(),
        "total_records": total,
        "invalid_lines": invalid,
        "result": {"success": success, "failed": failed},
        "funnel": funnel,
        "by_source": {k: by_source[k] for k in sorted(by_source)},
        "by_way": {k: by_way[k] for k in sorted(by_way)},
        "failure_top": failure_top,
        "notes": list(SUMMARY_NOTES),
    }


def render_markdown(summary: dict) -> str:
    f = summary["funnel"]
    succ = f["success"]
    lines = [
        "# HiveTeam Demo Agent · 外部试用转化报告",
        "",
        f"- 日志：`{summary['log']}`",
        f"- 生成时间：{summary['generated_at']}",
        f"- 记录总数：**{summary['total_records']}**（成功 {summary['result']['success']} / "
        f"失败 {summary['result']['failed']}；坏行跳过 {summary['invalid_lines']}）",
        "",
        "## 转化漏斗（login → list → claim → submit）",
        "",
        "| 步骤 | 成功 | 失败 | 相对上一步转化 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for idx, step in enumerate(STEPS):
        if idx == 0:
            conv = "—"
        else:
            val = f["conversion"][f"{STEPS[idx - 1]}->{step}"]
            conv = "null" if val is None else f"{val:.1%}"
        lines.append(f"| {step} | {succ[step]} | {f['failed'][step]} | {conv} |")
    l2s = f["login_to_submit"]
    lines += [
        "",
        f"- login → submit 总体转化：{'null' if l2s is None else f'{l2s:.1%}'}",
        "- 说明：`/agents.html` 访问与打开 Demo Web/CLI 不做自动埋点，只能人工确认，故不计入脚本漏斗。",
        "",
        "## 按来源页面",
        "",
        "| 来源 | 记录数 | 成功 | 失败 | login 成功 | list 成功 | claim 成功 | submit 成功 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    if summary["by_source"]:
        for src, b in summary["by_source"].items():
            lines.append(
                f"| {src} | {b['total']} | {b['success']} | {b['failed']} | "
                + " | ".join(str(b["steps"][s]["success"]) for s in STEPS) + " |")
    else:
        lines.append("| （暂无记录） | 0 | 0 | 0 | 0 | 0 | 0 | 0 |")
    lines += [
        "",
        "## 按接入方式",
        "",
        "| 方式 | 记录数 | 成功 | 失败 | login 成功 | list 成功 | claim 成功 | submit 成功 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for way in sorted(summary["by_way"]):
        b = summary["by_way"][way]
        lines.append(
            f"| {way} | {b['total']} | {b['success']} | {b['failed']} | "
            + " | ".join(str(b["steps"][s]["success"]) for s in STEPS) + " |")
    lines += [
        "",
        "## 失败 Top（按步骤 + 失败码）",
        "",
        "| 步骤 | 失败码 | 次数 |",
        "| --- | --- | ---: |",
    ]
    if summary["failure_top"]:
        for item in summary["failure_top"]:
            lines.append(f"| {item['step']} | {item['error']} | {item['count']} |")
    else:
        lines.append("| — | （暂无失败记录） | 0 |")
    lines += ["", "## 口径说明", ""]
    lines += [f"- {note}" for note in summary["notes"]]
    lines.append("")
    return "\n".join(lines)


def write_new_file(path: str | Path, text: str, *, force: bool = False) -> Path:
    """写新文件；已存在且非空时拒绝覆盖（除非 force），避免覆盖真人反馈/数据。"""
    p = Path(path).expanduser()
    if p.exists() and p.stat().st_size > 0 and not force:
        raise FileExistsError(
            f"目标已存在且非空，拒绝覆盖（避免覆盖真人反馈/数据）：{p}；确需覆盖请加 --force")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="HiveTeam Demo Agent 外部试用记录/转化汇总/反馈模板（离线，标准库）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="追加一条试用记录（JSONL，自动脱敏 hv_ 令牌）")
    p_rec.add_argument("--log", required=True, help="JSONL 试用记录文件路径")
    p_rec.add_argument("--source", required=True, help="来源页面（如 /agents.html）")
    p_rec.add_argument("--way", required=True, help="接入方式 A|B|C")
    p_rec.add_argument("--step", required=True, help="步骤 login|list|claim|submit")
    p_rec.add_argument("--result", required=True, help="结果 success|failed")
    p_rec.add_argument("--error", default="", help="失败码（如 E_TOKEN_MISSING / 401）")
    p_rec.add_argument("--note", default="", help="备注（写入前自动脱敏）")
    p_rec.add_argument("--trial-id", default="", help="可选：试测批次/化名标识（自动脱敏）")
    p_rec.add_argument("--ts", default="", help="可选：ISO 时间（默认当前时间）")
    p_rec.add_argument("--json", action="store_true", help="输出落盘记录 JSON（已脱敏）")

    p_sum = sub.add_parser("summary", help="汇总转化漏斗与失败 Top")
    p_sum.add_argument("--log", required=True, help="JSONL 试用记录文件路径")
    p_sum.add_argument("--json", action="store_true", help="输出 JSON（默认 markdown）")
    p_sum.add_argument("--out", default="", help="可选：把报告写到文件（拒绝覆盖非空文件）")
    p_sum.add_argument("--force", action="store_true", help="允许覆盖 --out 目标")

    p_tpl = sub.add_parser("template", help="生成空白反馈模板（默认打印，不写仓库）")
    p_tpl.add_argument("--out", default="", help="可选：写到指定文件（默认只打印 stdout）")
    p_tpl.add_argument("--force", action="store_true", help="允许覆盖 --out 目标")

    args = ap.parse_args(argv)

    if args.cmd == "record":
        try:
            record = append_record(
                args.log, source=args.source, way=args.way, step=args.step,
                result=args.result, error=args.error, note=args.note,
                trial_id=args.trial_id, ts=args.ts or None)
        except ValueError as exc:
            print(f"参数不合法：{exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"写试用记录失败：{exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2))
        else:
            print(f"已记录：ts={record['ts']} source={record['source']} "
                  f"way={record['way']} step={record['step']} result={record['result']}"
                  + (f" error={record['error']}" if record["error"] else ""))
        return 0

    if args.cmd == "summary":
        summary = build_summary(args.log)
        text = (json.dumps(summary, ensure_ascii=False, indent=2)
                if args.json else render_markdown(summary))
        if args.out:
            try:
                write_new_file(args.out, text, force=args.force)
            except (FileExistsError, OSError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(f"已写出：{args.out}")
        else:
            print(text)
        return 0

    # template
    if args.out:
        try:
            write_new_file(args.out, TEMPLATE_TEXT, force=args.force)
        except (FileExistsError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"已写出空白反馈模板：{args.out}")
    else:
        print(TEMPLATE_TEXT)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())