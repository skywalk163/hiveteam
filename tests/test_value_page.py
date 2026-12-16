# -*- coding: utf-8 -*-
"""T-0918 验收：OPC 价值落地面 /value.html + 商业计划书判据。

判据盯着四件容易糊弄的事：
1. 价值页必须直接回答「省在哪」：省时间 / 少返工 / 能对账，并有可算的 ROI 计算器；
2. 估算口径必须先说清楚：这是估算不是承诺、不上传；
3. 价格必须标「拟定 / 尚未上线收费」，不许写成已可购买；
4. 自包含、无外部资源、无追踪；首页入口唯一且不破坏既有入口。

跑法：python -m pytest -q tests/test_value_page.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VALUE = ROOT / "web" / "value.html"
DASH = ROOT / "web" / "dashboard.html"
BP = ROOT / "docs" / "BP-OPC商业计划书.md"


def check_value(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 一句话价值 + 三个价值点
    if "一个人的公司，一支 AI 队伍，一本可查验的账" not in text:
        issues.append("缺一句话价值主张")
    for word in ("省时间", "少返工", "能对账"):
        if word not in text:
            issues.append(f"缺价值点：{word}")

    # 2) 计算器要素与规则
    for token in ('id="cardsPerWeek"', 'id="minutesPerCard"', 'id="hourlyRate"',
                  'id="savePct"', "4.33", "monthlyHours", "monthlyMoney", "yearlyMoney"):
        if token not in text:
            issues.append(f"计算器缺要素：{token}")
    if "toLocaleString" not in text:
        issues.append("计算结果没有做本地化格式化")

    # 3) 估算口径与隐私
    if "估算，不是承诺" not in text:
        issues.append("缺「估算，不是承诺」口径声明")
    if "不上传任何数据" not in text:
        issues.append("缺「不上传任何数据」隐私声明")

    # 4) 三档方案与价格纪律
    for tier in ("免费开源版", "独立版", "协作版"):
        if tier not in text:
            issues.append(f"缺档位：{tier}")
    for price in ("¥99", "¥299"):
        if price not in text:
            issues.append(f"缺拟定价格：{price}")
    if "拟定价格" not in text:
        issues.append("缺「拟定价格」标注")
    if "尚未上线收费" not in text:
        issues.append("缺「尚未上线收费」声明")
    if "稳赚" in text or "保证赚钱" in text:
        issues.append("出现承诺性表述（稳赚 / 保证赚钱）")

    # 5) 真实底数与来源口径
    for token in ("371", "360", "18", "2C4G", "截至 2026-12-16", "/api/summary"):
        if token not in text:
            issues.append(f"缺真实底数 / 口径：{token}")

    # 6) 站内入口
    for href in ('href="/dashboard"', 'href="/try.html"', 'href="/proof.html?tid=T-0915"',
                 'href="/report.html"'):
        if href not in text:
            issues.append(f"缺站内入口：{href}")

    # 7) 自包含 / 无外部资源
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址（不许引 CDN/字体/追踪）")
    if "<script src" in low or 'rel="stylesheet"' in low:
        issues.append("引用了外部脚本 / 样式")

    # 8) 移动端与触控目标
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")
    if "min-height:44px" not in text:
        issues.append("触控目标不足 44px")
    if "@media" not in text:
        issues.append("缺响应式布局")

    # 9) 署名
    if "G6 · hiveteam" not in text:
        issues.append("页脚缺「G6 · hiveteam」署名")

    return issues


@pytest.fixture(scope="module")
def value_text() -> str:
    assert VALUE.exists(), f"页面不存在：{VALUE}"
    return VALUE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def bp_text() -> str:
    assert BP.exists(), f"商业计划书不存在：{BP}"
    return BP.read_text(encoding="utf-8")


def test_value_page_is_clean(value_text):
    assert check_value(value_text) == []


def test_dashboard_has_single_value_entry_and_keeps_try(value_text):
    text = DASH.read_text(encoding="utf-8")
    assert 'href="/value.html"' in text
    assert text.count('id="valueEntry"') == 1
    # 既有入口不被破坏
    assert text.count('id="tryEntry"') == 1
    assert "5 分钟试一次" in text


def test_bp_covers_five_required_sections(bp_text):
    for section in ("市场分析", "产品介绍", "盈利模式", "实施计划", "个人独立推进的可行性"):
        assert section in bp_text, f"商业计划书缺章节：{section}"


def test_bp_has_sources_and_estimate_discipline(bp_text):
    assert "估算" in bp_text and "假设" in bp_text
    assert "https://www.sz.gov.cn/" in bp_text
    assert "中国税务报" in bp_text or "shenzhen.chinatax.gov.cn" in bp_text
    assert "不是已发生的收入或承诺" in bp_text


def test_bp_maps_upgrade_cards(bp_text):
    for tid in ("T-0918", "T-0919", "T-0920", "T-0921", "T-0922"):
        assert tid in bp_text, f"商业计划书缺升级卡索引：{tid}"


def test_bp_states_no_paid_launch(bp_text):
    assert "拟定价格" in bp_text
    assert "尚未上线收费" in bp_text
    assert "不碰真实资金" in bp_text


# ---------------- 反例：证明判据会红 ----------------


def test_missing_estimate_notice_is_red(value_text):
    broken = value_text.replace("估算，不是承诺", "大概就是这样")
    issues = check_value(broken)
    assert any("估算" in i for i in issues)


def test_fake_launched_price_is_red(value_text):
    broken = value_text.replace("拟定价格 · 尚未上线收费", "已上线收费，立即购买")
    issues = check_value(broken)
    assert any("拟定" in i or "尚未上线" in i for i in issues)


def test_external_cdn_is_red(value_text):
    broken = value_text.replace("</head>", '<script src="https://cdn.example.com/x.js"></script></head>')
    issues = check_value(broken)
    assert any("外部" in i for i in issues)


def test_promise_language_is_red(value_text):
    broken = value_text.replace("这是估算，不是承诺", "保证赚钱，稳赚不赔")
    issues = check_value(broken)
    assert any("承诺" in i for i in issues)


def test_missing_calculator_input_is_red(value_text):
    broken = value_text.replace('id="hourlyRate"', 'id="rateX"')
    issues = check_value(broken)
    assert any("hourlyRate" in i for i in issues)