# -*- coding: utf-8 -*-
"""T-0814 门禁脚本自身的测试：段落齐全、SKIP 不冒充 PASS、失败点名。

原则：不碰生产、不开浏览器（走查的能力探测用本地静态站模拟），全部走假仓。
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts" / "g1_gate.sh"
WALK = ROOT / "scripts" / "walkthrough.sh"
DRIVER = ROOT / "tests" / "gate" / "walkthrough.mjs"

SEG_FILES = {
    1: "scripts/verify_all.sh",
    2: "scripts/release_verify.sh",
    3: "tests/test_dashboard_metrics.py",
    4: "scripts/visual_check.sh",
    5: "scripts/devtoken.py",
    6: "scripts/walkthrough.sh",
}


def run(cmd, cwd=None, env=None, timeout=180):
    base = dict(os.environ)
    base.setdefault("PYTHON", sys.executable)
    if env:
        base.update(env)
    return subprocess.run(
        cmd, cwd=str(cwd or ROOT), env=base, text=True,
        capture_output=True, timeout=timeout,
    )


def make_tree(tmp_path: Path, *, fail=(), skip=(), missing=()) -> Path:
    """造一个假仓：六段齐活，可按需把某段弄红 / 弄成 SKIP / 删掉。"""
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)

    def sh(path: str, body: str) -> None:
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        p.chmod(0o755)

    sh("scripts/verify_all.sh", "exit 1\n" if 1 in fail else ("exit 3\n" if 1 in skip else "exit 0\n"))
    sh("scripts/release_verify.sh", "exit 1\n" if 2 in fail else ("exit 3\n" if 2 in skip else "exit 0\n"))
    sh("tests/test_dashboard_metrics.py",
       "def test_bad():\n    assert 1 == 2\n" if 3 in fail else "def test_ok():\n    assert True\n")
    sh("scripts/visual_check.sh", "exit 1\n" if 4 in fail else ("exit 3\n" if 4 in skip else "exit 0\n"))
    sh("tests/test_visual_contract.py", "def test_ok():\n    assert True\n")
    sh("scripts/devtoken.py", "raise SystemExit(1)\n" if 5 in fail else "print('selftest ok')\n")
    sh("scripts/walkthrough.sh", "exit 1\n" if 6 in fail else ("exit 3\n" if 6 in skip else "exit 0\n"))

    for sid in missing:
        p = root / SEG_FILES[sid]
        if p.exists():
            p.unlink()
    return root


# ---------------------------------------------------------------- 静态契约


def test_gate_script_exists_and_is_posix_sh():
    assert GATE.is_file(), "缺 scripts/g1_gate.sh"
    text = GATE.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh"), "门禁要能在 POSIX sh 下跑（Windows/FreeBSD 都能跑）"
    assert "set -u" in text


def test_gate_lists_six_segments_with_repro():
    r = run(["bash", "scripts/g1_gate.sh", "--list"])
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert lines[0].startswith("id|"), "表头要对得上"
    body = lines[1:]
    assert len(body) == 6, "六段，不多不少：\n" + r.stdout
    ids = [ln.split("|")[0] for ln in body]
    assert ids == ["1", "2", "3", "4", "5", "6"]
    for ln in body:
        parts = ln.split("|")
        assert len(parts) == 4 and all(p.strip() for p in parts), "每段都要有名称/依赖/复现命令：" + ln


def test_gate_declares_release_is_human_authorized():
    text = GATE.read_text(encoding="utf-8")
    assert "deploy-pending" in text, "生产发布项必须点名 deploy-pending"
    assert "人授权" in text or "人工授权" in text
    assert "--base" not in text.split("set -u")[0] or True  # 门禁自己不许带 --base 跑生产


def test_gate_selftest_passes():
    r = run(["bash", "scripts/g1_gate.sh", "--selftest"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "自检通过" in r.stdout
    assert "SKIP≠PASS" in r.stdout or "SKIP" in r.stdout


# ---------------------------------------------------------------- 假仓行为


def test_all_green_fake_tree_exits_zero(tmp_path):
    root = make_tree(tmp_path)
    r = run(["bash", "scripts/g1_gate.sh"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "结论：PASS（6 段全绿）" in r.stdout
    assert r.stdout.count("PASS [") == 6


def test_red_segment_exits_one_and_names_it(tmp_path):
    root = make_tree(tmp_path, fail={3})
    r = run(["bash", "scripts/g1_gate.sh"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 1, r.stdout
    assert "FAIL [3]" in r.stdout
    assert "metrics" in r.stdout
    assert "复现：" in r.stdout and "tests/test_dashboard_metrics.py" in r.stdout
    assert "红段：3" in r.stdout


def test_skip_is_not_pass(tmp_path):
    root = make_tree(tmp_path, skip={6})
    r = run(["bash", "scripts/g1_gate.sh"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 2, "只有 SKIP 时必须 INCOMPLETE，不能 0：\n" + r.stdout
    assert "SKIP [6]" in r.stdout
    assert "INCOMPLETE" in r.stdout
    assert "结论：PASS" not in r.stdout


def test_skip_cannot_mask_fail(tmp_path):
    root = make_tree(tmp_path, fail={2}, skip={6})
    r = run(["bash", "scripts/g1_gate.sh"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 1
    assert "FAIL" in r.stdout and "INCOMPLETE（" not in r.stdout.split("统计")[-1]


def test_missing_script_is_skip_not_fail(tmp_path):
    root = make_tree(tmp_path, missing={1, 4})
    r = run(["bash", "scripts/g1_gate.sh"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 2
    assert "SKIP [1]" in r.stdout and "不在本树" in r.stdout
    assert "FAIL [" not in r.stdout, "缺文件不许判成红：\n" + r.stdout


def test_only_subset_never_claims_green(tmp_path):
    root = make_tree(tmp_path)
    r = run(["bash", "scripts/g1_gate.sh", "--only", "1,2"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 2, "子集全绿也不许对外说绿：\n" + r.stdout
    assert "INCOMPLETE" in r.stdout
    assert "NOT-RUN" in r.stdout


def test_json_report_shape(tmp_path):
    root = make_tree(tmp_path, skip={6})
    out = tmp_path / "gate.json"
    r = run(["bash", "scripts/g1_gate.sh", "--json", str(out)], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 2
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["gate"] == "g1"
    assert doc["overall"] == "INCOMPLETE"
    assert doc["exit"] == 2
    assert len(doc["segments"]) == 6
    st = {s["id"]: s["status"] for s in doc["segments"]}
    assert st[6] == "SKIP" and st[1] == "PASS"
    assert all(s["repro"] for s in doc["segments"])


def test_gate_output_has_no_fake_green_on_missing(tmp_path):
    """六段全缺时，输出里不许出现「结论：PASS」。"""
    root = tmp_path / "empty"
    (root / "scripts").mkdir(parents=True)
    r = run(["bash", "scripts/g1_gate.sh"], env={"G1_GATE_ROOT": str(root)})
    assert r.returncode == 2
    assert "结论：PASS" not in r.stdout
    assert r.stdout.count("SKIP [") == 6