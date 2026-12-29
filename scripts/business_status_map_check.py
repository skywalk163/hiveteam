#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务状态映射表覆盖检查（T-1401）。

只读检查 `config/business-status-map.json`（或 --map / BUSINESS_STATUS_MAP 覆盖）：
  1. 结构：必需顶层键存在且类型正确，所有 text / 业务文案非空；
  2. 覆盖：Discovery 状态、卡片状态、阻塞原因、labels 等已知枚举都有映射；
  3. 可选 --hive-dir：扫协调仓 FDE 卡的 discovery_status / blocked_reason 实际值，
     映射表里没有对应映射的记入 unknown_values（WARN，不判失败）。

退出码：0 无问题（或有 WARN）；1 有缺覆盖 / 空值 / 结构错（仅在 --check 时）；2 参数或读文件错误。
只读：不修改映射表，也不评判文案好坏。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_MAP_PATH = ROOT_DIR / "config" / "business-status-map.json"

REQUIRED_TOP_KEYS = ("discovery_status", "card_states", "blocked_reasons", "blocked_default", "labels")

REQUIRED_DISCOVERY = ("unreferenced", "pending", "signed", "expired", "待访谈", "假设待验证", "已签字", "已转 Build")
REQUIRED_CARD_STATES = ("ready", "assigned", "running", "submitted", "done", "verified",
                        "closed", "merged", "blocked", "shelved")
REQUIRED_BLOCKED_REASONS = ("等待 Discovery 签字", "等待业务方确认规则", "依赖未满足", "外部阻塞")
REQUIRED_LABELS = ("verified", "pending_demo", "unknown", "needs_you", "out_of_scope", "changes", "acceptance")


def resolve_map_path(map_arg=None, env: dict | None = None) -> Path:
    """与 business_view.load_status_map 同优先级：显式 --map > BUSINESS_STATUS_MAP > 仓库默认。"""
    env = os.environ if env is None else env
    if map_arg:
        return Path(map_arg)
    env_path = (env.get("BUSINESS_STATUS_MAP") or "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_MAP_PATH


def _is_nonempty_str(val) -> bool:
    return isinstance(val, str) and bool(val.strip())


def check_map(data) -> dict:
    """结构 + 空值 + 覆盖检查。返回 {"errors": [...], "warnings": [...]}。"""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(data, dict):
        return {"errors": ["映射表顶层必须是 JSON 对象"], "warnings": []}

    for key in REQUIRED_TOP_KEYS:
        if key not in data:
            errors.append(f"缺少顶层键：{key}")

    def _check_str_map(section: str):
        table = data.get(section)
        if section in data and not isinstance(table, dict):
            errors.append(f"{section} 必须是对象")
            return
        if not isinstance(table, dict):
            return
        for k, v in table.items():
            if not isinstance(k, str) or not k.strip():
                errors.append(f"{section} 存在空键")
                continue
            if section in ("blocked_reasons", "blocked_default"):
                continue
            if not _is_nonempty_str(v):
                errors.append(f"{section}.{k} 文案为空或不是字符串")

    for section in ("discovery_status", "card_states", "labels"):
        _check_str_map(section)

    # blocked_reasons / blocked_default: {..."text": 非空, "needs_you": bool}
    def _check_blocked_entry(section: str, name: str, entry):
        if not isinstance(entry, dict):
            errors.append(f"{section}.{name} 必须是对象（含 text / needs_you）")
            return
        if "text" not in entry or not _is_nonempty_str(entry.get("text")):
            errors.append(f"{section}.{name}.text 为空或不是字符串")
        if "needs_you" not in entry or not isinstance(entry.get("needs_you"), bool):
            errors.append(f"{section}.{name}.needs_you 缺失或不是布尔值")

    blocked_reasons = data.get("blocked_reasons")
    if "blocked_reasons" in data:
        if not isinstance(blocked_reasons, dict):
            errors.append("blocked_reasons 必须是对象")
        else:
            for name, entry in blocked_reasons.items():
                _check_blocked_entry("blocked_reasons", name, entry)
    if "blocked_default" in data:
        _check_blocked_entry("blocked_default", "blocked_default", data.get("blocked_default"))

    # 覆盖检查（只在对应 section 类型正确时继续，避免重复报错）
    def _missing(section: str, required) -> list[str]:
        table = data.get(section)
        if not isinstance(table, dict):
            return []
        return [key for key in required if key not in table]

    for section, required in (
        ("discovery_status", REQUIRED_DISCOVERY),
        ("card_states", REQUIRED_CARD_STATES),
        ("blocked_reasons", REQUIRED_BLOCKED_REASONS),
        ("labels", REQUIRED_LABELS),
    ):
        miss = _missing(section, required)
        if miss:
            errors.append(f"{section} 缺覆盖：{', '.join(miss)}")

    return {"errors": errors, "warnings": warnings}


# --------------------------------------------------------------------------- #
# 协调仓 FDE 卡扫描（可选 --hive-dir）
# --------------------------------------------------------------------------- #
def _parse_frontmatter(text: str) -> dict:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fm: dict = {}
    key = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$", line)
        if m:
            key = m.group(1)
            val = m.group(2).strip().strip('"').strip("'")
            fm[key] = val
        elif key and line.startswith((" ", "\t", "-")):
            # 列表项（blocked_reason 等可能写成多行列表）
            item = line.strip()
            if item.startswith("- "):
                item = item[2:].strip().strip('"').strip("'")
            elif item.startswith("-"):
                continue
            if item:
                prev = fm.get(key)
                if isinstance(prev, list):
                    prev.append(item)
                elif prev:
                    fm[key] = [prev, item]
                else:
                    fm[key] = item
    return fm


def scan_hive_dir(hive_dir: Path | str) -> dict:
    """扫协调仓 tasks/ 下 FDE 卡（带 discovery_ref / discovery_status / business_outcome）的
    discovery_status 与 blocked_reason 实际取值。返回 {"discovery_status": [...], "blocked_reason": [...]}。"""
    result = {"discovery_status": set(), "blocked_reason": set()}
    root = Path(hive_dir)
    tasks_dir = root / "tasks"
    if not tasks_dir.is_dir():
        return {"discovery_status": [], "blocked_reason": []}
    for path in sorted(tasks_dir.rglob("*.md")):
        # 只扫正式任务卡（文件名 T-*.md），跳过 archive 里的归档卡？归档卡同样是 FDE 卡，一并纳入。
        if not re.match(r"^T-\d+\.md$", path.name):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm = _parse_frontmatter(text)
        is_fde = any(k in fm for k in ("discovery_ref", "discovery_status", "business_outcome"))
        if not is_fde:
            continue
        for field in ("discovery_status", "blocked_reason"):
            raw = fm.get(field)
            if not raw:
                continue
            vals = raw if isinstance(raw, list) else [raw]
            for v in vals:
                v = str(v).strip()
                if v:
                    result[field].add(v)
    return {k: sorted(v) for k, v in result.items()}


def run(map_arg=None, hive_dir=None, env: dict | None = None) -> dict:
    path = resolve_map_path(map_arg, env)
    report = {
        "ok": False,
        "map_path": str(path),
        "errors": [],
        "warnings": [],
        "unknown_values": {},
        "checked": {
            "discovery_status": list(REQUIRED_DISCOVERY),
            "card_states": list(REQUIRED_CARD_STATES),
            "blocked_reasons": list(REQUIRED_BLOCKED_REASONS),
            "labels": list(REQUIRED_LABELS),
        },
    }
    if not path.is_file():
        report["errors"].append(f"映射表不存在：{path}")
        return report
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report["errors"].append(f"映射表读取/解析失败：{path}（{exc}）")
        return report

    res = check_map(data)
    report["errors"] = res["errors"]
    report["warnings"] = res["warnings"]

    if hive_dir:
        values = scan_hive_dir(hive_dir)
        unknown = {}
        mapping = data if isinstance(data, dict) else {}
        ds_map = mapping.get("discovery_status") if isinstance(mapping.get("discovery_status"), dict) else {}
        br_map = mapping.get("blocked_reasons") if isinstance(mapping.get("blocked_reasons"), dict) else {}
        unknown_ds = [v for v in values.get("discovery_status", []) if v not in ds_map]
        unknown_br = [v for v in values.get("blocked_reason", []) if v not in br_map]
        if unknown_ds:
            unknown["discovery_status"] = unknown_ds
        if unknown_br:
            unknown["blocked_reason"] = unknown_br
        report["unknown_values"] = unknown
        report["hive_dir"] = str(hive_dir)
        for field, vals in unknown.items():
            for v in vals:
                report["warnings"].append(f"映射表未覆盖的 {field} 取值：{v}")

    report["ok"] = not report["errors"]
    return report


def _format_text(report: dict) -> str:
    lines = []
    status = "OK" if report.get("ok") else "FAIL"
    lines.append(f"[{status}] 映射表：{report.get('map_path')}")
    for err in report.get("errors", []):
        lines.append(f"  ERROR: {err}")
    for warn in report.get("warnings", []):
        lines.append(f"  WARN: {warn}")
    if not report.get("errors") and not report.get("warnings"):
        lines.append("  结构与覆盖检查通过（无缺覆盖 / 空值 / 结构错）")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="业务状态映射表覆盖检查（只读）")
    parser.add_argument("--map", default=None, help="映射表路径（默认 config/business-status-map.json）")
    parser.add_argument("--hive-dir", default=None, help="协调仓目录：扫 FDE 卡实际取值，报告未覆盖值（WARN）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出 JSON")
    parser.add_argument("--check", action="store_true", help="有问题（缺覆盖 / 空值 / 结构错）时 exit 1")
    args = parser.parse_args(argv)

    report = run(args.map, args.hive_dir)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(_format_text(report))
    if args.check and not report.get("ok"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())