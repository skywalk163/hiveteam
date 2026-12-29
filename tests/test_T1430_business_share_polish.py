# -*- coding: utf-8 -*-
"""T-1430 验收：只读页增强——打印样式 / 一键复制摘要 / 术语 tooltip。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")


def _between(start, end):
    assert start in HTML, start
    i = HTML.index(start)
    j = HTML.index(end, i)
    return HTML[i:j]


def test_print_styles_present_and_scoped():
    assert "@media print" in HTML
    block = _between("@media print", "</style>")
    # 隐藏导航/按钮/分享提示，白底黑字，避免截断关键块
    for token in (".biz-top-right", "button", ".biz-link", "#bizGroupPicker",
                  "background:#fff", "color:#000", "break-inside:avoid", "page-break-inside:avoid"):
        assert token in block, token
    assert ".biz-q" in block and ".biz-persistent" in block
    # 打印样式不得误改屏幕基础样式
    pre = HTML[:HTML.index("@media print")]
    assert "break-inside:avoid" not in pre


def test_copy_summary_button_and_fallback():
    assert 'id="bizCopyBtn"' in HTML and "复制摘要" in HTML
    assert 'id="bizCopyStatus"' in HTML and "已复制" in HTML
    fn = _between("function copyBusinessSummary", "function renderBusiness(d)")
    assert "navigator.clipboard" in fn and "navigator.clipboard.writeText(text)" in fn
    assert "bizLegacyCopy" in fn
    legacy = _between("function bizLegacyCopy", "function bizShowCopied")
    assert "document.createElement(\"textarea\")" in legacy
    assert "document.execCommand(\"copy\")" in legacy
    bind = _between("function bindBusinessEvents", "function refreshBusinessView")
    assert "bizCopyBtn" in bind and "copyBusinessSummary()" in bind


def test_copy_text_covers_three_questions_and_only_reads_dom():
    fn = _between("function bizCopySummaryText", "function bizLegacyCopy")
    for token in ("正在验证什么", "已经能用什么", "卡在等谁", "本阶段明确不做",
                  "bizGroupTitle", "bizHypothesis", "bizReadyList", "bizBlockedList",
                  "bizOutOfScopeList", "bizPendingList"):
        assert token in fn, token
    # 仅从已渲染的外部投影 DOM 收集，不请求接口、不引用内部工程字段
    for forbidden in ("fetch(", "/api/", "state", "blocked_reason", "card_title",
                      "owner", "paths", "verify", "commit"):
        assert forbidden not in fn, forbidden


def test_share_mode_keeps_copy_and_glossary_enhancements():
    # share 只读模式与内部分支都走同一 renderBusiness，复制按钮/术语都在通用 DOM 中
    assert 'id="businessApp"' in HTML and 'id="bizQValidating"' in HTML
    shared = _between("function loadSharedBusiness", "function enterBusinessShareMode")
    assert "renderBusiness" in shared
    render = _between("function renderBusiness(d)", "function showBusinessNotice")
    assert "renderBusinessGlossary(d)" in render
    # 头部按钮不区分 share/内部模式隐藏
    header = _between('<div class="biz-top-right">', '</header>')
    assert 'id="bizCopyBtn"' in header


def test_glossary_tooltip_and_empty_state():
    fn = _between("function renderBusinessGlossary", "function bizFormatMetricDuration")
    assert 'title="' in fn and "biz-term" in fn and "meaning" in fn
    assert "wrap.hidden = true" in fn  # 无 glossary 时隐藏空块
    css = _between(".biz-term{", "}")
    assert "cursor:help" in css


def test_no_third_party_js_or_internal_fields_exposed_in_copy_ui():
    assert "cdn." not in HTML.lower()
    assert "biz-copy-status" in HTML
    assert "innerHTML" in HTML  # 业务视图沿用转义后的 DOM 渲染
