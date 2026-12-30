# -*- coding: utf-8 -*-
"""T-1627 验收：业务视图只读「外网提交」审核面板静态守卫。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
API_PATH = ROOT / "scripts" / "dashboard_api.py"


def _html() -> str:
    return HTML_PATH.read_text(encoding="utf-8")


def _ext_block(html: str) -> str:
    m = re.search(
        r'<section[^>]*id="bizExtSubmissionsWrap"[^>]*>.*?</section>', html, re.S)
    assert m, "缺少外网提交只读区块 #bizExtSubmissionsWrap"
    return m.group(0)


def _ext_js(html: str) -> str:
    start = html.find("T-1627：")
    assert start >= 0, "缺少 T-1627 外网提交前端脚本"
    end = html.find("T-1562：", start)
    assert end > start, "找不到 T-1627 脚本段落结尾"
    return html[start:end]


def test_external_submissions_dom_markers_and_readonly_copy():
    html = _html()
    block = _ext_block(html)
    for token in (
        'id="bizExtSubmissionsWrap"',
        'data-panel="external-submissions"',
        'id="bizExtAdminToken"',
        'id="bizExtSubmissionsEmpty"',
        'id="bizExtSubmissionsList"',
        "外网提交",
        "只读",
        "暂无外网提交",
    ):
        assert token in block, f"外网提交区块缺少：{token}"
    # 只读：无表单、无写按钮、无折叠 details（保持 T-1383 仅 bizChanges 一个 details）
    assert "<form" not in block
    assert "<button" not in block
    assert "<details" not in block
    assert "<a " not in block and "href=" not in block
    for bad in ("onclick=", "onerror=", "onload=", "javascript:"):
        assert bad not in block.lower(), f"外网提交区块出现危险内联：{bad}"
    # 令牌输入仅本页内存，不预填、不自动保存
    assert 'type="password"' in block
    assert 'autocomplete="off"' in block
    assert "value=" not in re.search(r'<input[^>]*id="bizExtAdminToken"[^>]*>', block).group(0)
    assert "localStorage" not in block and "sessionStorage" not in block


def test_external_submissions_js_calls_admin_api_and_escapes_html():
    html = _html()
    js = _ext_js(html)
    assert "function renderBizExternalSubmissions(" in js
    assert "function loadBizExternalSubmissions(" in js
    assert "function initBizExternalSubmissions(" in js
    assert '"/api/agent/admin/submissions"' in js
    assert 'cache: "no-store"' in js
    assert '"Authorization": "Bearer " + value' in js
    # 展示全部要求字段，并且每个动态字段都走 esc() 转义
    for field in ("submission_id", "card_id", "agent_id", "status", "size",
                  "created_at", "updated_at"):
        assert field in js, f"前端脚本未展示字段：{field}"
    for esc_call in (
        'esc(String(s.submission_id || ""))',
        'esc(String(s.card_id || ""))',
        'esc(String(s.agent_id || ""))',
        'esc(String(s.status || ""))',
        'esc(bizExtFormatSize(s.size))',
        'esc(String(s.created_at || s.updated_at || ""))',
    ):
        assert esc_call in js, f"动态字段缺少 HTML 转义：{esc_call}"
    # 无外链/外库/写接口/写按钮
    for forbidden in ("http://", "https://", "<a ", "href=", "onclick=",
                      "onerror=", "/accept", "/reject", "/download",
                      "/api/agent/tasks", "/api/agent/artifacts"):
        assert forbidden not in js, f"外网提交脚本出现越界内容：{forbidden}"
    for write in ("POST", "PUT", "DELETE", "PATCH", "method:"):
        assert write not in js, f"外网提交脚本出现写方法痕迹：{write}"
    # 令牌不持久化：不写 localStorage/sessionStorage/cookie/document.cookie
    for storage in ("localStorage", "sessionStorage", "document.cookie", "indexedDB"):
        assert storage not in js, f"管理员令牌不应落盘/持久化：{storage}"
    # 危险执行口
    for danger in ("eval(", "new Function", "setTimeout(\"", "innerHTML = s."):
        assert danger not in js, f"出现危险内联/执行：{danger}"
    # 空态覆盖：无 token / 接口失败 / 空列表
    assert "未配置管理令牌" in js
    assert "令牌无效或接口暂不可用" in js
    assert "暂无外网提交" in js
    # 挂载点在业务视图初始化路径，且脚本位于 T-1383 biz_js 切片之外
    assert "initBizExternalSubmissions();" in html
    biz_start = html.find("T-1383：业务视图")
    boot_pos = html.find("function boot()", biz_start)
    t1627_pos = html.find("T-1627：", boot_pos)
    assert 0 < biz_start < boot_pos < t1627_pos


def test_external_submissions_table_and_backend_route_exist():
    html = _html()
    js = _ext_js(html)
    # 画表格列展示 submission_id/card/agent/status/大小/时间
    for col in ("<th>submission_id</th>", "<th>card</th>", "<th>agent</th>",
                "<th>status</th>", "<th>大小</th>", "<th>时间</th>"):
        assert col in js
    # 后端 admin 只读接口存在且要求 admin scope（前端不绕鉴权）
    api_src = API_PATH.read_text(encoding="utf-8")
    assert '"/api/agent/admin/submissions"' in api_src
    assert 'self._agent_gateway_auth(["admin"], path)' in api_src
