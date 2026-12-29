# -*- coding: utf-8 -*-
"""T-1432 验收：真实浏览器 E2E 走查脚本（注入假 playwright / 缺依赖如实 skip）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "business_browser_e2e.py"
sys.path.insert(0, str(ROOT / "scripts"))

import business_browser_e2e as e2e  # noqa: E402

INTERNAL_VISIBLE = (
    "业务视图 一屏回答三问 · 只读，给业务负责人看\n"
    "正在验证什么 假设 最小实验 预计结论\n"
    "已经能用什么 试测结果一 查看 demo\n"
    "卡在等谁 等待业务负责人确认口径\n"
    "本阶段明确不做 范围边界\n"
    "完成 阻塞 demo 覆盖率 平均交付\n"
    "复制摘要"
)
SHARE_VISIBLE = (
    "业务视图 一屏回答三问 · 只读，给业务负责人看\n"
    "正在验证什么 假设 最小实验 预计结论\n"
    "已经能用什么 试测结果一 查看 demo\n"
    "卡在等谁 等待业务负责人确认口径\n"
    "本阶段明确不做 范围边界\n"
    "完成 阻塞 demo 覆盖率 平均交付\n"
    "复制摘要"
)


def _install_fake_playwright(monkeypatch, *, internal_text=INTERNAL_VISIBLE,
                             share_text=SHARE_VISIBLE, goto_fail=False):
    state = {"urls": [], "clicks": [], "closed": [], "goto_fail": goto_fail,
             "internal_text": internal_text, "share_text": share_text}

    class FakePage:
        def __init__(self):
            self.html = ""
            self.url = ""

        def set_default_timeout(self, ms):
            self.timeout_ms = ms

        def goto(self, url, **kwargs):
            state["urls"].append(url)
            if state["goto_fail"]:
                raise RuntimeError("navigation failed")
            with urllib.request.urlopen(url, timeout=5) as resp:
                assert resp.status == 200
                self.html = resp.read().decode("utf-8")
            self.url = url

        def wait_for_selector(self, selector, **kwargs):
            assert selector.startswith("#")
            target = 'id="' + selector[1:] + '"'
            if target not in self.html:
                raise AssertionError("selector not in page: " + selector)

        def inner_text(self, selector):
            return self.text_content(selector)

        def text_content(self, selector):
            return state["share_text"] if "share=" in self.url else state["internal_text"]

        def click(self, selector):
            assert ('id="' + selector[1:] + '"') in self.html
            state["clicks"].append(selector)

        def close(self):
            state["closed"].append("page")

    class FakeBrowser:
        def new_page(self):
            return FakePage()

        def close(self):
            state["closed"].append("browser")

    class FakeChromium:
        def launch(self, headless=True):
            assert headless is True
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

    class FakeCtx:
        def __enter__(self):
            return FakePW()

        def __exit__(self, exc_type, exc, tb):
            return False

    pkg = types.ModuleType("playwright")
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: FakeCtx()
    pkg.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return state


def _leftover_dirs():
    return {p.name for p in Path(tempfile.gettempdir()).glob("biz-e2e-*")}


def test_missing_playwright_allow_skip_exit_zero(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    rc = e2e.main(["--allow-skip", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": True, "skipped": True, "reason": "playwright_missing", "steps": []}


def test_missing_playwright_without_allow_skip_exit_one(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    rc = e2e.main(["--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["skipped"] is True
    assert out["reason"] == "playwright_missing"


def test_cli_subprocess_missing_playwright(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = "/nonexistent-for-e2e"
    proc = subprocess.run([sys.executable, str(SCRIPT), "--allow-skip", "--json"],
                          capture_output=True, text=True, timeout=30, env=env)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["skipped"] is True and data["reason"] == "playwright_missing"
    proc2 = subprocess.run([sys.executable, str(SCRIPT), "--json"],
                           capture_output=True, text=True, timeout=30, env=env)
    assert proc2.returncode == 1
    assert json.loads(proc2.stdout)["ok"] is False


def test_walkthrough_with_fake_playwright(monkeypatch):
    state = _install_fake_playwright(monkeypatch)
    before_dirs = _leftover_dirs()
    before_env = {k: os.environ.get(k) for k in (
        "HIVE_BUSINESS_SHARE_SECRET", "HIVE_BUSINESS_SHARE_LEDGER",
        "HIVE_BUSINESS_SHARE_AUDIT")}
    result, code = e2e.run(allow_skip=False, timeout=10, port=0)
    assert code == 0
    assert result["ok"] is True and result["skipped"] is False
    assert result["reason"] == ""
    names = [s["name"] for s in result["steps"]]
    for expected in ("internal_open", "internal_three_questions", "internal_metrics",
                     "internal_copy", "share_open", "share_readonly_no_internal_fields",
                     "share_readonly_hint", "share_copy", "share_export"):
        assert expected in names
        step = next(s for s in result["steps"] if s["name"] == expected)
        assert step["ok"] is True and set(step) == {"name", "ok", "detail"}
    # 真正请求了本地 dashboard_api 的内部页与 share 页
    assert any("view=business&series=alpha" in u for u in state["urls"])
    assert any("view=business&share=" in u for u in state["urls"])
    assert "#bizCopyBtn" in state["clicks"] and "#bizExportLink" in state["clicks"]
    assert "browser" in state["closed"]
    # 临时目录清理 & 环境变量恢复
    assert _leftover_dirs() <= before_dirs
    assert {k: os.environ.get(k) for k in before_env} == before_env


def test_walkthrough_detects_internal_failure(monkeypatch):
    _install_fake_playwright(monkeypatch, internal_text="业务视图 只读 复制摘要")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    assert result["ok"] is False and result["skipped"] is False
    bad = next(s for s in result["steps"] if s["name"] == "internal_three_questions")
    assert bad["ok"] is False
    assert "正在验证什么" in bad["detail"]
    assert result["reason"].startswith("step_failed:")


def test_walkthrough_detects_share_field_leak(monkeypatch):
    _install_fake_playwright(monkeypatch,
                             share_text=SHARE_VISIBLE + " blocked_reason card_title")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_readonly_no_internal_fields")
    assert step["ok"] is False
    assert "blocked_reason" in step["detail"]


def test_navigation_error_reported(monkeypatch):
    _install_fake_playwright(monkeypatch, goto_fail=True)
    result, code = e2e.run(timeout=5, port=0)
    assert code == 1
    assert result["ok"] is False
    assert any(s["name"] == "internal_open" and not s["ok"] for s in result["steps"])
