# -*- coding: utf-8 -*-
"""T-1510 验收：真实浏览器 E2E v3（卡片搜索 / 订阅区 / 健康趋势 / 过期吊销提示页 / share 隐藏）。

注入支持输入的增强假 playwright，不依赖真实浏览器，离线可验证。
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
    "已经能用什么 业务方可以一屏看到本周进展 查看 demo\n"
    "卡在等谁 等待业务负责人确认口径\n"
    "本阶段明确不做 范围边界\n"
    "完成 阻塞 demo 覆盖率 平均交付\n"
    "复制摘要"
)
SHARE_VISIBLE = (
    "业务视图 一屏回答三问 · 只读，给业务负责人看\n"
    "正在验证什么 假设 最小实验 预计结论\n"
    "已经能用什么 业务方可以一屏看到本周进展 查看 demo\n"
    "卡在等谁 等待业务负责人确认口径\n"
    "本阶段明确不做 范围边界\n"
    "完成 阻塞 demo 覆盖率 平均交付\n"
    "复制摘要"
)


def _install_fake_playwright(
        monkeypatch, *, internal_text=INTERNAL_VISIBLE, share_text=SHARE_VISIBLE,
        option_count=2, controls_hidden=True,
        health_text="业务健康检查正常 3/3 项通过",
        history_text="历史周报 2026-W52 alpha 历史周报 E2E",
        drawer_text="标题 试测结果一\n业务结果 业务方可以一屏看到本周进展",
        subscriptions_text="订阅清单 谁在订阅这一组的周报（目标地址已脱敏）",
        health_trend_text="健康趋势：暂无历史",
        cards_list_text="业务方可以一屏看到本周进展",
        expired_text="链接已过期，请联系您的对接人重新获取",
        revoked_text="链接已吊销，请联系您的对接人"):
    state = {
        "urls": [], "clicks": [], "closed": [], "fills": [],
        "internal_text": internal_text, "share_text": share_text,
        "option_count": option_count, "controls_hidden": controls_hidden,
        "health_text": health_text, "history_text": history_text,
        "drawer_text": drawer_text, "drawer_open": False, "waits": [],
        "subscriptions_text": subscriptions_text,
        "health_trend_text": health_trend_text,
        "cards_list_text": cards_list_text,
        "expired_text": expired_text, "revoked_text": revoked_text,
        "share_kind": "",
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
            self.share_navs = 0

        def set_default_timeout(self, ms):
            self.timeout_ms = ms

        def goto(self, url, **kwargs):
            state["urls"].append(url)
            with urllib.request.urlopen(url, timeout=5) as resp:
                assert resp.status == 200
                self.html = resp.read().decode("utf-8")
            self.url = url
            state["drawer_open"] = False
            if "share=" in url:
                self.share_navs += 1
                state["share_kind"] = ("valid" if self.share_navs == 1 else
                                       "expired" if self.share_navs == 2 else "revoked")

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

        def fill(self, selector, value):
            state["fills"].append((selector, value))
            assert ('id="' + selector[1:] + '"') in self.html

        def locator(self, selector):
            return FakeLocator(selector)

        def eval_on_selector_all(self, selector, js):
            if selector == "#bizTenantSelect option":
                return state["option_count"]
            if "bizTenantSelect" in selector and "bizHealthBar" in selector:
                return bool(state["controls_hidden"])
            if "bizCardsSearchWrap" in selector and "bizSubscriptionsWrap" in selector:
                return bool(state["controls_hidden"])
            return 1

        def eval_on_selector(self, selector, js):
            if selector == "#bizHealthBar":
                return state["health_text"]
            if selector == "#bizHistoryWrap":
                return state["history_text"]
            if selector == "#bizCardDrawerBody":
                return state["drawer_text"] if state["drawer_open"] else ""
            if selector == "#bizSubscriptionsWrap":
                return state["subscriptions_text"]
            if selector == "#bizHealthTrend":
                return state["health_trend_text"]
            if selector == "#bizCardsList":
                return state["cards_list_text"]
            if selector == "#bizEmptyState":
                if state["share_kind"] == "expired":
                    return state["expired_text"]
                if state["share_kind"] == "revoked":
                    return state["revoked_text"]
                return ""
            return ""

        def inner_text(self, selector):
            return self.text_content(selector)

        def text_content(self, selector):
            if "share=" in self.url:
                return state["share_text"]
            return state["internal_text"]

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


ENV_KEYS = ("HIVE_BUSINESS_SHARE_SECRET", "HIVE_BUSINESS_SHARE_LEDGER",
            "HIVE_BUSINESS_SHARE_AUDIT", "HIVE_BUSINESS_TENANTS",
            "HIVE_BUSINESS_SNAPSHOT_LEDGER", "HIVE_BUSINESS_REPORTS_DIR",
            "HIVE_BUSINESS_REVOKED")


def _run_and_assert_ok(monkeypatch):
    state = _install_fake_playwright(monkeypatch)
    before_env = {k: os.environ.get(k) for k in ENV_KEYS}
    result, code = e2e.run(allow_skip=False, timeout=10, port=0)
    assert {k: os.environ.get(k) for k in ENV_KEYS} == before_env
    return state, result, code


def test_v3_walkthrough_all_steps_pass(monkeypatch):
    state, result, code = _run_and_assert_ok(monkeypatch)
    assert code == 0, result
    assert result["ok"] is True and result["skipped"] is False
    assert result["reason"] == ""
    names = [s["name"] for s in result["steps"]]
    for expected in e2e.V3_STEP_NAMES:
        assert expected in names, expected
    for step in result["steps"]:
        assert step["ok"] is True, step
        assert set(step) == {"name", "ok", "detail"}
    # 搜索：输入关键词并点击搜索按钮
    assert ("#bizCardsSearchInput", e2e.V3_SEARCH_KEYWORD) in state["fills"]
    assert "#bizCardsSearchBtn" in state["clicks"]
    # 过期/吊销 token 页面都打开过
    share_urls = [u for u in state["urls"] if "share=" in u]
    assert len(share_urls) == 3, share_urls
    assert len({u.split("share=")[1] for u in share_urls}) == 3
    assert ("#bizCardsSearchInput", "visible") in state["waits"]
    assert ("#bizSubscriptionsWrap", "visible") in state["waits"]
    assert ("#bizHealthTrend", "visible") in state["waits"]
    assert ("#bizEmptyState", "visible") in state["waits"]
    assert "browser" in state["closed"]


def test_v3_search_no_keyword_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, cards_list_text="暂无匹配卡片")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_card_search")
    assert step["ok"] is False
    assert result["reason"] == "step_failed: internal_card_search"


def test_v3_subscriptions_missing_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, subscriptions_text="没有内容")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"]
                if s["name"] == "internal_subscriptions_section")
    assert step["ok"] is False


def test_v3_health_trend_missing_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, health_trend_text="暂无")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_health_trend")
    assert step["ok"] is False


def test_v3_share_controls_not_hidden_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, controls_hidden=False)
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_v3_controls_hidden")
    assert step["ok"] is False


def test_v3_share_engineering_fields_leak_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, share_text=SHARE_VISIBLE + " owner paths")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_v3_controls_hidden")
    assert step["ok"] is False
    assert "owner" in step["detail"] or "paths" in step["detail"]


def test_v3_expired_notice_missing_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, expired_text="暂时无法查看")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_expired_notice")
    assert step["ok"] is False
    assert "过期" in step["detail"]


def test_v3_revoked_notice_missing_fails(monkeypatch):
    _install_fake_playwright(monkeypatch, revoked_text="暂时无法查看")
    result, code = e2e.run(timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "share_revoked_notice")
    assert step["ok"] is False
    assert "吊销" in step["detail"]


def test_v3_missing_playwright_skip_contract(monkeypatch, capsys):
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