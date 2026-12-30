# -*- coding: utf-8 -*-
"""T-1628 验收：部署闭包补齐外网网关文件 + post_release_verify agent_gateway 检查。"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SH = ROOT / "deploy" / "incremental.sh"
DOC = ROOT / "docs" / "业务视图-上线清单.md"
SCRIPT = SCRIPTS / "post_release_verify.py"
sys.path.insert(0, str(SCRIPTS))

import post_release_verify as prv  # noqa: E402

COMMIT = "a1b2c3d4e5f6"
TID = "T-0890"


def _parse_files(text: str) -> list[str]:
    m = re.search(r"FILES=\((.*?)\)\s*\n", text, re.S)
    assert m, "deploy/incremental.sh 里找不到 FILES=(...)"
    tokens: list[str] = []
    for raw_line in m.group(1).splitlines():
        line = raw_line.split("#", 1)[0]
        tokens.extend(line.split())
    return tokens


def _parse_targets(text: str) -> dict[str, list[str]]:
    m = re.search(r"targets_for\(\)\s*\{(.*?)\n\}", text, re.S)
    assert m, "deploy/incremental.sh 里找不到 targets_for()"
    out: dict[str, list[str]] = {}
    for line in m.group(1).splitlines():
        lm = re.match(r"^\s*([A-Za-z0-9_./-]+)\)\s*(.+?)\s*;;", line)
        if not lm or lm.group(1) == "*":
            continue
        printf_m = re.search(r"printf\s+'%s\\n'\s+(.+)$", lm.group(2))
        assert printf_m, line
        out[lm.group(1)] = re.findall(r'"([^"]+)"', printf_m.group(1))
    return out


def test_deploy_closure_includes_agent_gateway_files():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    for rel in ("scripts/agent_gateway.py",
                "scripts/agent_gateway_cli.py",
                "scripts/agent_demo_client.py"):
        assert rel in files, f"FILES 漏了 v0.7 文件：{rel}"
        assert targets.get(rel) == ["$API_DIR/scripts/" + Path(rel).name], (
            rel, targets.get(rel))
    # 既有部署项保持
    for keep in ("scripts/dashboard_api.py", "scripts/business_ops.py",
                 "scripts/agent_inbox.py", "scripts/agent_token.py",
                 "web/dashboard.html"):
        assert keep in files and keep in targets
    assert "T-1628" in text
    assert text.count("FILES=(") == 1 and text.count("targets_for() {") == 1


def test_deploy_script_syntax_and_dashboard_gateway_import_closure():
    assert shutil.which("bash"), "本机缺 bash"
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True,
                          timeout=30)
    assert proc.returncode == 0, proc.stderr
    local = {p.stem for p in SCRIPTS.glob("*.py")}
    seen: set[str] = set()
    queue = ["dashboard_api"]
    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        tree = ast.parse((SCRIPTS / f"{cur}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in local and name not in seen:
                    queue.append(name)
    assert "agent_gateway" in seen, "dashboard_api 闭包未包含 agent_gateway"
    files = _parse_files(SH.read_text(encoding="utf-8"))
    for mod in sorted(seen - {"dashboard_api"}):
        assert f"scripts/{mod}.py" in files, f"FILES 漏了 dashboard_api 依赖 scripts/{mod}.py"


def test_post_release_verify_green_contains_agent_gateway(tmp_path):
    report = tmp_path / "report.json"
    state = prv.StubState(commit=COMMIT, tid=TID)
    with prv.start_stub(state) as base:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--base", base, "--expect-commit", COMMIT,
             "--tid", TID, "--json", str(report)],
            capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is True
    by_name = {c["name"]: c for c in data["checks"]}
    chk = by_name["agent_gateway"]
    assert chk["ok"] is True
    assert "/api/agent/tasks 401" in chk["detail"]
    assert "/api/agent/admin/submissions 401" in chk["detail"]
    assert "hiveteam.agent.error/v1" in chk["detail"]


def test_agent_gateway_red_cases_when_auth_boundary_missing(tmp_path):
    for flag, path in (("agent_gateway", "/api/agent/tasks"),
                       ("agent_admin_gateway", "/api/agent/admin/submissions")):
        report = tmp_path / f"{flag}.json"
        state = prv.StubState(commit=COMMIT, tid=TID, **{flag: False})
        with prv.start_stub(state) as base:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--base", base, "--expect-commit", COMMIT,
                 "--tid", TID, "--json", str(report)],
                capture_output=True, text=True, timeout=180)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        data = json.loads(report.read_text(encoding="utf-8"))
        by_name = {c["name"]: c for c in data["checks"]}
        chk = by_name["agent_gateway"]
        assert chk["ok"] is False
        assert path in chk["detail"]
        assert "200" in chk["detail"]


def test_check_agent_gateway_direct_fail_reasons(monkeypatch):
    # admin 无令牌返回 403 且错误 schema 合法 → 允许通过（401/403 均可）
    def ok_403(url, accept=None, timeout=20.0):
        if "/api/agent/tasks" in url:
            return 401, json.dumps({"schema": "hiveteam.agent.error/v1", "code": 401,
                                    "error": "missing_token"})
        if "/api/agent/admin/submissions" in url:
            return 403, json.dumps({"schema": "hiveteam.agent.error/v1", "code": 403,
                                    "error": "insufficient_scope"})
        return 404, "not found"

    monkeypatch.setattr(prv, "http_get", ok_403)
    res = prv.check_agent_gateway("http://x")
    assert res["name"] == "agent_gateway" and res["ok"] is True
    assert "403" in res["detail"] and "insufficient_scope" in res["detail"]

    # tasks 放行 200 → 红
    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (200, '{"tasks": []}'))
    res = prv.check_agent_gateway("http://x")
    assert res["ok"] is False and "期望 401" in res["detail"]

    # tasks 401 但不是错误 schema → 红
    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (
        401, json.dumps({"error": "missing_token"})))
    res = prv.check_agent_gateway("http://x")
    assert res["ok"] is False and "schema 不符" in res["detail"]

    # tasks 401 但响应非 JSON → 红
    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (401, "Unauthorized"))
    res = prv.check_agent_gateway("http://x")
    assert res["ok"] is False and "不是 JSON" in res["detail"]

    # admin 404 → 红
    def admin_404(url, accept=None, timeout=20.0):
        if "/api/agent/tasks" in url:
            return 401, json.dumps({"schema": "hiveteam.agent.error/v1", "code": 401,
                                    "error": "missing_token"})
        return 404, "not found"

    monkeypatch.setattr(prv, "http_get", admin_404)
    res = prv.check_agent_gateway("http://x")
    assert res["ok"] is False and "/api/agent/admin/submissions" in res["detail"]
    assert "期望 401 或 403" in res["detail"]

    # admin 403 但错误 schema 不符 → 红
    def admin_bad_schema(url, accept=None, timeout=20.0):
        if "/api/agent/tasks" in url:
            return 401, json.dumps({"schema": "hiveteam.agent.error/v1", "code": 401,
                                    "error": "missing_token"})
        return 403, json.dumps({"schema": "wrong/v0", "error": "forbidden"})

    monkeypatch.setattr(prv, "http_get", admin_bad_schema)
    res = prv.check_agent_gateway("http://x")
    assert res["ok"] is False and "schema 不符" in res["detail"]


def test_selftest_includes_agent_gateway_cases():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout
    assert "agent_gateway 无令牌竟放行 tasks" in proc.stdout
    assert "agent_gateway admin 无令牌竟放行" in proc.stdout


def test_release_doc_covers_v07_items():
    text = DOC.read_text(encoding="utf-8")
    for token in (
        "agent_gateway.py", "agent_gateway_cli.py", "agent_demo_client.py",
        "$API_DIR/scripts/agent_gateway.py",
        "$API_DIR/scripts/agent_gateway_cli.py",
        "$API_DIR/scripts/agent_demo_client.py",
        "/api/agent/tasks", "/api/agent/admin/submissions",
        "hiveteam.agent.error/v1", "agent_gateway",
        "HIVE_AGENT_TOKENS_FILE", "HIVE_AGENT_RUNTIME_DIR",
        "HIVE_BUSINESS_SHARE_AUDIT", "401", "403",
        "selftest", "--selftest", "test_T1628_deploy_v07.py",
        "v0.7 回滚注意",
    ):
        assert token in text, f"上线清单缺少 v0.7 项：{token}"
