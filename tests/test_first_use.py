"""T-0813 首访体验的静态契约。

浏览器里的真交互（点击、Tab 顺序、390×844 命中）由 Playwright 走查脚本覆盖，
这里只钉住「页面里必须有的结构、文案与接线」，跑得起、不依赖网络。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")


def script_body() -> str:
    m = re.search(r"<script>(.*)</script>", HTML, re.S)
    assert m, "页面里必须有内联脚本（单文件、无构建链）"
    return m.group(1)


def between(start: str, end: str) -> str:
    i = HTML.index(start)
    j = HTML.index(end, i)
    return HTML[i:j]


def fn_body(name: str) -> str:
    """截出 function name(...) { ... } 的整段，靠括号配平。"""
    s = script_body()
    i = s.index("function " + name)
    k = s.index("{", i)
    depth = 0
    for p in range(k, len(s)):
        if s[p] == "{":
            depth += 1
        elif s[p] == "}":
            depth -= 1
            if depth == 0:
                return s[i : p + 1]
    raise AssertionError("函数没闭合：" + name)


# ---------- 1. 页面不再是「只读大屏」 ----------


def test_page_has_input_and_buttons():
    assert re.search(r'<input[^>]+id="searchInput"', HTML), "要有搜索框"
    assert HTML.count("<button") >= 6, "搜索清空、筛选、引导、试卡都要按钮"
    assert 'type="search"' in HTML
    assert re.search(r'<button[^>]+id="guideOpen"', HTML), "右上角要留「这是啥」入口"


def test_buttons_are_real_buttons_not_divs():
    # 观众要能用 Tab 走、Enter 触发，所以交互控件必须是原生 button
    for el in re.findall(r'<div[^>]+class="[^"]*\b(?:filter|ghost-btn|primary-btn)\b[^"]*"', HTML):
        if 'class="filters"' in el:
            continue
        raise AssertionError("交互控件别用 div：" + el)


# ---------- 2. 搜索与筛选 ----------


def test_search_matches_id_title_agent():
    body = fn_body("cardMatches")
    for field in ("c.id", "c.title", "c.owner"):
        assert field in body, "搜索要能命中 " + field
    assert "toLowerCase" in body, "搜索要不区分大小写"


def test_search_has_enter_to_open_first_hit():
    body = fn_body("bindSearch")
    assert '"Enter"' in body
    assert "visibleMatches(data)[0]" in body
    assert "openCardDetail" in body


def test_filters_cover_active_ready_done():
    for f in ("all", "active", "ready", "done"):
        assert 'data-filter="%s"' % f in HTML, "缺筛选：" + f
    states = between("var FILTER_STATES", "};")
    assert "assigned" in states and "running" in states and "submitted" in states
    assert "done" in states


def test_empty_result_has_human_message():
    body = fn_body("updateSearchStat")
    assert "没有找到" in body
    assert "emptyHint" in HTML


def test_rendering_actually_filters():
    body = fn_body("renderColumn")
    assert "cards.filter(cardMatches)" in body, "过滤要落在渲染上，不能只改计数"


# ---------- 3. 卡面信息与深链 ----------


def test_chip_shows_title_not_only_id():
    assert 'class="ttl"' in HTML, "卡面要有标题位"
    body = fn_body("renderPipeline")
    assert "ttl.textContent" in body or "ttl.textContent" in script_body()


def test_deep_link_roundtrip():
    assert "T-\\d{3,5}" in script_body()
    assert "setHash(tid)" in fn_body("openCardDetail")
    assert "clearHash()" in fn_body("closeCardDetail")
    assert "hashchange" in fn_body("bindHash")
    assert "pendingHashTid" in fn_body("applySummary"), "首屏数据到达后要补开深链卡片"


def test_hash_helpers_tolerate_old_browsers():
    # replaceState 在 file:// 或老浏览器会抛，退化成 location.hash
    assert "replaceState" in fn_body("setHash") and "location.hash" in fn_body("setHash")


# ---------- 4. 首访引导 ----------


def test_guide_has_three_steps():
    block = between("var GUIDE_STEPS", "function guideSeen")
    assert block.count("title:") == 3, "三步：这是什么 / 怎么走 / 点开看什么"


def test_guide_is_closable_and_remembered():
    body = fn_body("bindGuide")
    assert "guideClose" in body and "guideSkip" in body and "Escape" in body
    assert "localStorage" in fn_body("guideSeen")
    assert "GUIDE_KEY" in HTML
    # 关掉后还能从右上角再打开
    assert 'guideOpen' in body and "showGuide(0)" in body


# ---------- 5. 纯前端试卡沙箱 ----------


def test_sandbox_has_five_steps_and_warning():
    panel = between('<section class="panel sandbox"', "</section>")
    track = between('id="sandboxTrack"', "</section>")
    assert track.count('class="sb-cell"') == 5
    assert 'class="sandbox-tag"' in panel and "示例，不写生产" in panel


def test_sandbox_touches_only_dom():
    for name in ("runSandbox", "paintSandbox", "resetSandbox", "bindSandbox"):
        body = fn_body(name)
        for bad in ("fetch(", "XMLHttpRequest", "sendBeacon", "method:"):
            assert bad not in body, "%s 里不该有网络写操作（%s）" % (name, bad)


# ---------- 6. 四类观众话术 ----------


def test_four_copy_sets_exist():
    block = between("var COPY", "};")
    for key in ("cold", "offline", "offlineHard", "empty", "denied"):
        assert key + ":" in block, "缺话术：" + key


def test_copy_is_actually_used():
    s = script_body()
    for key in ("COPY.cold", "COPY.offline", "COPY.offlineHard", "COPY.empty", "COPY.denied"):
        assert key in s, "话术写了但没用上：" + key


def test_no_debug_commands_on_page():
    # README 里可以教人起本地服务，页面里不能出现调试命令
    assert "http.server" not in HTML
    assert "python3 -m" not in HTML
    assert "curl " not in HTML


def test_no_claim_of_verified_understanding():
    for word in ("已验证", "已确认看懂", "已通过验收"):
        assert word not in HTML, "页面不该自称" + word


# ---------- 7. 只读边界与单文件约束 ----------


def test_no_write_requests_from_page():
    s = script_body()
    assert "method:" not in s, "页面不该发写请求"
    for verb in ('"POST"', "'POST'", '"PUT"', '"DELETE"', '"PATCH"'):
        assert verb not in s


def test_read_only_api_paths_only():
    apis = set(re.findall(r'"(/api/[a-z0-9_./-]+)"', HTML))
    # /api/metrics 由 G1-T03（运维条）引入，/api/version 由 G1-T02（构建戳）引入；
    # 两者都是只读 GET，合并 G1 分支后页面会用到，故一并列入白名单。
    allowed_prefix = ("/api/summary", "/api/stream", "/api/card",
                      "/api/leaderboard", "/api/metrics", "/api/version")
    for a in apis:
        assert a == "/api/summary.json" or a.startswith(allowed_prefix), "越界接口：" + a


def test_single_file_offline_still_works():
    assert 'src="http' not in HTML and "cdn." not in HTML, "不能引外部脚本"
    assert "sample-summary.json" in HTML
    assert "demo=1" in script_body(), "?demo=1 演示入口要保留"