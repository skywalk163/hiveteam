#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验客户端配置片段（T-0829）：能判对错，不靠人眼。

规则：
  R1 是合法 JSON，且有 `mcpServers`（MCP 客户端通用键）；
  R2 每个 server 要么 stdio（`command` + `args`）要么 http（`transport: http` + `url`）；
  R3 stdio 的 args 里必须出现 `room_server.py`；
  R4 不许出现绝对路径（`/Users/`、`/home/`、`C:\\`）——配置片段只放占位符；
  R5 不许出现真实密钥/token：`nsec1…`、32 位以上连续 hex、20 位以上连续字母数字；
  R6 占位符必须是 `<...>` 形式（`<TOKEN>`、`<KEY_FILE_PATH>` 之类）；
  R7 有 env 时必须带 `HIVETEAM_TOKEN` 与 `HIVE_DIR` 两个占位键。

用法：
    python3 scripts/mcp_config_check.py examples/mcp/config/*.json
    python3 scripts/mcp_config_check.py --json examples/mcp/config/claude_desktop.json
退出码：0 全通过；1 有违规；2 用法错误。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PLACEHOLDER = re.compile(r"^<[A-Z0-9_]+>$")
ABS_PATH = re.compile(r"(/Users/|/home/|/root/|/private/|[A-Za-z]:\\\\)")
HEX_BLOB = re.compile(r"\b[0-9a-fA-F]{32,}\b")
ALNUM_BLOB = re.compile(r"\b[A-Za-z0-9_\-]{24,}\b")
NSEC = re.compile(r"nsec1[0-9a-z]{10,}", re.I)


def check_one(path: Path) -> list[str]:
    bad: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return ["R1 不是合法 JSON：%s" % exc]
    if not isinstance(data, dict) or "mcpServers" not in data:
        bad.append("R1 缺 mcpServers")
        return bad
    servers = data["mcpServers"]
    if not isinstance(servers, dict) or not servers:
        bad.append("R1 mcpServers 为空")
        return bad

    raw = path.read_text(encoding="utf-8")
    if NSEC.search(raw):
        bad.append("R5 出现 nsec 私钥")
    if ABS_PATH.search(raw):
        bad.append("R4 出现绝对路径")
    for blob in HEX_BLOB.findall(raw):
        bad.append("R5 出现疑似真实十六进制密钥：%s…" % blob[:8])
    for blob in ALNUM_BLOB.findall(raw):
        if "<" in blob or ">" in blob:
            continue
        bad.append("R5 出现疑似真实 token：%s…" % blob[:8])

    for name, entry in servers.items():
        if not isinstance(entry, dict):
            bad.append("R2 %s 不是对象" % name)
            continue
        if entry.get("transport") == "http":
            if not str(entry.get("url") or ""):
                bad.append("R2 %s 是 http 但缺 url" % name)
            url = str(entry.get("url") or "")
            if "<" not in url:
                bad.append("R6 %s 的 url 没有占位符" % name)
            continue
        if "command" not in entry or "args" not in entry:
            bad.append("R2 %s 既不是 http 也没有 command/args" % name)
            continue
        args = [str(a) for a in (entry.get("args") or [])]
        if not any("room_server.py" in a for a in args):
            bad.append("R3 %s 的 args 里没有 room_server.py" % name)
        if not PLACEHOLDER.match(str(entry.get("command") or "")):
            bad.append("R6 %s 的 command 应为 <PYTHON> 这样的占位符" % name)
        env = entry.get("env") or {}
        if env:
            for key in ("HIVETEAM_TOKEN", "HIVE_DIR"):
                if key not in env:
                    bad.append("R7 %s 的 env 缺 %s" % (name, key))
                elif not PLACEHOLDER.match(str(env[key])):
                    bad.append("R6 %s 的 env.%s 应为 <...> 占位符" % (name, key))
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="校验 MCP 客户端配置片段")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not args.files:
        print("给至少一个配置文件", file=sys.stderr)
        return 2

    report = []
    failed = 0
    for raw in args.files:
        path = Path(raw)
        if not path.exists():
            failed += 1
            report.append({"file": str(path), "ok": False, "problems": ["文件不存在"]})
            continue
        problems = check_one(path)
        failed += 1 if problems else 0
        report.append({"file": str(path), "ok": not problems, "problems": problems})

    if args.json:
        print(json.dumps({"ok": failed == 0, "files": report}, ensure_ascii=False, indent=2))
    else:
        for row in report:
            print("%s %s" % ("PASS" if row["ok"] else "FAIL", row["file"]))
            for problem in row["problems"]:
                print("  - " + problem)
        print("结论：%s（%d/%d 通过）" % ("PASS" if failed == 0 else "FAIL",
                                        len(report) - failed, len(report)))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
