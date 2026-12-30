# -*- coding: utf-8 -*-
"""T-1569 验收：真实浏览器 E2E v4（运营总览/分享令牌区/健康 SVG/卡片导出入口）。

注入假 playwright 覆盖 v4 新步骤，同时验证旧 v3 步骤兼容；
缺 playwright 时 --allow-skip --json ok/skipped=true；新步骤失败如实红灯。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import business_browser_e2e as e2e  # noqa: E402
from test_T1510_business_browser_e2e_v3 import _install_fake_playwright  # noqa: E402


def test_v4_walkthrough_all_steps_pass(monkeypatch):
    _install_fake_playwright(monkeypatch)
    result, code = e2e.run(allow_skip=False, timeout=10, port=0)
    assert code == 0, result
    assert result["ok"] is True and result["skipped"] is False
    names = [s["name"] for s in result["steps"]]
    for expected in (*e2e.V3_STEP_NAMES, *e2e.V4_STEP_NAMES):
        assert expected in names, expected
    for step in result["steps"]:
        assert step["ok"] is True, step
        assert set(step) == {"name", "ok", "detail"}


def test_v4_missing_playwright_allows_skip(monkeypatch):
    monkeypatch.delitem(sys.modules, "playwright", raising=False)
    monkeypatch.delitem(sys.modules, "playwright.sync_api", raising=False)
    result, code = e2e.run(allow_skip=True, timeout=10, port=0)
    assert code == 0
    assert result["ok"] is True and result["skipped"] is True
    assert result["reason"] == "playwright_missing"


def test_v4_health_svg_missing_fails(monkeypatch):
    _install_fake_playwright(monkeypatch)
    import playwright.sync_api as psa

    real_factory = psa.sync_playwright

    class NoSvgCtx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        class chromium:
            @staticmethod
            def launch(headless=True):
                inner_browser = real_factory().__enter__().chromium.launch(headless=headless)

                class Browser:
                    @staticmethod
                    def new_page():
                        pg = inner_browser.new_page()

                        class PageProxy:
                            def __getattr__(self, name):
                                return getattr(pg, name)

                            def goto(self, url, **kwargs):
                                res = pg.goto(url, **kwargs)
                                pg.html = pg.html.replace("biz-health-spark", "")
                                return res

                        return PageProxy()

                    @staticmethod
                    def close():
                        inner_browser.close()

                return Browser()

    monkeypatch.setattr(psa, "sync_playwright", lambda: NoSvgCtx())
    result, code = e2e.run(allow_skip=False, timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_health_svg")
    assert step["ok"] is False
    assert result["reason"] == "step_failed: internal_health_svg"


def test_v4_ops_api_broken_fails(monkeypatch):
    _install_fake_playwright(monkeypatch)
    orig = e2e._http_probe

    def probe(url):
        if "/api/business/ops?" in url:
            return 500, "application/json", '{"error":"boom"}'
        return orig(url)

    monkeypatch.setattr(e2e, "_http_probe", probe)
    result, code = e2e.run(allow_skip=False, timeout=10, port=0)
    assert code == 1
    step = next(s for s in result["steps"] if s["name"] == "internal_ops_api")
    assert step["ok"] is False
