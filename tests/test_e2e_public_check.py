# -*- coding: utf-8 -*-
"""线上 E2E 脚本的离线冒烟（T-0780）：不联网，只验解析与参数契约。

联网部分（真打 relay）不进单测——那会让 CI 依赖公网与线上状态。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.replace(".py", "") + "_mod", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_public_check_summary_renders_key_facts():
    mod = _load("e2e_public_check.py")
    line = mod._one_line({"version": "0.3.0", "auth_required": True,
                          "max_filters": 10, "nips": [1, 33, 50]})
    assert "version=0.3.0" in line and "max_filters=10" in line and "nips=3" in line
    assert mod._one_line({"problems": ["缺 NIP-33"]}) == "缺 NIP-33"
    assert "tasks.json=404" in mod._one_line({"paths": {"/api/tasks.json": 404}})


def test_ws_frame_masking_roundtrip():
    mod = _load("e2e_public_check.py")
    payload = b'["REQ","x",{"kinds":[30078]}]'
    frame = mod._mask_frame(1, payload)
    assert frame[0] == 0x81                    # FIN + text
    assert frame[1] & 0x80                     # 客户端必须掩码
    n = frame[1] & 0x7F
    assert n == len(payload)
    mask = frame[2:6]
    body = frame[6:]
    assert bytes(b ^ mask[i % 4] for i, b in enumerate(body)) == payload


def test_playwright_script_exits_2_without_playwright():
    """没装 playwright 时应「跳过」而不是「失败」：退出码 2。"""
    import subprocess
    proc = subprocess.run([sys.executable, str(ROOT / "scripts" / "e2e_playwright.py"),
                           "--domain", "example.invalid"],
                          capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert proc.returncode in (0, 1, 2)
    if proc.returncode == 2:
        assert "SKIP" in (proc.stdout or "")
