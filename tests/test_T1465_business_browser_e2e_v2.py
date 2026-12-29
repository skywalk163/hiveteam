# -*- coding: utf-8 -*-
"""T-1465 验收：浏览器 E2E v2 扩展（租户下拉 / 健康告警条 / 历史周报 / 卡片抽屉 / share 隐藏态）。

注入增强假 playwright（支持元素查询与抽屉状态），不依赖真实浏览器。
"""

from __future__ import annotations

import json
import os
import sys
import types
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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

OLD_STEPS = ("internal_open", "internal_three_questions", "internal_metrics",
             "internal_copy", "share_open", "share_readonly_no_internal_fields",
             "share_readonly_hint", "share_copy", "share_export")


def _install_rich_fake_playwright(monkeypatch, *, internal_text=INTERNAL_VISIBLE,
                                   share_text=SHARE_VISIBLE, option_count=2,
                                   controls_hidden=True, health_text="业务健康检查正常 3/3 项通过",
                                   history_text="历史周报 2026-W52 alpha 历史周报 E2E",
                                   drawer_text="标题 试测结果一\n业务结果 业务方可以一屏看到本周进展",
                                   goto_fail=False):
    state = {
        "urls": [], "clicks": [], "closed": [], "goto_fail": goto_fail,
        "internal_text": internal_text, "share_text": share_text,
        "option_count": option_count, "controls_hidden": controls_hidden,
        "health_text": health_text, "history_text": history_text,
        "drawer_text": drawer_text, "drawer_open": False, "waits": [],
    }

    class FakeLocator:
        def __init__(self, selector):
            self.selector = selector
            self.first = self

        def click(self, **kwargs):
            state["clicks"].append(self.selector)
            if self.selector == "[data-biz-detail]":
                state["drawer_open"] = True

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
            state["drawer_open"] = False

        def wait_for_selector(self, selector, **kwargs):
            state["waits"].append((selector, kwargs.get("state")))
            if selector == "#bizCardDrawerBody .biz-detail-list":
                if not state["drawer_open"]:
                    raise AssertionError("drawer not open")
                return
            if selector == "#bizCardDrawer" and kwargs.get("state") == "hidden":
                if state["drawer_open"]:
                    raise AssertionError("drawer still open")
                return
            if selector.startswith("#"):
                target = 'id="' + selector[1:] + '"'
                if target not in self.html:
                    raise AssertionError("selector not in page: " + selector)

        def locator(self, selector):
            return FakeLocator(selector)

        def eval_on_selector_all(self, selector, js):
            if selector == "#bizTenantSelect option":
                return state["option_count"]
            if "bizTenantSelect" in selector and "bizHealthBar" in selector:
                return bool(state["controls_hidden"])
            return 1

        def eval_on_selector(self, selector, js):
            if selector == "#bizHealthBar":
                return state["health_text"]
            if selector == "#bizHistoryWrap":
                return state["history_text"]
            if selector == "#bizCardDrawerBody":
                return state["drawer_text"] if state["drawer_open"] else ""
            return ""

        def inner_text(self, selector):
            return self.text_content(selector)

        def text_content(self, selector):
            return state["share_text"] if "share=" in self.url else state["internal_text"]

        def click(self, selector):
            state["clicks"].append(selector)
            if selector == "#bizCardDrawerClose":
                state["drawer_open"] = False
            elif selector.startswith("#"):
                assert ('id="' + selector[1:] + '"') in self.html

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


def test_v2_walkthrough_rich_fake_playwright(monkeypatch):
    state = _install_rich_fake_playwright(monkeypatch)
    env_keys = ("HIVE_BUSINESS_SHARE_SECRET", "HIVE_BUSINESS_SHARE_LEDGER",
                "HIVE_BUSINESS_SHARE_AUDIT", "HIVE_BUSINESS_TENANTS",
                "HIVE_BUSINESS_SNAPSHOT_LEDGER", "HIVE_BUSINESS_REPORTS_DIR")
    before_env = {k: os.environ.get(k) for k in env_keys}
    result, code = e2e.run(allow_skip=False, timeout=10, port=0)
    assert code == 0
    assert result["ok"] is True and result["skipped"] is False
    assert result["reason"] == ""
    names = [s["name"] for s in result["steps"]]
    for expected in OLD_STEPS + e2e.V2_STEP_NAMES:
        assert expected in names, expected
    for step in result["steps"]:
        assert step["ok"] is True, step
        assert set(step) == {"name", "ok", "detail"}
    assert "[data-biz-detail]" in state["clicks"]
    assert "#bizCardDrawerClose" in state["clicks"]
    assert any("view=business&series=alpha" in u for u in state["urls"])
    assert any("view=business&share=" in u for u in state["urls"])
    assert ("#bizCardDrawerBody .biz-detail-list", "visible") in state["waits"]
    assert ("#bizCardDrawer", "hidden") in state["waits"]
    assert "browser" in state["closed"]
    assert {k: os.environ.get(k) for k in env_keys} == before_env


def test_v2_tenant_select_zero_options_fails(monkeypatch):
    _install_rich_fake_playwright(monkeypatch, option_count=0)
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_tenant_select")
    assert step["ok"] is False
    assert result["reason"].startswith("step_failed:")


def test_v2_health_bar_missing_text_fails(monkeypatch):
    _install_rich_fake_playwright(monkeypatch, health_text="未知状态")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_health_bar")
    assert step["ok"] is False


def test_v2_history_missing_fails(monkeypatch):
    _install_rich_fake_playwright(monkeypatch, history_text="没有内容")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_history_section")
    assert step["ok"] is False


def test_v2_drawer_missing_business_fields_fails(monkeypatch):
    _install_rich_fake_playwright(monkeypatch, drawer_text="只有标题")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_card_drawer")
    assert step["ok"] is False


def test_v2_share_controls_not_hidden_fails(monkeypatch):
    _install_rich_fake_playwright(monkeypatch, controls_hidden=False)
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_v2_controls_hidden")
    assert step["ok"] is False


def test_v2_share_engineering_field_leak_fails(monkeypatch):
    _install_rich_fake_playwright(monkeypatch,
                                   share_text=SHARE_VISIBLE + " state blocked_reason")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_v2_controls_hidden")
    assert step["ok"] is False
    assert "state" in step["detail"] or "blocked_reason" in step["detail"]


def test_v2_missing_playwright_skip_contract(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    rc = e2e.main(["--allow-skip", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": True, "skipped": True, "reason": "playwright_missing", "steps": []}
    rc2 = e2e.main(["--json"])
    assert rc2 == 1
    out2 = json.loads(capsys.readouterr().out)
    assert out2["ok"] is False and out2["skipped"] is True
    assert out2["reason"] == "playwright_missing"
