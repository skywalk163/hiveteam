# -*- coding: utf-8 -*-
"""T-0823 验收：G2 门禁的双入口与口径。

锁三件事：
1. 六段齐全，缺依赖 → SKIP（不计 PASS），不是 FAIL；
2. 汇总口径：全绿 0 / 有 FAIL 1 / 有 SKIP 2 / 只跑部分段 2 / 空 2；
3. bash 入口与 python 入口**判据同源**：同一参数、同一退出码，输出逐字一致。
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "g2_gate.py"
SH = ROOT / "scripts" / "g2_gate.sh"


def _load():
    spec = importlib.util.spec_from_file_location("g2_gate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


g2 = _load()


def test_six_segments_declared():
    assert [s[0] for s in g2.SEGMENTS] == [1, 2, 3, 4, 5, 6]
    assert all(s[3].strip() for s in g2.SEGMENTS), "每段必须有复现命令"


def test_summary_rules():
    assert g2.summarize([(i, "PASS") for i in range(1, 7)])[0] == 0
    assert g2.summarize([(1, "PASS"), (2, "FAIL")])[0] == 1
    assert g2.summarize([(1, "PASS"), (2, "SKIP")])[0] == 2      # SKIP 不当绿
    assert g2.summarize([(1, "SKIP"), (2, "FAIL")])[0] == 1      # SKIP 不抵 FAIL
    assert g2.summarize([(1, "PASS")])[0] == 2                   # 只跑一段不给绿
    assert g2.summarize([])[0] == 2


def test_missing_dependency_is_skip_not_fail():
    """第 3 段依赖真实实录：本树没有就 SKIP。绝不能变成 FAIL，也不能变 PASS。"""
    code, text, results = g2.gate(only={3})
    seg = [r for r in results if r["id"] == 3][0]
    assert seg["state"] in ("PASS", "SKIP")
    if seg["state"] == "SKIP":
        assert code == 2 and "不计入 PASS" in text


def test_no_human_waived_wording():
    code, text, results = g2.gate(only={1})
    rendered = g2.render(results, text).replace("不接受 `human-waived`", "")
    assert "human-waived" not in rendered


def test_bash_entry_same_verdict_as_python():
    if not shutil.which("bash") or not SH.exists():
        pytest.skip("没有 bash：Windows 上只用 python 入口")
    a = subprocess.run([sys.executable, str(SCRIPT), "--only", "1"],
                       capture_output=True, text=True, cwd=str(ROOT))
    b = subprocess.run(["bash", str(SH), "--only", "1"],
                       capture_output=True, text=True, cwd=str(ROOT))
    assert a.returncode == b.returncode, "双入口退出码不一致＝判据分叉"
    assert a.stdout == b.stdout, "双入口输出不一致"
    assert a.stdout.startswith(("PASS", "FAIL", "SKIP"))


def test_bash_entry_reports_missing_interpreter():
    if not shutil.which("bash"):
        pytest.skip("没有 bash")
    r = subprocess.run(["bash", str(SH), "--only", "1"], capture_output=True, text=True,
                       cwd=str(ROOT), env={"PATH": "/usr/bin:/bin",
                                           "PYTHON": "/nonexistent/python3"})
    assert r.returncode == 127
    assert "g2_gate.py" in r.stderr          # 说清判据在哪儿，别让人以为门禁没了


def test_list_output_is_machine_readable():
    r = subprocess.run([sys.executable, str(SCRIPT), "--list"],
                       capture_output=True, text=True, cwd=str(ROOT))
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    assert len(lines) == 6
    assert all(len(ln.split("|")) == 4 for ln in lines)
