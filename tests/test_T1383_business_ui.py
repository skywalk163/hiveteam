# -*- coding: utf-8 -*-
"""T-1383 验收：业务视图页面 ?view=business（纯文本/结构自检）。

覆盖：
  * ?view=business / &series= 识别与深链；
  * 按组选择 + 一屏三问结构（正在验证什么 / 已经能用什么 / 卡在等谁）+ 本阶段明确不做常驻不折叠；
  * 「需要您确认」标记、blocked 置顶（needs_you 排前）、「待补 demo」单列；
  * 折叠交互钩子（ready 结果卡默认折叠 details、点开看详情与 demo 链接）；
  * demo 链接渲染（target=_blank + rel=noopener noreferrer，拒绝 javascript:/data:）；
  * 只读：业务视图块内无领取/提交/签字/编辑控件，无写接口调用，只调 GET /api/business；
  * 不破坏原有平铺看板 DOM 与 boot 路径；docs 有增量说明。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
DOC_PATH = ROOT / "docs" / "业务视图.md"


def _html() -> str:
    assert HTML_PATH.is_file()
    return HTML_PATH.read_text(encoding="utf-8")


def _script(html: str) -> str:
    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I)
    assert blocks, "缺少 script 块"
    return "\n".join(blocks)


def _biz_html(html: str) -> str:
    start = html.find('id="businessApp"')
    assert start >= 0, "缺少 #businessApp 业务视图容器"
    end = html.find("<script", start)
    assert end > start
    return html[start:end]


def _biz_js(script: str) -> str:
    start = script.find("T-1383：业务视图")
    assert start >= 0, "脚本里缺少业务视图代码段（T-1383）"
    end = script.find("function boot()", start)
    assert end > start, "找不到业务视图段结尾的 boot()"
    return script[start:end]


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


# --------------------------------------------------------------------------- #
# 入口识别与深链
# --------------------------------------------------------------------------- #
def test_business_view_param_detection_and_series_deeplink():
    script = _script(_html())
    is_biz = _func(script, "isBusinessView")
    assert "view=business" in is_biz
    assert "location.search" in is_biz
    series = _func(script, "bizSeriesFromUrl")
    assert "series=" in series
    assert "decodeURIComponent" in series
    init = _func(script, "initBusinessView")
    assert "bizSeriesFromUrl" in init
    assert "loadBusiness(series)" in init
    assert "loadBusinessGroups()" in init
    # 切换组替换地址栏为 ?view=business&series=<组名>
    bind = _func(script, "bindBusinessEvents")
    assert "history.replaceState" in bind
    assert "?view=business&series=" in bind
    assert "encodeURIComponent(name)" in bind


def test_boot_branches_to_business_view_early_without_touching_flat_dashboard():
    script = _script(_html())
    boot = _func(script, "boot")
    assert re.search(r'if\s*\(\s*isBusinessView\(\)\s*\)\s*\{\s*initBusinessView\(\);\s*return;\s*\}', boot)
    # 业务模式隐藏工程看板 wrap，显示独立业务容器
    init = _func(script, "initBusinessView")
    assert 'document.querySelector(".wrap")' in init
    assert 'wrap.style.display = "none"' in init
    assert 'app.hidden = false' in init
    # 原有平铺看板路径仍保留在 return 之后
    assert "renderBuildStamp();" in boot
    assert "loadBoard();" in boot
    html = _html()
    for st in ("ready", "assigned", "running", "submitted", "done"):
        assert f'id="col-{st}"' in html
    assert 'var viewMode = "flat"' in script


# --------------------------------------------------------------------------- #
# 页面结构：按组选择 + 三问 + 明确不做常驻
# --------------------------------------------------------------------------- #
def test_business_html_has_group_picker_and_three_questions():
    block = _biz_html(_html())
    for token in (
        'id="bizGroupPicker"', 'id="bizGroupList"',
        'id="bizGroupHead"', 'id="bizGroupTitle"', 'id="bizStage"',
        'id="bizNextConfirmWrap"', 'id="bizNextConfirm"', '下次确认',
        'id="bizQValidating"', 'data-question="validating"', "正在验证什么",
        "假设", "最小实验", "预计结论", 'id="bizHypothesis"', 'id="bizExperiment"', 'id="bizExpected"',
        'id="bizQReady"', 'data-question="ready"', "已经能用什么",
        'id="bizQBlocked"', 'data-question="blocked"', "卡在等谁",
        'id="bizReadyList"', 'id="bizPendingWrap"', "待补 demo", 'id="bizBlockedList"',
        'id="bizOutOfScope"', "本阶段明确不做", 'id="bizOutOfScopeList"',
        "最近调整",
    ):
        assert token in block, f"业务视图静态结构缺少：{token}"
    # 无值如实显示「暂无」
    assert "暂无" in block
    assert ">暂无<" in block


def test_business_script_renders_three_questions_and_empty_placeholders():
    script = _script(_html())
    biz_js = _biz_js(script)
    assert "function bizNo(" in biz_js and '"暂无"' in biz_js
    render = _func(script, "renderBusiness")
    assert 'bizNo(v.hypothesis)' in render
    assert 'bizNo(v.experiment)' in render
    assert 'bizNo(v.expected || v.stage)' in render
    assert "renderBusinessReady(d.ready" in render
    assert "renderBusinessPending(d.pending_demo" in render
    assert "renderBusinessBlocked(d.blocked" in render
    assert "renderBusinessOutOfScope(d.out_of_scope" in render
    head = _func(script, "renderBusinessGroupHead")
    assert 'stage || "暂无"' in head
    assert "bizNextConfirm" in head and "next" in head
    # 无则显示：下次确认没值就 hidden
    assert "wrap.hidden = true" in head or "wrap.hidden = true;" in head


def test_explicit_out_of_scope_is_persistent_not_collapsible():
    block = _biz_html(_html())
    # 排除区是 section 且带 data-persistent，不在任何 <details> 里
    m = re.search(r"<section[^>]*id=\"bizOutOfScope\"[^>]*>", block)
    assert m, "本阶段明确不做必须是 section"
    tag = m.group(0)
    assert 'data-persistent="true"' in tag
    # 只允许 bizChanges 一个 <details>；它的闭合之前不能包含 bizOutOfScope
    details_blocks = re.findall(r"<details\b.*?</details>", block, re.S)
    assert len(details_blocks) == 1
    assert 'id="bizChanges"' in details_blocks[0]
    assert "bizOutOfScope" not in details_blocks[0]
    # 常驻区块在 details 之前、且不是 <details>
    assert block.find('id="bizOutOfScope"') < block.find("<details")
    assert 'id="bizOutOfScope"' not in block[block.find("<details"):block.find("</details>")]


def test_group_buttons_show_name_task_count_blocked_count():
    script = _script(_html())
    fn = _func(script, "renderBizGroupList")
    assert "biz-group-btn" in fn
    assert "data-series" in fn
    assert "biz-group-name" in fn
    assert "任务 " in fn and "阻塞 " in fn
    assert "aria-pressed" in fn
    # 未带 series 时先请求组列表（T-1399 起走 overview=1 总览接口）
    groups_fn = _func(script, "loadBusinessGroups")
    assert '"/api/business' in groups_fn
    assert "overview=1" in groups_fn
    assert "groups" in groups_fn


# --------------------------------------------------------------------------- #
# 已经能用什么 / 待补 demo / 折叠 / demo 链接
# --------------------------------------------------------------------------- #
def test_ready_cards_are_collapsible_with_demo_link_and_acceptor():
    script = _script(_html())
    biz_js = _biz_js(script)
    ready = _func(script, "renderBusinessReady")
    assert "<details class=\"biz-card biz-result-card\"" in ready
    assert "<summary" in ready
    assert "open" not in ready.split("<details")[1].split(">")[0], "ready 卡默认必须折叠（不能带 open）"
    assert "biz-card-title" in ready and "biz-tag biz-ready" in ready
    assert "验收人：" in ready and "r.acceptor" in ready
    assert "biz-demo-link" in ready
    assert 'target="_blank"' in ready and 'rel="noopener noreferrer"' in ready
    assert "r.demo_ref" in ready and "data-demo-ref" in ready
    assert "查看 demo" in ready
    # demo 链接安全：javascript:/data: 等非 http(s) scheme 被拒绝
    safe = _func(script, "bizSafeUrl")
    assert "/^[a-z][a-z0-9+.-]*:/i" in safe and "/^https?:/i" in safe
    # 待补 demo 单独渲染，不混进 ready
    pending = _func(script, "renderBusinessPending")
    assert "biz-pending" in pending
    assert "待补 demo" in pending
    assert "bizReadyList" not in pending
    # blocked 置顶：needs_you=true 排最前，并显示「需要您确认」
    blocked = _func(script, "renderBusinessBlocked")
    assert "needs_you === true" in blocked
    assert "biz-needs-you" in blocked
    assert "需要您确认" in blocked
    assert ".sort(" in blocked
    # 业务视图段内不展示工程噪音关键词
    for noise in ("commit", "测试覆盖率", "token", "Agent 对话", "coverage"):
        assert noise not in biz_js, f"业务视图脚本出现工程噪音：{noise}"


# --------------------------------------------------------------------------- #
# 调用 /api/business 与只读
# --------------------------------------------------------------------------- #
def test_business_view_calls_api_business_only():
    script = _script(_html())
    biz_js = _biz_js(script)
    fetch = _func(script, "bizFetch")
    assert "fetch(path, {cache: \"no-store\"})" in fetch
    load = _func(script, "loadBusiness")
    assert '"/api/business?series=" + encodeURIComponent(series)' in load
    groups = _func(script, "loadBusinessGroups")
    assert '"/api/business"' in groups
    # 只读：不出现写方法/写接口
    for forbidden in ("POST", "PUT", "DELETE", "PATCH",
                      "/api/sandbox/claim", "/api/sandbox/submit", "/api/agent/report",
                      "/api/proposals", "method:"):
        assert forbidden not in biz_js, f"业务视图脚本出现写痕迹：{forbidden}"


def test_business_view_block_has_no_write_action_controls():
    block = _biz_html(_html())
    script = _script(_html())
    biz_js = _biz_js(script)
    # 静态块里没有任何表单/提交按钮；动态生成的按钮只有选组按钮
    assert "<form" not in block
    assert 'type="submit"' not in block
    static_buttons = re.findall(r"<button\b[^>]*>(.*?)</button>", block, re.S)
    for label in static_buttons:
        for forbidden in ("领取", "提交", "签字", "编辑", "合入", "重试"):
            assert forbidden not in label
    # 动态按钮文案只有组名/任务数/阻塞数，不含写动作
    for forbidden in ("领取", "提交", "签字", "编辑", "合入"):
        assert forbidden not in biz_js, f"业务视图脚本出现写动作词：{forbidden}"
    # 业务视图只读文案可见
    assert "只读" in block
    # 后端 do_POST 仅放行健康台账白名单路由，不新增其他 /api/business 写路由（T-1558）
    api_src = (ROOT / "scripts" / "dashboard_api.py").read_text(encoding="utf-8")
    post_body = api_src.split("def do_POST", 1)[1].split("def _handle_tasks", 1)[0]
    assert '"/api/business/health/record"' in post_body
    whitelist = "/api/business/health/record"
    assert post_body.replace(whitelist, "").find("/api/business") < 0


# --------------------------------------------------------------------------- #
# 文档与回归
# --------------------------------------------------------------------------- #
def test_docs_has_page_url_and_structure_section():
    text = DOC_PATH.read_text(encoding="utf-8")
    assert "view=business&series=" in text
    assert "bizOutOfScope" in text
    assert "biz-result-card" in text
    assert "biz-demo-link" in text


def test_script_syntax_braces_balanced():
    script = _script(_html())
    assert script.count("{") == script.count("}")
    assert script.count("(") == script.count(")")
    assert script.count("[") == script.count("]")
