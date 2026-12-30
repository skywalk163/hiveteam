# -*- coding: utf-8 -*-
"""T-1570 验收：部署与发布核验 v0.6（incremental.sh 闭包 + post_release_verify 新检查 + 上线清单）。"""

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


def test_v06_business_ops_in_files_and_targets():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    rel = "scripts/business_ops.py"
    assert rel in files, "FILES 漏了 v0.6 新增运行时模块 scripts/business_ops.py"
    assert targets.get(rel) == ["$API_DIR/scripts/business_ops.py"], targets.get(rel)
    for keep in ("scripts/dashboard_api.py", "scripts/business_view.py",
                 "scripts/business_share.py", "scripts/business_notify.py",
                 "scripts/business_audit_prune.py", "scripts/business_openapi.py",
                 "web/dashboard.html"):
        assert keep in files and keep in targets, f"既有 FILES/落点丢失：{keep}"


def test_dashboard_import_closure_covered():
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
    assert "business_ops" in seen, "dashboard_api 闭包未包含 business_ops"
    files = _parse_files(SH.read_text(encoding="utf-8"))
    for mod in sorted(seen - {"dashboard_api"}):
        assert f"scripts/{mod}.py" in files, f"FILES 漏了 dashboard_api 依赖 scripts/{mod}.py"


def test_incremental_shell_syntax():
    assert shutil.which("bash")
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    text = SH.read_text(encoding="utf-8")
    assert re.search(r"^\s*DRY_RUN=1\b", text, re.M)
    assert text.count("FILES=(") == 1 and text.count("targets_for() {") == 1


def test_post_release_verify_v06_checks_green(tmp_path):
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
    assert by_name["business_ops"]["ok"] is True
    assert "hiveteam.business-ops/v1" in by_name["business_ops"]["detail"]
    assert by_name["business_share_tokens"]["ok"] is True
    assert "hiveteam.business-share-tokens/v1" in by_name["business_share_tokens"]["detail"]
    assert by_name["business_audit_stats"]["ok"] is True
    assert "hiveteam.business-audit-stats/v1" in by_name["business_audit_stats"]["detail"]


def test_post_release_verify_v06_missing_turns_red(tmp_path):
    for flag, check_name in (("business_ops", "business_ops"),
                             ("business_share_tokens", "business_share_tokens"),
                             ("business_audit_stats", "business_audit_stats")):
        report = tmp_path / (flag + ".json")
        state = prv.StubState(commit=COMMIT, tid=TID, **{flag: False})
        with prv.start_stub(state) as base:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--base", base, "--expect-commit", COMMIT,
                 "--tid", TID, "--json", str(report)],
                capture_output=True, text=True, timeout=180)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        by_name = {c["name"]: c for c in json.loads(report.read_text(encoding="utf-8"))["checks"]}
        assert by_name[check_name]["ok"] is False
        assert "404" in by_name[check_name]["detail"]


def test_check_v06_direct_fail_reasons(monkeypatch):
    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (500, "boom"))
    for fn in (prv.check_business_ops, prv.check_business_share_tokens,
               prv.check_business_audit_stats):
        assert fn("http://x")["ok"] is False
    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (200, '{"schema":"wrong/v0"}'))
    assert "schema" in prv.check_business_ops("http://x")["detail"]


def test_selftest_includes_v06_cases():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout
    for token in ("/api/business/ops 缺失", "/api/business/share/tokens 缺失",
                  "/api/business/audit/stats 缺失"):
        assert token in proc.stdout


def test_release_doc_covers_v06_items():
    text = DOC.read_text(encoding="utf-8")
    for token in ("scripts/business_ops.py", "$API_DIR/scripts/business_ops.py",
                  "/api/business/ops", "/api/business/share/tokens",
                  "/api/business/audit/stats", "hiveteam.business-ops/v1",
                  "hiveteam.business-share-tokens/v1", "hiveteam.business-audit-stats/v1",
                  "business_ops", "business_share_tokens", "business_audit_stats",
                  "/api/business/audit/export?format=jsonl&include_chain=1",
                  "/api/business/cards/export?format=csv",
                  "/api/business/history/diff", "dead-letter list",
                  "test_T1570_deploy_v06.py"):
        assert token in text, f"上线清单缺少 v0.6 项：{token}"
