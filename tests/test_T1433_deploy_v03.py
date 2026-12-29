# -*- coding: utf-8 -*-
"""T-1433 验收：业务视图 v0.3 部署补齐 + post_release_verify 新检查 + 上线清单。"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SH = ROOT / "deploy" / "incremental.sh"
DOC = ROOT / "docs" / "业务视图-上线清单.md"
SCRIPT = ROOT / "scripts" / "post_release_verify.py"
sys.path.insert(0, str(SCRIPTS))

import post_release_verify as prv  # noqa: E402

COMMIT = "a1b2c3d4e5f6"
TID = "T-0890"


def _parse_files(text: str) -> list[str]:
    m = re.search(r"FILES=\((.*?)\)\s*\n", text, re.S)
    assert m
    tokens = []
    for line in m.group(1).splitlines():
        line = line.split("#", 1)[0]
        tokens.extend(line.split())
    return tokens


def _parse_targets(text: str) -> dict[str, list[str]]:
    m = re.search(r"targets_for\(\)\s*\{(.*?)\n\}", text, re.S)
    assert m
    out = {}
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
    seen = {}
    queue = ["dashboard_api"]
    lazy_seen = set()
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
        lazy_seen |= lazy
        for dep in sorted(top | lazy):
            if dep not in seen:
                queue.append(dep)
    return seen, lazy_seen


def test_dashboard_closure_in_files_and_targets():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    closure, _ = _closure()
    required = set(closure) - {"dashboard_api"}
    # v0.3 新增 lazy import business_snapshot 必须在清单与落点里
    assert "business_snapshot" in required
    for mod in sorted(required):
        rel = f"scripts/{mod}.py"
        assert rel in files, f"FILES 漏了 {rel}"
        assert targets.get(rel) == [f"$API_DIR/scripts/{mod}.py"], (rel, targets.get(rel))


def test_v03_files_and_targets_exact():
    text = SH.read_text(encoding="utf-8")
    files = _parse_files(text)
    targets = _parse_targets(text)
    expected = {
        "config/tenants.json": ["$API_DIR/config/tenants.json"],
        "scripts/business_snapshot.py": ["$API_DIR/scripts/business_snapshot.py"],
        "scripts/business_notify.py": ["$API_DIR/scripts/business_notify.py"],
    }
    for rel, want in expected.items():
        assert (ROOT / rel).is_file(), f"源码缺 {rel}"
        assert rel in files, f"FILES 漏了 {rel}"
        assert targets.get(rel) == want, (rel, targets.get(rel))
    # 既有项不丢
    for rel in ("scripts/dashboard_api.py", "scripts/business_view.py", "scripts/business_share.py",
                "scripts/public_projection.py", "config/business-status-map.json",
                "contracts/proposal.schema.json", "web/dashboard.html", "web/build-info.json"):
        assert rel in files and rel in targets


def test_incremental_shell_syntax_and_mkdir():
    assert shutil.which("bash"), "本机缺 bash"
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    text = SH.read_text(encoding="utf-8")
    assert re.search(r"^\s*DRY_RUN=1\b", text, re.M)
    for fn in ("install_files() {", "snapshot() {", "do_rollback() {"):
        start = text.index(fn)
        body = text[start:text.index("\n}", start)]
        assert "mkdir -p" in body


def test_post_release_verify_selftest_and_new_red_cases():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout
    assert "diff 缺失" in proc.stdout and "metrics 缺失" in proc.stdout


def test_checks_include_diff_and_metrics_and_accept_unavailable_diff(tmp_path):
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
    names = [c["name"] for c in data["checks"]]
    assert "business_diff" in names and "business_metrics" in names
    by_name = {c["name"]: c for c in data["checks"]}
    assert by_name["business_diff"]["ok"] is True
    assert "available=False" in by_name["business_diff"]["detail"]
    assert by_name["business_metrics"]["ok"] is True
    assert "hiveteam.business-metrics/v1" in by_name["business_metrics"]["detail"]


def test_missing_diff_and_metrics_turn_red(tmp_path):
    for flag, name in (("business_diff", "business_diff"), ("business_metrics", "business_metrics")):
        report = tmp_path / f"{name}.json"
        state = prv.StubState(commit=COMMIT, tid=TID, **{flag: False})
        with prv.start_stub(state) as base:
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--base", base, "--expect-commit", COMMIT,
                 "--tid", TID, "--json", str(report)],
                capture_output=True, text=True, timeout=180)
        assert proc.returncode == 1, name
        data = json.loads(report.read_text(encoding="utf-8"))
        assert data["ok"] is False
        by_name = {c["name"]: c for c in data["checks"]}
        assert by_name[name]["ok"] is False
        assert "404" in by_name[name]["detail"]


def test_check_business_diff_missing_available_key_fails():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"schema": "x"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        check = prv.check_business_diff(base)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
    assert check["ok"] is False and "available" in check["detail"]


def test_release_checklist_covers_v03():
    text = DOC.read_text(encoding="utf-8")
    for token in ("上线前", "部署", "上线后", "回滚", "config/tenants.json",
                  "$API_DIR/config/tenants.json", "business_snapshot.py", "business_notify.py",
                  "business_diff", "business_metrics", "hiveteam.business-metrics/v1",
                  "post_release_verify.py", "deploy/incremental.sh --dry-run",
                  "deploy/incremental.sh --apply", "revoke"):
        assert token in text, f"上线清单缺少：{token}"
