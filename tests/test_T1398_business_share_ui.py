# -*- coding: utf-8 -*-
"""T-1398 验收：客户只读模式页面 ?view=business&share=<token>（纯文本/结构自检）。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
DOC_PATH = ROOT / "docs" / "业务视图-客户只读链接.md"


def _html() -> str:
    assert HTML_PATH.is_file()
    return HTML_PATH.read_text(encoding="utf-8")


def _script(html: str) -> str:
    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I)
    assert blocks, "缺少 script 块"
    return "\n".join(blocks)


def _func(script: str, name: str) -> str:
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


def test_share_param_detection_and_single_decode():
    script = _script(_html())
    share_fn = _func(script, "bizShareFromUrl")
    assert "share=" in share_fn
    assert "decodeURIComponent" in share_fn
    assert "location.search" in share_fn
    init = _func(script, "initBusinessView")
    assert "bizShareFromUrl()" in init
    assert "bizShareValue" in init
    assert "loadSharedBusiness(bizShareValue)" in init
    assert "enterBusinessShareMode()" in init


def test_shared_requests_only_carry_share_no_series():
    script = _script(_html())
    shared = _func(script, "loadSharedBusiness")
    assert '"/api/business?share=" + encodeURIComponent(shareVal)' in shared
    assert "series=" not in shared
    # 普通业务视图路径仍保留
    load = _func(script, "loadBusiness")
    assert '"/api/business?series=" + encodeURIComponent(series)' in load
    groups = _func(script, "loadBusinessGroups")
    assert '"/api/business"' in groups


def test_share_mode_hides_picker_and_engineering_entry():
    script = _script(_html())
    enter = _func(script, "enterBusinessShareMode")
    assert 'bizGroupPicker' in enter and "hidden = true" in enter
    assert 'bizBackLink' in enter and "hidden = true" in enter
    # 渲染组列表时客户只读模式不渲染
    render = _func(script, "renderBusiness")
    assert "if (!bizShareValue) renderBizGroupList" in render
    # 客户只读页不出现可见的令牌回显文案
    block = _html()
    assert "bizShareValue" not in block.split("id=\"businessApp\"")[1].split("<script")[0]


def test_share_error_copy_and_status_mapping():
    script = _script(_html())
    assert "链接已失效或已撤销，请联系您的对接人" in script
    shared = _func(script, "loadSharedBusiness")
    assert "st === 401" in shared
    assert "BIZ_SHARE_EXPIRED_TEXT" in shared
    assert "st === 403" in shared
    assert "无权查看" in shared
    assert "showBusinessShareError" in shared
    err_fn = _func(script, "showBusinessShareError")
    assert "bizEmptyState" in err_fn
    assert "hidden = false" in err_fn


def test_normal_business_view_unchanged():
    script = _script(_html())
    assert "function isBusinessView" in script
    script_biz_html = _html()
    assert 'id="bizGroupPicker"' in script_biz_html
    assert 'id="bizBackLink"' in script_biz_html
    boot = _func(script, "boot")
    assert "isBusinessView()" in boot
    assert "initBusinessView()" in boot


def test_docs_covers_mint_revoke_rotate_and_boundaries():
    assert DOC_PATH.is_file(), "缺少客户只读链接文档"
    text = DOC_PATH.read_text(encoding="utf-8")
    for token in ("view=business&share=", "mint", "revoke", "HIVE_BUSINESS_SHARE_SECRET",
                  "HIVE_BUSINESS_SHARE_LEDGER", "HIVE_BUSINESS_SHARE_AUDIT",
                  "TTL", "轮换", "审计", "不能看到"):
        assert token in text, f"文档缺少：{token}"


def test_script_syntax_braces_balanced():
    script = _script(_html())
    assert script.count("{") == script.count("}")
    assert script.count("(") == script.count(")")
    assert script.count("[") == script.count("]")