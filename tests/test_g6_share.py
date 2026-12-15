# -*- coding: utf-8 -*-
"""T-0901 验收：分享按钮、榜单入口、三版文案。

判据盯三件事：不追踪、不吹牛、链接能点。
- 分享链接不许带 utm / ref / 用户标识；
- 文案不许出现「第一 / 唯一 / 保证」这类没法核的词；
- 榜单入口只加一处，不复制整节。

跑法：python -m pytest -q tests/test_g6_share.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "web" / "report.html"
DASH = ROOT / "web" / "dashboard.html"
COPY = ROOT / "docs" / "G6-传播文案.md"

FORBIDDEN = ("第一", "唯一", "最强", "国家级", "官方指定", "保证", "稳赚", "包过", "累计服务", "扫码领")


def sections(text: str) -> dict[str, str]:
    parts = re.split(r"(?m)^##\s+(.+?)\s*$", text)
    out = {}
    for i in range(1, len(parts) - 1, 2):
        out[parts[i].strip()] = parts[i + 1]
    return out


def plain(text: str) -> str:
    """去掉代码块围栏与多余空白，用来量长度、扫词。"""
    text = re.sub(r"^```.*$", "", text, flags=re.M)
    return re.sub(r"\s+", "", text)


def check_report(text: str) -> list[str]:
    issues = []
    low = text.lower()
    if 'id="share"' not in text:
        issues.append("缺分享按钮")
    if "navigator.share" not in text:
        issues.append("缺系统分享")
    if "clipboard.writeText" not in text:
        issues.append("缺复制降级")
    if "window.prompt" not in text:
        issues.append("缺手动复制兜底")
    if "location.origin + location.pathname" not in text:
        issues.append("分享链接不是纯地址")
    if "utm_" in low or "?ref=" in low or "&ref=" in low:
        issues.append("链接带了追踪参数")
    if "看榜单" not in text or "#leaderboard" not in text:
        issues.append("缺榜单入口")
    return issues


def check_dashboard(text: str) -> list[str]:
    issues = []
    if text.count('id="leaderboard"') != 1:
        issues.append("战绩榜锚点不是恰好一处")
    if text.count('href="#leaderboard"') != 1:
        issues.append("榜单入口不是恰好一处")
    if "非货币声誉分" not in text:
        issues.append("缺「非货币声誉分」的说明")
    return issues


def check_copy(text: str) -> list[str]:
    issues = []
    sec = sections(text)
    wanted = {"A": "文案 A", "B": "文案 B", "C": "文案 C"}
    bodies = {}
    for key, prefix in wanted.items():
        hit = next((v for k, v in sec.items() if k.startswith(prefix)), None)
        if hit is None:
            issues.append(f"缺{prefix}")
            continue
        bodies[key] = hit
        if "{" not in hit:
            issues.append(f"{prefix}没有数字占位符")
        for word in FORBIDDEN:
            if word in hit:
                issues.append(f"{prefix}出现禁忌词「{word}」")
        if "utm_" in hit or "?ref=" in hit:
            issues.append(f"{prefix}带追踪参数")
    lengths = {"A": 120, "B": 220, "C": 520}
    for key, body in bodies.items():
        # 只量代码块里的正文；下面的「配图 / 顺序」是说明，不算文案。
        m = re.search(r"```[^\n]*\n(.*?)```", body, re.S)
        n = len(plain(m.group(1) if m else body))
        if n > lengths[key]:
            issues.append(f"文案 {key} 太长：{n} 字（上限 {lengths[key]}）")
    if "不带 utm" not in text and "不带任何追踪参数" not in text:
        issues.append("没写清「链接不带追踪参数」")
    return issues


@pytest.fixture(scope="module")
def report_text():
    assert REPORT.exists()
    return REPORT.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def dash_text():
    return DASH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def copy_text():
    assert COPY.exists()
    return COPY.read_text(encoding="utf-8")


def test_report_share_is_clean(report_text):
    assert check_report(report_text) == []


def test_dashboard_entry_is_clean(dash_text):
    assert check_dashboard(dash_text) == []


def test_copy_is_clean(copy_text):
    assert check_copy(copy_text) == []


def test_copy_has_three_versions_with_numbers(copy_text):
    sec = sections(copy_text)
    for prefix in ("文案 A", "文案 B", "文案 C"):
        body = next(v for k, v in sec.items() if k.startswith(prefix))
        assert "{done}" in body
        assert "{" in body


def test_report_numbers_feed_share_text(report_text):
    """分享文案必须用 stats，不许写死数字。"""
    assert "shareText" in report_text
    assert "stats.done" in report_text and "stats.total" in report_text


# ---------------- 反例 ----------------

def test_tracking_param_is_red(report_text):
    broken = report_text.replace("return location.origin + location.pathname;",
                                 'return location.origin + location.pathname + "?utm_source=x";')
    issues = check_report(broken)
    assert any("追踪" in i for i in issues)


def test_missing_fallback_is_red(report_text):
    broken = report_text.replace("window.prompt", "console.log")
    issues = check_report(broken)
    assert any("兜底" in i for i in issues)


def test_absolute_claim_is_red(copy_text):
    broken = copy_text.replace("我们把 {done} 件事做完了", "我们是唯一的 {done} 件")
    issues = check_copy(broken)
    assert any("禁忌词" in i for i in issues)


def test_double_anchor_is_red(dash_text):
    broken = dash_text.replace('<section class="panel" id="leaderboard"',
                               '<section class="panel" id="leaderboard" data-x="1" id="leaderboard"')
    issues = check_dashboard(broken)
    assert any("锚点" in i for i in issues)