# -*- coding: utf-8 -*-
"""T-0897 验收：战报卡 /report.html 的判据。

战报卡最容易变成「好看的假数字」。判据盯四件事：
1. 数字必须来自 /api/summary 的 counts，不许写死；
2. 取不到就显示「--」并说明，不许估；
3. 3:4 画布是 1080×1440，导出是本地 canvas，不引外部库；
4. 一句人话里要带数字，不能只有口号。

跑法：python -m pytest -q tests/test_report_page.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "web" / "report.html"


def check_report(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 数据来源
    if "/api/summary" not in text:
        issues.append("没有调 /api/summary")
    if 'cache: "no-store"' not in text:
        issues.append("请求没有禁用缓存")
    for key in ("counts", "c.done", "c.total", "today_done"):
        if key not in text:
            issues.append(f"没有读 {key}")

    # 2) 取不到时的降级
    if '"--"' not in text:
        issues.append("缺「--」占位")
    if "不拿假数字顶" not in text:
        issues.append("缺「不拿假数字顶」的说明")
    if "不估算" not in text:
        issues.append("缺「不估算」的声明")

    # 3) 3:4 + 1080×1440
    if "aspect-ratio:3/4" not in text and "aspect-ratio: 3/4" not in text:
        issues.append("卡片不是 3:4")
    if "W = 1080" not in text or "H = 1440" not in text:
        issues.append("导出画布不是 1080×1440")
    if "canvas.width = W" not in text:
        issues.append("导出没有按 1080 宽建画布")

    # 4) 本地导出
    if "toDataURL" not in text or "a.download" not in text:
        issues.append("缺本地 PNG 导出")
    if "createElement(\"canvas\")" not in text:
        issues.append("导出不是用 canvas 画的")

    # 5) 一句人话带数字
    if "件是今天收的" not in text:
        issues.append("缺「一句人话」模板")
    if 'String(s.done)' not in text:
        issues.append("一句人话里没带数字")

    # 6) 不引外部资源
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址")

    # 7) 移动端
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")
    if "clamp(" not in text:
        issues.append("字号没有随屏幕缩放")

    return issues


@pytest.fixture(scope="module")
def report_text() -> str:
    assert REPORT.exists(), f"页面不存在：{REPORT}"
    return REPORT.read_text(encoding="utf-8")


def test_report_page_is_clean(report_text):
    assert check_report(report_text) == []


def test_no_hardcoded_business_numbers(report_text):
    """页面里不许出现写死的业务数字（336 / 356 这类），数字只能来自接口。"""
    assert "336" not in report_text
    assert "356" not in report_text


def test_export_size_matches_aspect(report_text):
    assert "1080 / 1440" in report_text or ("W = 1080" in report_text and "H = 1440" in report_text)
    assert "aspect-ratio:3/4" in report_text


# ---------------- 反例 ----------------


def test_missing_dash_placeholder_is_red(report_text):
    issues = check_report(report_text.replace('"--"', '"0"'))
    assert any("--" in i for i in issues)


def test_no_store_removed_is_red(report_text):
    issues = check_report(report_text.replace('cache: "no-store"', 'cache: "force-cache"'))
    assert any("缓存" in i for i in issues)


def test_external_lib_is_red(report_text):
    issues = check_report(report_text.replace("</head>", '<script src="https://cdn.example.com/html2canvas.js"></script></head>'))
    assert any("外部" in i for i in issues)


def test_wrong_aspect_is_red(report_text):
    issues = check_report(report_text.replace("aspect-ratio:3/4", "aspect-ratio:16/9"))
    assert any("3:4" in i for i in issues)