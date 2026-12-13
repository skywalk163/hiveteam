# -*- coding: utf-8 -*-
"""T-0827：MCP 接口草案的机器契约。

钉四件事：
  1 清单（mcp/room_tools.json）本身合法；
  2 清单与文档双向对齐（文档里出现的工具名必须在清单里，清单里每个工具文档都有一行）；
  3 校验器真的会抓违规（改 signed、把 card_approve 放进 agent 组、删错误码）；
  4 复用方式判定有唯一结论（import hive_store，不复制、不子进程）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "mcp" / "room_tools.json"
DOC = ROOT / "docs" / "MCP接入.md"
VALIDATOR = ROOT / "scripts" / "validate_mcp_spec.py"

sys.path.insert(0, str(ROOT / "scripts"))
import validate_mcp_spec as v  # noqa: E402

SPEC = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
AGENT_TOOLS = {t["name"] for t in SPEC["tools"] if t["group"] == "agent"}
HUMAN_TOOLS = {t["name"] for t in SPEC["tools"] if t["group"] == "human-only"}


def run_validator(spec_path=None):
    cmd = [sys.executable, str(VALIDATOR)]
    if spec_path:
        cmd += ["--spec", str(spec_path)]
    return subprocess.run(cmd, cwd=str(ROOT), text=True, capture_output=True)


# ---------------------------------------------------------------- 清单本身


def test_spec_is_valid():
    r = run_validator()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "结论：PASS" in r.stdout
    assert "工具 11 个" in r.stdout or "工具 11" in r.stdout


def test_v0_tool_set_is_exactly_the_planned_ten():
    expected = {
        "hiveteam_whoami", "room_list", "room_get", "card_create", "card_claim",
        "card_submit", "card_block", "card_evidence", "card_await", "audit_tail",
    }
    assert AGENT_TOOLS == expected, "agent 可见工具集与计划 §4.2 不一致"
    assert HUMAN_TOOLS == {"card_approve"}


def test_writes_are_all_signed():
    for tool in SPEC["tools"]:
        if tool["mutates"]:
            assert tool["signed"] is True, tool["name"] + " 是写操作却没有签名"


def test_every_tool_has_scope_from_scope_table():
    known = {s["name"] for s in SPEC["scopes"]}
    for tool in SPEC["tools"]:
        assert set(tool["scopes"]) <= known, tool["name"]


def test_control_writes_are_not_exposed():
    names = {t["name"] for t in SPEC["tools"]}
    for verb in ("land", "close", "retry", "assign", "dispatch", "shelve", "unblock", "reopen"):
        assert not any(n == verb or n.endswith("_" + verb) for n in names), "外放了总控写操作：" + verb


def test_error_table_covers_the_cases_docs_promise():
    codes = {e["code"] for e in SPEC["errors"]}
    for need in ("E_NO_LEASE", "E_LEASE_HELD", "E_AGENT_MISMATCH", "E_SCOPE_DENIED",
                 "E_RELAY_UNAVAILABLE", "E_QUOTA_EXCEEDED", "E_HUMAN_ONLY"):
        assert need in codes, "缺错误码：" + need


# ---------------------------------------------------------------- 文档 ↔ 清单


def test_doc_mentions_every_tool():
    text = DOC.read_text(encoding="utf-8")
    for name in AGENT_TOOLS | HUMAN_TOOLS:
        assert "`%s`" % name in text, "文档没写这个工具：" + name


def test_every_documented_tool_row_exists():
    text = DOC.read_text(encoding="utf-8")
    for line in text.splitlines():
        if not line.startswith("| `"):
            continue
        name = line.split("`")[1]
        if name.startswith("E_"):
            continue
        if "/" in name or "." in name:  # 文档里也有「文件名表格」（配置片段、证据文件），不是工具行
            continue
        assert name in (AGENT_TOOLS | HUMAN_TOOLS), "文档里写了清单外工具：" + name


def test_doc_has_error_codes_from_spec():
    text = DOC.read_text(encoding="utf-8")
    for err in SPEC["errors"]:
        assert err["code"] in text, "文档缺错误码：" + err["code"]


def test_doc_states_identity_binding_and_reuse_decision():
    text = DOC.read_text(encoding="utf-8")
    assert "一个进程 = 一个身份" in text or "一个进程 = 一个 agent 身份" in text
    assert "结论：能 `import`" in text
    assert "hive_store" in text and "hive_store.Store" in text and "store.claim(" in text
    assert "不复制" in text
    assert "--allow-cli-fallback" in text, "CLI 兜底路径必须显式标注"


def test_doc_has_navigation_header():
    head = "\n".join(DOC.read_text(encoding="utf-8").splitlines()[:4])
    assert "读这份前先看" in head and "读完" in head


# ---------------------------------------------------------------- 校验器会抓违规


def _mutate(tmp_path, mutate):
    spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    mutate(spec)
    out = tmp_path / "spec.json"
    out.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    return out


def test_validator_catches_unsigned_write(tmp_path):
    def mutate(spec):
        for t in spec["tools"]:
            if t["name"] == "card_claim":
                t["signed"] = False
    r = run_validator(_mutate(tmp_path, mutate))
    assert r.returncode == 1
    assert "card_claim" in r.stdout
    assert "R4-signed-write" in r.stdout


def test_validator_catches_agent_visible_approve(tmp_path):
    def mutate(spec):
        for t in spec["tools"]:
            if t["name"] == "card_approve":
                t["group"] = "agent"
    r = run_validator(_mutate(tmp_path, mutate))
    assert r.returncode == 1
    assert "card_approve" in r.stdout


def test_validator_catches_empty_error_table(tmp_path):
    def mutate(spec):
        spec["errors"] = []
    r = run_validator(_mutate(tmp_path, mutate))
    assert r.returncode == 1
    assert "错误码表不能为空" in r.stdout


def test_validator_catches_unknown_scope(tmp_path):
    def mutate(spec):
        spec["tools"][0]["scopes"] = ["system:root"]
    r = run_validator(_mutate(tmp_path, mutate))
    assert r.returncode == 1
    assert "未登记的 scope" in r.stdout


def test_validator_catches_missing_required_property(tmp_path):
    def mutate(spec):
        for t in spec["tools"]:
            if t["name"] == "card_submit":
                t["input_schema"]["required"].append("token")
    r = run_validator(_mutate(tmp_path, mutate))
    assert r.returncode == 1
    assert "不在 properties" in r.stdout


def test_validator_catches_control_write(tmp_path):
    def mutate(spec):
        spec["tools"].append({
            "name": "card_land", "summary": "合入", "group": "agent",
            "mutates": True, "signed": True, "scopes": ["card:submit"],
            "input_schema": {"type": "object", "properties": {"tid": {"description": "卡号"}},
                             "required": ["tid"]},
        })
    r = run_validator(_mutate(tmp_path, mutate))
    assert r.returncode == 1
    assert "R8-control" in r.stdout


def test_cli_reports_counts_and_json():
    r = run_validator()
    assert "agent 可见 10" in r.stdout and "human-only 1" in r.stdout
    r2 = subprocess.run([sys.executable, str(VALIDATOR), "--json"], cwd=str(ROOT),
                        text=True, capture_output=True)
    doc = json.loads(r2.stdout)
    assert doc["ok"] is True
    assert doc["tools"] == 11
    assert doc["groups"]["agent"] == 10
    assert "card_approve" not in doc["agent_visible"]
