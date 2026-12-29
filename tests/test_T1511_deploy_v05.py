# -*- coding: utf-8 -*-
"""T-1511 验收：部署与发布核验 v0.5（incremental.sh 文件闭包 + post_release_verify 新检查 + 上线清单）。"""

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


def test_v05_openapi_in_files_and_targets():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    rel = "scripts/business_openapi.py"
    assert rel in files, "FILES 漏了 v0.5 新增运行时模块 scripts/business_openapi.py"
    assert targets.get(rel) == ["$API_DIR/scripts/business_openapi.py"], targets.get(rel)
    # 既有项保持
    for keep in ("scripts/dashboard_api.py", "scripts/business_view.py",
                 "scripts/business_share.py", "scripts/business_notify.py",
                 "scripts/business_audit_prune.py", "web/dashboard.html"):
        assert keep in files and keep in targets, f"既有 FILES/落点丢失：{keep}"


def test_dashboard_import_closure_still_covered():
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
    assert "business_openapi" in seen, "dashboard_api 闭包未包含 business_openapi（接口可能未接线）"
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    for mod in sorted(seen - {"dashboard_api"}):
        assert f"scripts/{mod}.py" in files, f"FILES 漏了 dashboard_api 依赖 scripts/{mod}.py"


def test_incremental_shell_syntax_and_defaults():
    assert shutil.which("bash"), "本机缺 bash"
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    text = SH.read_text(encoding="utf-8")
    assert re.search(r"^\s*DRY_RUN=1\b", text, re.M)
    assert text.count("FILES=(") == 1 and text.count("targets_for() {") == 1


def test_post_release_verify_green_contains_new_checks(tmp_path):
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
    assert by_name["business_openapi"]["ok"] is True
    assert "openapi" in by_name["business_openapi"]["detail"]
    assert by_name["business_audit_chain"]["ok"] is True
    assert "hiveteam.business-audit-chain/v1" in by_name["business_audit_chain"]["detail"]


def test_missing_openapi_or_audit_chain_turns_red(tmp_path):
    for flag, check_name in (("business_openapi", "business_openapi"),
                             ("business_audit_chain", "business_audit_chain")):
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
        assert by_name[check_name]["ok"] is False
        assert "404" in by_name[check_name]["detail"]


def test_check_new_functions_direct_fail_reasons(monkeypatch):
    def fake_http(url, accept=None, timeout=20.0):
        if "/api/business/openapi" in url:
            return 200, json.dumps({"info": {"version": "0.5.0"}})
        if "/api/business/audit/verify" in url:
            return 200, json.dumps({"schema": "wrong/v0", "ok": True})
        return 404, "not found"

    monkeypatch.setattr(prv, "http_get", fake_http)
    openapi = prv.check_business_openapi("http://x")
    assert openapi["name"] == "business_openapi" and openapi["ok"] is False
    assert "openapi" in openapi["detail"]
    chain = prv.check_business_audit_chain("http://x", "fde-v03")
    assert chain["name"] == "business_audit_chain" and chain["ok"] is False
    assert "hiveteam.business-audit-chain/v1" in chain["detail"]

    monkeypatch.setattr(prv, "http_get", lambda *a, **k: (500, "boom"))
    assert prv.check_business_openapi("http://x")["ok"] is False
    assert prv.check_business_audit_chain("http://x")["ok"] is False


def test_selftest_includes_new_cases():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout
    assert "openapi 缺失" in proc.stdout
    assert "audit/verify 缺失" in proc.stdout


def test_release_doc_covers_v05_items():
    text = DOC.read_text(encoding="utf-8")
    for token in ("business_openapi", "$API_DIR/scripts/business_openapi.py",
                  "/api/business/openapi", "/api/business/audit/verify",
                  "hiveteam.business-audit-chain/v1", "business_openapi",
                  "business_audit_chain", "HIVE_BUSINESS_REVOKED",
                  "HIVE_BUSINESS_HEALTH_LEDGER", "HIVE_BUSINESS_SHARE_RATE_LIMIT",
                  "share_expired", "share_revoked", "rate_limited",
                  "X-Hive-Signature", "/api/business/subscriptions",
                  "/api/business/health/history", "/api/business/cards",
                  "bad_paging", "--now", "test_T1511_deploy_v05.py"):
        assert token in text, f"上线清单缺少 v0.5 项：{token}"