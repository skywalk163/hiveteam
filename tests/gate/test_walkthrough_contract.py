# -*- coding: utf-8 -*-
"""T-0814 走查脚本的契约测试：协议规模、硬断言在场、缺能力时记 SKIP 而不是绿。"""

from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WALK = ROOT / "scripts" / "walkthrough.sh"
DRIVER = ROOT / "tests" / "gate" / "walkthrough.mjs"


def run(cmd, cwd=None, env=None, timeout=180):
    base = dict(os.environ)
    base.setdefault("PYTHON", sys.executable)
    if env:
        base.update(env)
    return subprocess.run(cmd, cwd=str(cwd or ROOT), env=base, text=True,
                          capture_output=True, timeout=timeout)


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve(directory: Path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), partial(_Quiet, directory=str(directory)))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


# ---------------------------------------------------------------- 静态契约


def test_driver_exists_and_declares_protocol_scale():
    assert DRIVER.is_file(), "缺 tests/gate/walkthrough.mjs"
    text = DRIVER.read_text(encoding="utf-8")
    assert "SCENARIO_COUNT = 5" in text
    assert "VIEWPORT_COUNT = 3" in text
    assert "STEPS_PER_SCENARIO = 4" in text


def test_driver_has_all_hard_assertions():
    text = DRIVER.read_text(encoding="utf-8")
    for key in ("console", "scrollWidth", "3000", "证据位置", "负责人",
                "Enter", "DEBUG_CMD", 'keyboard.press("Tab")'):
        assert key in text, "硬断言缺失：" + key


def test_walkthrough_selftest_passes():
    r = run(["bash", "scripts/walkthrough.sh", "--selftest"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "走查自检通过" in r.stdout


def test_walkthrough_selftest_reports_proxy_metrics():
    r = run(["bash", "scripts/walkthrough.sh", "--selftest"])
    for k in ("firstInteractiveMs", "visibleChips", "minTap", "minFont"):
        assert k in r.stdout, "自检要覆盖代理指标 " + k


def test_walkthrough_documents_skip_semantics():
    text = WALK.read_text(encoding="utf-8")
    assert "退出 3 = SKIP" in text or "退出 3 = SKIP" in text.replace("，", "，")
    assert "SKIP 不是绿" in text


# ---------------------------------------------------------------- 行为


def test_page_without_first_use_is_skip(tmp_path):
    """页面还是首访改造前的版本 → SKIP(3)，不许当绿、也不许当红。"""
    web = tmp_path / "web"
    web.mkdir()
    (web / "dashboard.html").write_text("<html><body><div class=chip>T-0001</div></body></html>",
                                        encoding="utf-8")
    srv, port = serve(web)
    try:
        r = run(["bash", "scripts/walkthrough.sh", "--against-dashboard",
                 "http://127.0.0.1:%d/dashboard.html" % port], timeout=120)
    finally:
        srv.shutdown()
    assert r.returncode == 3, r.stdout + r.stderr
    assert "SKIP" in r.stdout
    assert "machine-pass" not in r.stdout


def test_unreachable_page_is_failure_not_pass():
    r = run(["bash", "scripts/walkthrough.sh", "--against-dashboard",
             "http://127.0.0.1:9/dashboard.html"], timeout=120)
    assert r.returncode == 1, "读不到页面必须红，不能 SKIP 也不能绿：\n" + r.stdout + r.stderr
    assert "FAIL" in r.stdout