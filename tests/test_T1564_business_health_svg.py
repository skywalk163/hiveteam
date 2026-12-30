# -*- coding: utf-8 -*-
"""T-1564 验收：健康趋势内联 SVG（web/dashboard.html 业务视图健康区）。

覆盖：内联 <svg> 迷你图（polyline + circle，无外链/外部库/写按钮）、
ok/warn 点颜色区分与 title 提示、空态文案、不改变 API 字段、T-1383 只读约束保持。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / "web" / "dashboard.html"


def _script() -> str:
    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", HTML.read_text(encoding="utf-8"),
                        re.S | re.I)
    assert blocks
    return "\n".join(blocks)


def _func(name: str) -> str:
    script = _script()
    m = re.search(r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", script)
    assert m, f"找不到函数 {name}"
    depth = 0
    for idx in range(m.end() - 1, len(script)):
        ch = script[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script[m.start():idx + 1]
    raise AssertionError(f"函数 {name} 花括号不配对")


def test_health_trend_renders_inline_svg_without_external_links():
    html = HTML.read_text(encoding="utf-8")
    assert 'id="bizHealthTrend"' in html
    render = _func("renderBusinessHealthTrend")
    assert "<svg" in render and "</svg>" in render
    assert "<polyline" in render and "<circle" in render
    assert "role=\"img\"" in render and "aria-label=" in render
    assert "#2e7d32" in render and "#c62828" in render
    assert "<title>" in render
    assert "健康趋势：暂无历史" in render
    # 无外链、无外部库、无写按钮
    assert "<script src=" not in html
    assert "http://" not in render and "https://" not in render
    assert "<button" not in render


def test_health_history_api_contract_unchanged():
    view = (ROOT / "scripts" / "business_view.py").read_text(encoding="utf-8")
    assert "hiveteam.business-health-history/v1" in view
    assert '"points"' in view
    api = (ROOT / "scripts" / "dashboard_api.py").read_text(encoding="utf-8")
    assert "/api/business/health/history" in api


def test_business_view_read_only_still_holds():
    script = _script()
    start = script.find("T-1383：业务视图")
    assert start >= 0
    end = script.find("function boot()", start)
    assert end > start
    biz_js = script[start:end]
    for forbidden in ("POST", "PUT", "DELETE", "PATCH", "method:"):
        assert forbidden not in biz_js
