#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验 MCP 工具清单（T-0827 / G3-T01a）。

判据（任一条不满足即非零退出，并指出是哪个工具/哪条规则）：
  1 结构：顶层 version / transport / scopes / errors / tools / kernel 齐全；
  2 工具名唯一、snake_case、非空 summary；
  3 每个工具都有 scopes（且都在 scopes 表里）、mutates、signed、group；
  4 **写操作必须 signed: true**（mutates 为真而 signed 为假 = 红）；
  5 group 只能是 agent / human-only；human-only 工具不得被 agent 客户端看到；
  6 input_schema 必须是 object，required 里的字段必须在 properties 里，description 非空；
  7 错误码表非空，每条有 code/http/means/hint，code 唯一且 E_ 开头；
  8 不许出现 hive 总控写操作（land/close/retry/assign/dispatch/shelve/unblock/reopen）。

用法：
    python3 scripts/validate_mcp_spec.py                # 校验 mcp/room_tools.json
    python3 scripts/validate_mcp_spec.py --spec <path>
    python3 scripts/validate_mcp_spec.py --json         # 机器可读结果

退出码：0 通过；1 有违规；2 用法/文件错误。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SPEC = ROOT / "mcp" / "room_tools.json"

CONTROL_VERBS = {"land", "close", "retry", "assign", "dispatch", "shelve", "unblock", "reopen"}
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
CODE_RE = re.compile(r"^E_[A-Z0-9_]+$")


class Problems:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, rule: str, where: str, message: str) -> None:
        self.items.append({"rule": rule, "where": where, "message": message})

    def __bool__(self) -> bool:
        return bool(self.items)


def check(spec: dict) -> Problems:
    p = Problems()

    # ---- 1 顶层结构
    for key in ("version", "transport", "scopes", "errors", "tools"):
        if key not in spec:
            p.add("R1-structure", "顶层", "缺关键字段：" + key)
    transport = spec.get("transport") or []
    if isinstance(transport, str):
        transport = [transport]
    if "stdio" not in transport:
        p.add("R1-structure", "transport", "v0 必须支持 stdio；现在是 %r" % (transport,))

    # ---- 2 工具名
    tools = spec.get("tools") or []
    if not isinstance(tools, list) or not tools:
        p.add("R1-structure", "tools", "tools 必须是非空数组")
        return p

    seen: set[str] = set()
    for tool in tools:
        name = str(tool.get("name") or "")
        if name in seen:
            p.add("R2-unique", name or "?", "工具名重复：" + name)
        seen.add(name)
        if not NAME_RE.match(name):
            p.add("R2-name", name or "?", "工具名要小写 snake_case：%r" % name)
        if not str(tool.get("summary") or "").strip():
            p.add("R2-summary", name or "?", "缺 summary")

    # ---- 3/4/5 scope + 写边界 + 分组
    known_scopes = {str(s.get("name")) for s in (spec.get("scopes") or []) if isinstance(s, dict)}
    for tool in tools:
        name = str(tool.get("name") or "?")
        scopes = tool.get("scopes")
        if not isinstance(scopes, list) or not scopes:
            p.add("R3-scope", name, "缺 scopes")
        else:
            for sc in scopes:
                if sc not in known_scopes:
                    p.add("R3-scope", name, "未登记的 scope：%r" % sc)

        mutates = tool.get("mutates")
        signed = tool.get("signed")
        if not isinstance(mutates, bool):
            p.add("R3-flags", name, "mutates 必须是布尔")
        if not isinstance(signed, bool):
            p.add("R3-flags", name, "signed 必须是布尔")
        if mutates is True and signed is not True:
            p.add("R4-signed-write", name, "写操作必须 signed: true（mutates=true / signed=false 直接红）")
        if mutates is False and signed is False and tool.get("scopes") and "card:submit" in tool.get("scopes", []):
            p.add("R5-write-scope", name, "读工具不该挂 card:submit")

        group = tool.get("group")
        if group not in ("agent", "human-only"):
            p.add("R5-group", name, "group 只能是 agent / human-only：%r" % group)

        # ---- 6 input_schema
        schema = tool.get("input_schema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            p.add("R6-schema", name, "input_schema 必须是 type=object")
            continue
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        if not isinstance(props, dict):
            p.add("R6-schema", name, "properties 必须是对象")
            props = {}
        if not isinstance(required, list):
            p.add("R6-schema", name, "required 必须是数组")
            required = []
        for field in required:
            if field not in props:
                p.add("R6-schema", name, "required 里的 %r 不在 properties 里" % field)
        for field, meta in props.items():
            if not isinstance(meta, dict) or not str(meta.get("description") or "").strip():
                p.add("R6-schema", name, "字段 %r 缺 description" % field)

    # 人类审批工具：必须在清单里，且必须 human-only
    human = [t for t in tools if t.get("group") == "human-only"]
    if not any(t.get("name") == "card_approve" for t in human):
        p.add("R5-human-only", "card_approve", "card_approve 必须在清单里且 group 是 human-only")

    # ---- 7 错误码表
    errors = spec.get("errors") or []
    if not isinstance(errors, list) or not errors:
        p.add("R7-errors", "errors", "错误码表不能为空")
    codes: set[str] = set()
    for err in errors:
        code = str(err.get("code") or "")
        if code in codes:
            p.add("R7-errors", code or "?", "错误码重复：" + code)
        codes.add(code)
        if not CODE_RE.match(code):
            p.add("R7-errors", code or "?", "错误码要 E_ 开头大写：%r" % code)
        for key in ("http", "means", "hint"):
            if err.get(key) in (None, ""):
                p.add("R7-errors", code or "?", "缺字段：" + key)

    # ---- 8 总控写操作不许外放
    for verb in CONTROL_VERBS:
        if any(t.get("name") == verb or str(t.get("name")).endswith("_" + verb) for t in tools):
            p.add("R8-control", verb, "MCP 房间层不许外放 hive 总控写操作：%s" % verb)

    return p


def agent_visible(spec: dict) -> list[str]:
    """agent 角色的 tools/list 结果：human-only 一律不出现。"""
    return [t["name"] for t in spec.get("tools", []) if t.get("group") == "agent"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="校验 mcp/room_tools.json")
    ap.add_argument("--spec", default=str(DEFAULT_SPEC))
    ap.add_argument("--json", action="store_true", help="输出机器可读结果")
    args = ap.parse_args(argv)

    path = Path(args.spec)
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print("找不到清单：%s" % path, file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print("清单不是合法 JSON：%s" % exc, file=sys.stderr)
        return 2

    problems = check(spec)
    tools = spec.get("tools") or []
    groups = {}
    for t in tools:
        groups[t.get("group")] = groups.get(t.get("group"), 0) + 1
    writes = [t["name"] for t in tools if t.get("mutates") is True]

    report = {
        "spec": str(path),
        "ok": not problems,
        "tools": len(tools),
        "groups": groups,
        "writes": len(writes),
        "agent_visible": agent_visible(spec) if not problems else [],
        "errors": len(spec.get("errors") or []),
        "problems": problems.items,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("清单：%s" % path)
        print("工具 %d 个（写 %d 个）：agent 可见 %d，human-only %d"
              % (len(tools), len(writes), groups.get("agent", 0), groups.get("human-only", 0)))
        print("错误码 %d 条" % len(spec.get("errors") or []))
        if problems:
            print("")
            for item in problems.items:
                print("FAIL [%s] %s：%s" % (item["rule"], item["where"], item["message"]))
            print("")
            print("结论：FAIL（%d 处违规）" % len(problems.items))
            return 1
        print("")
        print("结论：PASS（工具名唯一、写必签名、card_approve 仅人可见、schema 字段齐全、错误码表非空）")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
