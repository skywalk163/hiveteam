# -*- coding: utf-8 -*-
"""T-1381 验收：看板「按组（series）折叠视图」+ Discovery 小徽章（平铺保持默认）。

纯文本/结构自检，不起服务、不依赖浏览器：
  * 「平铺 / 按组」切换控件存在，默认平铺；
  * 按组视图按 series 分组、无 series 归「未分组」、组头显示任务数/阻塞数；
  * 组内卡片默认折叠、点组头展开/收起、无 series 数据给空态；
  * 阻塞数优先 series[].blocked，回退 blocked_reason 非空 或 state == "blocked"；
  * 徽章条件：signed→✓ Discovery，pending/expired→待 Discovery，其余不显示；
  * 按组视图下搜索/筛选仍可用（cardMatches、命中自动展开）；
  * web/README.md 有视图说明。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
README_PATH = ROOT / "web" / "README.md"


def _text(path: Path) -> str:
    assert path.is_file(), f"缺少文件：{path}"
    return path.read_text(encoding="utf-8")


def _script(html: str) -> str:
    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I)
    assert blocks, "页面里没有 <script> 块"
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


# --------------------------------------------------------------------------- #
# 视图切换控件：默认平铺
# --------------------------------------------------------------------------- #
def test_view_switch_controls_exist_and_default_flat():
    html = _text(HTML_PATH)
    assert 'id="viewSwitch"' in html
    assert 'id="viewFlat"' in html and 'id="viewGroup"' in html
    assert 'data-view="flat"' in html and 'data-view="group"' in html
    assert ">平铺</button>" in html and ">按组</button>" in html
    # 默认平铺（aria-pressed）
    assert re.search(r'id="viewFlat"[^>]*aria-pressed="true"', html)
    assert re.search(r'id="viewGroup"[^>]*aria-pressed="false"', html)
    script = _script(html)
    assert 'var viewMode = "flat"' in script, "默认视图必须是 flat（平铺）"


def test_group_view_only_renders_in_group_mode_and_keeps_flat_columns():
    script = _script(_text(HTML_PATH))
    fn = _func(script, "renderPipeline")
    assert 'var groupOn = viewMode === "group"' in fn
    assert "colsEl.style.display = groupOn ? \"none\" : \"\"" in fn
    assert "gv.hidden = !groupOn" in fn
    assert "if (groupOn) renderGroupView(d)" in fn
    # 原有五列结构/渲染函数保持不变
    html = _text(HTML_PATH)
    for st in ("ready", "assigned", "running", "submitted", "done"):
        assert f'id="col-{st}"' in html
    assert "function renderColumn(colEl, cards, state)" in script
    assert 'className = "chip new"' in script
    # 工具栏里既有搜索/筛选 id 没被破坏
    for old in ('id="searchInput"', 'id="searchStat"', 'id="searchClear"'):
        assert old in html
    # 按组容器默认隐藏
    assert re.search(r'id="groupView"[^>]*hidden', html)


# --------------------------------------------------------------------------- #
# 按组逻辑
# --------------------------------------------------------------------------- #
def test_group_name_falls_back_to_ungrouped_and_empty_state():
    script = _script(_text(HTML_PATH))
    fn = _func(script, "groupNameOf")
    assert "未分组" in fn
    gv = _func(script, "renderGroupView")
    assert "未分组" in gv
    assert "暂无按组数据" in gv, "无 series 数据时缺少空态提示"
    assert "withSeries" in gv


def test_group_header_shows_name_task_count_and_blocked_count():
    script = _script(_text(HTML_PATH))
    gv = _func(script, "renderGroupView")
    for token in ("group-head", "g-name", "g-count", "g-blocked", "aria-expanded",
                  "个任务", "阻塞 "):
        assert token in gv, f"组头缺少字段：{token}"
    # 阻塞数优先取 series[].blocked，回退 blocked_reason 非空 或 state == "blocked"
    assert "seriesByName" in gv
    assert "row.blocked" in gv
    assert "typeof row.blocked === \"number\"" in gv
    is_blocked = _func(script, "cardIsBlocked")
    assert "blocked_reason" in is_blocked
    assert 'c.state === "blocked"' in is_blocked
    assert "cardIsBlocked" in gv
    # normSeries 保留 blocked（缺失为 null 以便回退）
    assert "blockedRaw" in script and "blocked: blockedRaw == null ? null : num(blockedRaw)" in script


def test_groups_collapsed_by_default_and_toggle_on_header_click():
    script = _script(_text(HTML_PATH))
    assert "var expandedGroups = Object.create(null)" in script
    gv = _func(script, "renderGroupView")
    assert "expandedGroups[name]" in gv
    assert '"hidden"' in gv or " hidden" in gv
    assert 'class="group-body"' in gv
    bind = _func(script, "bindViewSwitch")
    assert "group-head" in bind
    assert "expandedGroups[name] = !expandedGroups[name]" in bind
    assert 'aria-pressed' in bind


def test_group_view_search_and_filter_keep_working():
    script = _script(_text(HTML_PATH))
    gv = _func(script, "renderGroupView")
    assert "filtering" in gv
    assert "all.filter(cardMatches)" in gv
    # 筛选时自动展开命中的组，保证能定位到卡
    assert "var exp = filtering ? true : !!expandedGroups[name]" in gv
    # 搜索/筛选输入仍触发 renderPipeline（其中包含 renderGroupView）
    assert "renderPipeline(data)" in script
    assert "cardMatches" in _func(script, "cardMatches")


# --------------------------------------------------------------------------- #
# Discovery 小徽章
# --------------------------------------------------------------------------- #
def test_discovery_badge_conditions():
    script = _script(_text(HTML_PATH))
    fn = _func(script, "discoveryBadgeInfo")
    assert 'st === "signed"' in fn and "✓ Discovery" in fn
    assert 'st === "pending"' in fn and 'st === "expired"' in fn and "待 Discovery" in fn
    # 无 discovery_status / unreferenced → 不返回徽章（return null）
    assert "return null" in fn
    assert 'st === "unreferenced"' not in fn
    # 卡面渲染调用徽章，且徽章不是新卡片
    col = _func(script, "renderColumn")
    assert "applyDiscoveryBadge" in col
    assert 'class="disc-badge"' in col
    # normCard 带上 FDE 字段
    assert "discovery_status" in script
    assert "blocked_reason" in script


def test_script_braces_and_syntax_still_valid():
    script = _script(_text(HTML_PATH))
    assert script.count("{") == script.count("}")
    assert script.count("(") == script.count(")")


def test_web_readme_documents_views_and_badges():
    text = _text(README_PATH)
    for token in ("平铺", "按组", "未分组", "阻塞", "series[].blocked",
                  "✓ Discovery", "待 Discovery", "discovery_status"):
        assert token in text, f"README 未说明：{token}"
