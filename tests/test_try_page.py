# -*- coding: utf-8 -*-
"""T-0895 验收：/try.html 沙盒闭环的页面判据。

判据盯着三件容易糊弄的事：
1. 「这是演示」必须先说清楚，再谈动效；
2. 编号 + 回放链接必须真能还原（fragment 承载载荷），哈希不可用时要明说；
3. 不许引外部资源，不许假装有 agent 领取。

跑法：python -m pytest -q tests/test_try_page.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TRY = ROOT / "web" / "try.html"
DASH = ROOT / "web" / "dashboard.html"


def check_try(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 演示声明
    if "这是演示" not in text:
        issues.append("缺「这是演示」声明")
    if "不会真的派活" not in text:
        issues.append("缺「不会真的派活」的边界说明")

    # 2) 三张预置卡（页面用 JS 渲染，判据看数据源里的三个演示编号 + 渲染模板）
    tids = re.findall(r'tid:\s*"(DEMO-\d{2})"', text)
    if len(tids) != 3 or len(set(tids)) != 3:
        issues.append(f"预置任务演示编号不是 3 个（找到 {len(set(tids))} 个不同编号）")
    if re.search(r"T-\d{4}", text):
        issues.append("页面出现真实卡号格式 T-xxxx（演示编号不得占用真实卡号）")
    if "演示编号" not in text or "不对应真实卡" not in text:
        issues.append("缺「演示编号，不对应真实卡」的诚实标注")
    if "data-pick=" not in text:
        issues.append("任务卡没有接活按钮")

    # 3) 凭证：编号 / 时间 / 任务 / 哈希
    for token in ('"try-" + randHex(4)', "claimed_at", "canonical(", "SHA-256"):
        if token not in text:
            issues.append(f"凭证缺要素：{token}")
    if "哈希不可用" not in text:
        issues.append("缺哈希不可用时的降级文案")
    if "crypto.subtle" not in text:
        issues.append("缺 WebCrypto 调用")

    # 4) 回放：fragment 承载 + 自解析
    if "#p=" not in text:
        issues.append("回放链接没有把载荷放进 fragment")
    if "location.hash" not in text:
        issues.append("页面不会解析回放链接")
    if "b64url" not in text:
        issues.append("缺载荷编码函数")

    # 5) 三步字段与落点
    for name in ("claim", "submit", "done"):
        if f'class="name">{name}' not in text:
            issues.append(f"缺步骤 {name}")
    for where in ("leases/", "results/", "state: done"):
        if where not in text:
            issues.append(f"缺真链落点说明：{where}")
    if "待真实验收" not in text:
        issues.append("演示页没有把「未验收」说清楚，容易被当成真交付")

    # 6) 24 小时过期
    if "24" not in text or "localStorage" not in text:
        issues.append("缺 localStorage + 24 小时过期")
    if "已过期" not in text:
        issues.append("缺过期提示文案")

    # 7) 移动端与可点面积
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")
    if "min-height:44px" not in text:
        issues.append("触控目标不足 44px")
    if "@media" not in text:
        issues.append("缺响应式布局")

    # 8) 不许外部资源 / 追踪
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址（不许引 CDN/字体/追踪）")

    # 9) 署名
    if "G6 · hiveteam" not in text:
        issues.append("页脚缺「G6 · hiveteam」署名")

    # 10) T-0921：服务端签发 + 本地离线降级，两种状态必须如实标注
    for token in ("/api/sandbox/claim", "服务端已签发", "本地演示（离线）", "issued_by",
                  "verifyServerClaim"):
        if token not in text:
            issues.append(f"缺服务端签发或离线降级要素：{token}")
    if "不得" in text and "冒充" not in text:
        issues.append("离线降级没有写明不冒充服务端签发")

    return issues


@pytest.fixture(scope="module")
def try_text() -> str:
    assert TRY.exists(), f"页面不存在：{TRY}"
    return TRY.read_text(encoding="utf-8")


def test_try_page_is_clean(try_text):
    assert check_try(try_text) == []


def test_page_is_self_contained(try_text):
    low = try_text.lower()
    assert "http://" not in low and "https://" not in low
    assert "<script src" not in low and "<link rel=\"stylesheet\"" not in low


def test_three_cards_are_distinct_real_shapes(try_text):
    tids = re.findall(r'tid:\s*"(DEMO-\d{2})"', try_text)
    assert len(tids) == 3 and len(set(tids)) == 3
    assert set(tids) == {"DEMO-01", "DEMO-02", "DEMO-03"}
    # T-1372：预置演示编号不再占用真实卡号格式，且有诚实标注
    assert not re.search(r"T-\d{4}", try_text)
    assert "演示编号" in try_text and "不对应真实卡" in try_text


def test_disclaimer_comes_before_the_action(try_text):
    assert try_text.index("这是演示") < try_text.index("我接这个活")


def test_hash_fallback_is_honest(try_text):
    assert "isSecureContext" in try_text
    assert "哈希不可用" in try_text
    # 回放时要么说一致，要么说不一致，不许沉默
    assert "哈希一致" in try_text and "哈希不一致" in try_text


def test_dashboard_has_entry_but_layout_untouched():
    text = DASH.read_text(encoding="utf-8")
    assert 'href="/try.html"' in text
    assert "5 分钟试一次" in text
    # 入口只加一条，不复制整块
    assert text.count('id="tryEntry"') == 1


# ---------------- 反例：证明判据会红 ----------------


def test_missing_demo_notice_is_red(try_text):
    issues = check_try(try_text.replace("这是演示", "这是一次真实领取"))
    assert any("演示" in i for i in issues)


def test_fake_agent_claim_is_red(try_text):
    issues = check_try(try_text.replace("待真实验收", "已由 doubao-win 验收通过"))
    assert any("未验收" in i or "待真实验收" in i for i in issues)


def test_external_cdn_is_red(try_text):
    issues = check_try(try_text.replace("</head>", '<script src="https://cdn.example.com/x.js"></script></head>'))
    assert any("外部" in i for i in issues)


def test_dropping_one_card_is_red(try_text):
    broken = try_text.replace('tid: "DEMO-03"', 'tid: "DEMO-01"')
    issues = check_try(broken)
    assert any("3 个" in i or "编号" in i for i in issues)


def test_real_card_id_in_sandbox_is_red(try_text):
    """T-1372 反例：把演示编号改回真实卡号格式 T-0941 → 判据必须变红。"""
    broken = try_text.replace('tid: "DEMO-01"', 'tid: "T-0941"')
    issues = check_try(broken)
    assert any("真实卡号" in i for i in issues), issues


def test_missing_demo_id_honesty_note_is_red(try_text):
    issues = check_try(try_text.replace("演示编号", "编号").replace("不对应真实卡", "示例"))
    assert any("演示编号" in i or "不对应真实卡" in i for i in issues), issues


# ---------------- T-0921：服务端签发 + 离线降级 ----------------


def test_try_page_has_server_issue_and_offline_fallback(try_text):
    assert 'fetch("/api/sandbox/claim"' in try_text
    assert "服务端已签发" in try_text and "本地演示（离线）" in try_text
    assert "verifyServerClaim" in try_text and "服务端验签通过" in try_text
    # 在线优先，失败才退回本地（函数会提升，所以比较的是调用点：本地回退只在 catch 里、且位于在线请求之后）
    online = try_text.index('fetch("/api/sandbox/claim", {')
    fallback = try_text.rindex("localPick(t, who)")
    assert online < fallback
    assert "catch(function(){" in try_text[online:fallback]


def test_missing_offline_label_is_red(try_text):
    issues = check_try(try_text.replace("本地演示（离线）", "本地演示"))
    assert any("离线" in i for i in issues)