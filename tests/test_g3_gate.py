# -*- coding: utf-8 -*-
"""T-0833 验收：G3 组门禁（五段 + 三处故意破坏 + 双入口同判据）。

跑法：python3 -m pytest -q tests/test_g3_gate.py
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import g3_gate  # noqa: E402


def run(args, timeout=900):
    env = dict(os.environ)
    env.setdefault("HIVE_DIR", str(g3_gate.hive_dir(ROOT)))
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "g3_gate.py"), *args],
                          cwd=str(ROOT), text=True, capture_output=True, timeout=timeout, env=env)


def test_segments_table_is_the_contract():
    assert [s[0] for s in g3_gate.SEGMENTS] == ["1", "2", "3", "4", "5"]
    titles = dict(g3_gate.SEGMENTS)
    assert "MCP" in titles["1"] and "CLI" in titles["2"]
    assert "token" in titles["3"] and "conformance" in titles["4"] and "文档" in titles["5"]


def test_selftest_green_and_three_breaks_caught():
    r = run(["--selftest"])
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    assert "三处破坏各自让门禁变红并指名段落" in out
    for seg in ("①", "③"):
        assert seg in out
    assert out.count("抓到") == 3, out
    assert "没抓到" not in out


def test_skip_never_counts_as_pass():
    assert g3_gate.seg_result("1", True, "x")["state"] == "PASS"
    assert g3_gate.seg_result("1", False, "x")["state"] == "FAIL"
    skip = g3_gate.seg_result("2", True, "x", skip=True)
    assert skip["state"] == "SKIP" and skip["ok"] is False


def test_gate_four_pass_one_skip():
    # 段② 只有 generic（本地壳）+ fake（测试替身）：按放宽后的卡面口径记 SKIP，不许写成 PASS。
    r = run([], timeout=1200)
    assert r.returncode == 2, r.stdout[-2000:] + r.stderr[-500:]
    out = r.stdout
    assert "4/5 PASS" in out and "SKIP 1" in out, out
    assert "5/5 PASS" not in out
    assert "== 段 2 " in out and "SKIP" in out.split("== 段 2 ")[1].splitlines()[0]
    assert "SKIP：只有 generic" in out
    for sid in "12345":
        assert "== 段 %s " % sid in out


def test_sh_wrapper_is_same_judgement():
    py = run(["--only", "1"])
    sh = subprocess.run(["bash", str(ROOT / "scripts" / "g3_gate.sh"), "--only", "1"],
                        cwd=str(ROOT), text=True, capture_output=True, timeout=600,
                        env=dict(os.environ, HIVE_DIR=str(g3_gate.hive_dir(ROOT))))
    assert py.returncode == sh.returncode == 0
    # 输出里只有临时目录与耗时不同，判据行必须逐字一致
    def body(text):
        return [l.strip() for l in text.splitlines()
                if l.strip().startswith(("==", "   ")) and "用时" not in l]
    assert body(py.stdout) == body(sh.stdout)


def test_break_patches_really_change_files():
    # 三处破坏的替换点必须真的存在（否则 selftest 会因「破坏点没找到」崩）
    for name in ("lease", "audit", "quota"):
        _seg, _sid, (old, _new), rel = g3_gate.BREAKS[name]
        assert old in (ROOT / rel).read_text(encoding="utf-8"), name
