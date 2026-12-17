# -*- coding: utf-8 -*-
"""T-1023 验收：收紧档可回滚演练（demo → hardened → 回滚 → demo）。

全部离线：演练全程在临时目录里操作，不连线上、不读真实密钥。
覆盖：正向全绿 + JSON 报告字段、反例必红且指名失败步骤、不篡改仓库文件、用法错。

跑法：python3 -m pytest -q tests/test_hardened_rollback_drill.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "hardened_rollback_drill.sh"


def _run(args=(), env=None, cwd=ROOT):
    e = dict(os.environ)
    e.pop("P4_ROOT", None)
    if env:
        e.update(env)
    return subprocess.run(["bash", str(SCRIPT), *args], cwd=str(cwd), env=e,
                          capture_output=True, text=True, timeout=120)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_drill_passes():
    proc = _run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "== 全部通过" in proc.stdout
    assert "FAIL  " not in proc.stdout
    for marker in ("[1/3 demo 基线]", "[2/3 切 hardened]", "[3/3 回滚到 demo]",
                   "收紧后：匿名读被拒", "回滚后门禁：匿名读恢复"):
        assert marker in proc.stdout, marker


def test_json_report_fields(tmp_path):
    report = tmp_path / "drill.json"
    proc = _run(["--json", str(report)])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["schema"] == "hiveteam.hardened_rollback_drill.v1"
    assert data["ok"] is True
    assert data["failed_step"] is None
    assert [s["id"] for s in data["steps"]] == ["demo_baseline", "cut_hardened", "rollback"]
    for s in data["steps"]:
        assert s["ok"] is True
        assert s["checks"]
        assert all(c["ok"] for c in s["checks"])
    assert "人执行" in data["note"] or "人执行" in (data.get("note") or "")


def test_selftest_proves_reds():
    proc = _run(["--selftest"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "selftest 全过" in proc.stdout
    assert proc.stdout.count("  PASS  selftest") == 4
    assert "half_profile" not in proc.stdout or "cut_hardened" in proc.stdout


def test_drill_does_not_modify_repo_templates():
    env_files = [ROOT / "deploy" / ".env.example",
                 ROOT / "deploy" / ".env.hardened.example"]
    before = {p: _sha(p) for p in env_files}
    real_env = ROOT / "deploy" / ".env"
    existed = real_env.exists()
    proc = _run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    after = {p: _sha(p) for p in env_files}
    assert before == after
    assert real_env.exists() == existed  # 不制造/改写 deploy/.env


def test_corrupted_hardened_template_turns_red(tmp_path):
    """外部反例：把 hardened 模板改成半档（只翻一个开关），演练必须报红。"""
    fake_root = tmp_path / "repo"
    shutil.copytree(ROOT / "deploy", fake_root / "deploy",
                    ignore=shutil.ignore_patterns(".env", ".env.bak-*"))
    (fake_root / "docs").mkdir()
    shutil.copy2(ROOT / "docs" / "p4-认证档位.md", fake_root / "docs" / "p4-认证档位.md")
    (fake_root / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts" / "p4_auth_check.sh", fake_root / "scripts" / "p4_auth_check.sh")

    hardened = fake_root / "deploy" / ".env.hardened.example"
    text = hardened.read_text(encoding="utf-8")
    assert "BUZZ_REQUIRE_RELAY_MEMBERSHIP=true" in text
    hardened.write_text(
        text.replace("BUZZ_REQUIRE_RELAY_MEMBERSHIP=true", "BUZZ_REQUIRE_RELAY_MEMBERSHIP=false", 1),
        encoding="utf-8")

    proc = _run(env={"P4_ROOT": str(fake_root)})
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "FAIL" in proc.stdout
    assert "cut_hardened" in proc.stdout


def test_usage_error_exit_code():
    proc = _run(["--bogus-flag"])
    assert proc.returncode == 2


def test_script_is_offline_no_prod_commands():
    src = SCRIPT.read_text(encoding="utf-8")
    for forbidden in ("ssh ", "curl ", "wget ", "docker ", "docker-compose "):
        assert forbidden not in src, "演练脚本不应调用 %r" % forbidden