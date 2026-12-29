# -*- coding: utf-8 -*-
"""T-1466 验收：部署与发布核验 v0.4（deploy FILES 闭包 + post_release_verify business_health + 上线清单）。"""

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


def _closure():
    local = {p.stem for p in SCRIPTS.glob("*.py")}
    seen: dict[str, dict] = {}
    queue = ["dashboard_api"]
    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        tree = ast.parse((SCRIPTS / f"{cur}.py").read_text(encoding="utf-8"))
        top_nodes = set()
        for node in tree.body:
            top_nodes.update(ast.walk(node))
        top, lazy = set(), set()
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                if name in local:
                    (top if node in top_nodes else lazy).add(name)
        seen[cur] = {"top": top, "lazy": lazy}
        for dep in sorted(top | lazy):
            if dep not in seen:
                queue.append(dep)
    return seen


def test_dashboard_closure_in_files_and_targets():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    closure = _closure()
    required = set(closure) - {"dashboard_api"}
    assert "business_view" in required and "business_snapshot" in required
    for mod in sorted(required):
        rel = f"scripts/{mod}.py"
        assert rel in files, f"FILES 漏了 dashboard_api 本地依赖 {rel}"
        assert targets.get(rel) == [f"$API_DIR/scripts/{mod}.py"], (rel, targets.get(rel))


def test_v04_files_and_existing_preserved():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    # v0.4 运维清理脚本必须随发布落盘
    assert "scripts/business_audit_prune.py" in files
    assert targets.get("scripts/business_audit_prune.py") == [
        "$API_DIR/scripts/business_audit_prune.py"]
    for rel in (
        "scripts/dashboard_api.py", "scripts/business_view.py",
        "scripts/business_share.py", "scripts/business_snapshot.py",
        "scripts/business_notify.py", "config/tenants.json",
        "config/business-status-map.json", "contracts/proposal.schema.json",
        "web/dashboard.html", "web/build-info.json",
    ):
        assert rel in files and rel in targets, f"既有 FILES/落点丢失：{rel}"
    assert targets["web/dashboard.html"] == [
        "$WEB_DIR/dashboard.html", "$API_WEB_DIR/dashboard.html"]
    assert targets["config/tenants.json"] == ["$API_DIR/config/tenants.json"]


def test_incremental_shell_syntax_and_defaults():
    assert shutil.which("bash"), "本机缺 bash"
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    text = SH.read_text(encoding="utf-8")
    assert re.search(r"^\s*DRY_RUN=1\b", text, re.M)
    for fn in ("install_files() {", "snapshot() {", "do_rollback() {"):
        start = text.index(fn)
        body = text[start:text.index("\n}", start)]
        assert "mkdir -p" in body, f"{fn} 缺少 mkdir -p"


def test_selftest_includes_business_health_red_and_warn_green():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout
    assert "business/health 缺失" in proc.stdout
    assert "business/health warn 仍算通过" in proc.stdout


def test_report_checks_include_business_health_and_warn_passes(tmp_path):
    report = tmp_path / "report.json"
    state = prv.StubState(commit=COMMIT, tid=TID, business_health_status="warn")
    with prv.start_stub(state) as base:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--base", base, "--expect-commit", COMMIT,
             "--tid", TID, "--json", str(report)],
            capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is True
    names = [c["name"] for c in data["checks"]]
    assert "business_health" in names
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["business_health"]["ok"] is True
    assert "status='warn'" in by_name["business_health"]["detail"]
    assert "hiveteam.business-health/v1" in by_name["business_health"]["detail"]


def test_missing_business_health_turns_red(tmp_path):
    report = tmp_path / "report.json"
    state = prv.StubState(commit=COMMIT, tid=TID, business_health=False)
    with prv.start_stub(state) as base:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--base", base, "--expect-commit", COMMIT,
             "--tid", TID, "--json", str(report)],
            capture_output=True, text=True, timeout=180)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["ok"] is False
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["business_health"]["ok"] is False
    assert "404" in by_name["business_health"]["detail"]


def test_check_business_health_schema_and_status_structure(monkeypatch):
    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (
        200, json.dumps({"schema": "wrong/v1", "status": "ok"})))
    bad_schema = prv.check_business_health("http://x", "fde-v03")
    assert bad_schema["ok"] is False and "schema" in bad_schema["detail"]

    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (
        200, json.dumps({"schema": "hiveteam.business-health/v1"})))
    missing_status = prv.check_business_health("http://x", "fde-v03")
    assert missing_status["ok"] is False and "status" in missing_status["detail"]

    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (200, "not-json"))
    bad_json = prv.check_business_health("http://x", "fde-v03")
    assert bad_json["ok"] is False and "不是 JSON" in bad_json["detail"]


def test_release_checklist_covers_v04():
    text = DOC.read_text(encoding="utf-8")
    for token in (
        "上线前", "部署", "上线后", "回滚",
        "business_health", "hiveteam.business-health/v1",
        "scripts/business_audit_prune.py", "$API_DIR/scripts/business_audit_prune.py",
        "HIVE_BUSINESS_REPORTS_DIR", "HIVE_BUSINESS_SHARE_AUDIT",
        "/api/business/health", "/api/tenants", "/api/business/history",
        "/api/business/audit/export", "/api/business/card", "/api/business/share/stats",
        "business_browser_e2e.py --allow-skip --json",
    ):
        assert token in text, f"上线清单缺少：{token}"
