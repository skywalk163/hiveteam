"""T-0672 验收：单文件看板页面的结构与降级逻辑自检。

这些用例只看产物本身（HTML/CSS/JS 文本 + 示例数据），不需要起服务、
不依赖浏览器，因此在 Windows / Linux / FreeBSD 上都能直接跑：

    python -m pytest -q tests/test_dashboard_html.py
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
SAMPLE_PATH = ROOT / "web" / "sample-summary.json"

STATES = ["ready", "assigned", "running", "submitted", "done"]
STATE_LABELS = {
    "ready": "就绪",
    "assigned": "已分配",
    "running": "进行中",
    "submitted": "已提交",
    "done": "已完成",
}
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


@pytest.fixture(scope="module")
def html() -> str:
    assert HTML_PATH.is_file(), f"缺少页面文件：{HTML_PATH}"
    return HTML_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def sample() -> dict:
    assert SAMPLE_PATH.is_file(), f"缺少示例数据：{SAMPLE_PATH}"
    return json.loads(SAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def script(html: str) -> str:
    blocks = re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I)
    assert blocks, "页面里没有 <script> 块"
    return "\n".join(blocks)


class _Doc(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.ids: list[str] = []
        self.lang = ""
        self.attrs_by_tag: list[tuple[str, dict]] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.attrs_by_tag.append((tag, attrs))
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "html":
            self.lang = attrs.get("lang", "")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        if not self.stack:
            self.errors.append(f"多余的结束标签 </{tag}>")
            return
        if self.stack[-1] == tag:
            self.stack.pop()
        elif tag in self.stack:
            self.errors.append(f"标签嵌套错误：期望 </{self.stack[-1]}>，实际 </{tag}>")
            while self.stack and self.stack.pop() != tag:
                pass
        else:
            self.errors.append(f"没有对应开始标签的 </{tag}>")

    def close(self):
        super().close()
        if self.stack:
            self.errors.append("未闭合标签：" + ", ".join(self.stack))


@pytest.fixture(scope="module")
def doc(html: str) -> _Doc:
    d = _Doc()
    d.feed(html)
    d.close()
    return d


# ---------------------------------------------------------------- 基本形态

def test_single_file_offline_ready(html: str):
    """单文件：不引外部 CSS/JS/字体/图标，离线也能打开。"""
    lowered = html.lower()
    assert "<!doctype html>" in lowered
    assert '<meta charset="utf-8">' in lowered
    assert "<style" in lowered and "<script" in lowered

    for pattern in [
        r"<script[^>]+\bsrc\s*=",
        r"<link[^>]+\bhref\s*=",
        r"@import\s+url",
        r"\bsrc\s*=\s*[\"'](?:https?:)?//",
        r"\bhref\s*=\s*[\"'](?:https?:)?//",
    ]:
        assert not re.search(pattern, html, re.I), f"页面存在外部依赖：{pattern}"

    assert "cdn." not in lowered and "unpkg" not in lowered and "jsdelivr" not in lowered


def test_html_is_well_formed(doc: _Doc):
    assert not doc.errors, "HTML 结构问题：" + "; ".join(doc.errors)
    assert doc.lang.lower().startswith("zh"), "html lang 应为 zh-CN"
    assert len(doc.ids) == len(set(doc.ids)), "存在重复 id"


def test_viewport_and_accessible_hooks(html: str, doc: _Doc):
    metas = [a for tag, a in doc.attrs_by_tag if tag == "meta"]
    assert any("viewport" in (m.get("name") or "") for m in metas), "缺少 viewport"
    # 实时状态条必须能被读屏播报
    assert re.search(r'id="banner"[^>]*aria-live="polite"', html)
    # 尊重“减少动态效果”偏好
    assert "prefers-reduced-motion" in html


# ---------------------------------------------------------------- 中文与大数字

def test_chinese_labels_and_kpis(html: str):
    for text in ["蜂巢任务看板", "今日完成", "在跑 agent", "总卡数", "三远端同步",
                 "卡片流水线", "谁在干活", "系列进度", "刚刚发生了什么"]:
        assert text in html, f"缺少中文标签：{text}"

    for kpi in ["kpiToday", "kpiAgents", "kpiTotal", "lamps"]:
        assert f'id="{kpi}"' in html, f"缺少指标节点 #{kpi}"

    # 投影仪可读：大字号
    assert re.search(r"\.kpi\s+\.value\s*\{[^}]*font-size\s*:\s*(\d+)px", html), "缺少 .kpi .value 字号"
    size = int(re.search(r"\.kpi\s+\.value\s*\{[^}]*font-size\s*:\s*(\d+)px", html).group(1))
    assert size >= 40, f"大数字字号偏小：{size}px"


# ---------------------------------------------------------------- 五列流水线

def test_five_column_pipeline_in_order(html: str):
    positions = []
    for state in STATES:
        col = f'<div class="col" data-state="{state}">'
        alt = f'<div class="col col--running" data-state="{state}">'
        idx = html.find(col)
        if idx < 0:
            idx = html.find(alt)
        assert idx >= 0, f"缺少 {state} 列"
        positions.append(idx)
        assert f'id="col-{state}"' in html, f"缺少 {state} 列容器"
        assert STATE_LABELS[state] in html, f"缺少 {state} 的中文列名"
    assert positions == sorted(positions), "五列顺序必须是从就绪到已完成"

    # 每列都有友好的空状态
    assert html.count("暂无") + html.count("暂时没有") + html.count("没有等待") >= 3


def test_cards_show_title_on_hover(html: str, script: str):
    # 卡片悬浮显示标题：用无障碍标签 + 自绘气泡
    assert 'className = "chip new"' in script
    assert "function bindTooltip" in script
    assert "tt-tid" in script and "tt-meta" in script
    assert "title=" in script  # 事件行同样保留原生 title
    assert "aria-label" in script


def test_flip_animation_for_moving_cards(script: str):
    assert "getBoundingClientRect" in script
    assert "translate(" in script, "缺少卡片跨列平移效果"
    assert re.search(r'transition\s*:\s*transform', script) or "transition" in script


# ---------------------------------------------------------------- 点卡详情

def test_card_detail_overlay_contract(html: str, script: str):
    """观众能点卡看详情：静态骨架、只读接口前缀、键盘入口与三种降级文案。"""
    # 页面骨架：浮层 + 对话框语义
    assert 'id="cardDetail"' in html
    assert 'role="dialog"' in html and 'aria-modal="true"' in html
    assert 'id="detailBody"' in html and 'id="detailClose"' in html

    # 前端确实引用 /api/card/（grep -c 判据）
    assert "/api/card/" in html
    assert 'card: "/api/card/"' in script
    assert "fetch(API.card" in script

    # 卡片可点击 / 可回车：role + tabindex + Enter / Space
    assert 'setAttribute("role", "button")' in script
    assert "tabIndex" in script
    assert "Enter" in script and "Spacebar" in script
    assert "aria-haspopup" in script

    # 关闭路径：Esc、遮罩、关闭按钮，且焦点回到原卡片
    assert "Escape" in script and "closeCardDetail" in script
    assert "ev.target === this" in script
    assert "document.contains(back)" in script

    # 加载中 / 404 / 503 warming 都有中文提示，不许白屏
    assert "正在读取" in script
    assert "404" in script and "没有找到这张卡" in script
    assert "503" in script and "warming" in script
    assert "网络不可用" in script

    # 详情字段：负责人、verify 退出码、耗时、完成时间、证据位置
    for token in ["result_agent", "退出码", "duration_s", "finished_at", "证据位置"]:
        assert token in script, f"详情缺少字段：{token}"


# ---------------------------------------------------------------- agent / 系列

def test_agent_area_and_series(html: str, script: str):
    assert 'id="agents"' in html and 'id="series"' in html
    assert "完成 " in script, "agent 卡片缺少完成数文案"
    assert "relativeTime" in script
    assert "系列" in html
    # 进度条按百分比渲染
    assert re.search(r'class="bar"', script)
    assert re.search(r"pct \+ '%\"", script), "进度条宽度没有按百分比写入"


# ---------------------------------------------------------------- 相对时间

def test_relative_time_readable(script: str):
    for token in ["刚刚", "分钟前", "小时前", "天前"]:
        assert token in script, f"相对时间缺少「{token}」"
    # 不能被本地时区把“今天”算错：按北京时间取日
    assert "TODAY_TZ_OFFSET" in script and "getUTCDate" in script


# ---------------------------------------------------------------- SSE + 降级

def test_sse_endpoint_and_reconnect(script: str):
    assert re.search(r"new\s+EventSource\(\s*API\.stream\s*\)", script), "没有接入 /api/stream"
    assert 'stream: "/api/stream"' in script
    assert "es.onopen" in script and "es.onerror" in script
    assert "SSE_RETRY_MS" in script and "setTimeout" in script, "缺少断线重连"
    # 重连成功先补一次全量
    assert re.search(r"es\.onopen[\s\S]{0,400}fetchSummary", script), "重连后没有补拉 /api/summary"


def test_polling_fallback(script: str, html: str):
    assert re.search(r"POLL_MS\s*=\s*5000", script), "轮询间隔必须是 5 秒"
    assert "setInterval" in script
    assert "实时连接断开" in script and "轮询中" in script
    assert "轮询中" in html
    # 轮询期间顶部有提示条，且恢复后会自动收起
    assert 'showBanner("");' in script
    assert "stopPolling" in script


def test_api_contract_and_demo_fallback(script: str, sample: dict):
    assert 'summary: "/api/summary"' in script
    assert "sample-summary.json" in script
    assert "function loadDemo" in script
    assert "demo=1" in script, "缺少 ?demo=1 强制演示入口"
    assert sample["source"] == "sample"


# ---------------------------------------------------------------- 示例数据

def test_sample_summary_shape(sample: dict):
    for key in ["generated_at", "counts", "cards", "agents", "series", "sync", "events"]:
        assert key in sample, f"示例数据缺字段：{key}"

    counts = sample["counts"]
    for state in STATES:
        assert isinstance(counts.get(state), int) and counts[state] >= 0
    total = counts["total"]
    assert total == sum(v for k, v in counts.items() if k != "total"), "total 与分项之和不一致"
    assert total >= counts["done"] > 0


def test_sample_cards_and_events_consistent(sample: dict):
    allowed = set(STATES) | {"blocked", "shelved", "closed", "unknown"}
    cards = sample["cards"]
    assert cards, "示例卡片不能为空"
    tids = set()
    for card in cards:
        assert re.fullmatch(r"T-\d{4}", card["id"]), card
        assert card["state"] in allowed, card
        assert card["title"].strip(), "卡片缺标题"
        tids.add(card["id"])
    assert len(tids) == len(cards), "示例卡片 id 重复"

    # 每列在示例里都有内容可展示
    present = {c["state"] for c in cards}
    for state in STATES:
        assert state in present, f"示例数据缺少 {state} 状态的卡"

    # 事件按时间倒序，且引用的卡都在示例里
    times = [e["ts"] for e in sample["events"]]
    assert times == sorted(times, reverse=True), "事件流必须新的在前"
    for e in sample["events"]:
        assert e["to"] in allowed
        assert e["tid"] in tids, f"事件引用了不存在的卡：{e['tid']}"


def test_sample_agents_and_sync(sample: dict):
    agents = sample["agents"]
    assert len(agents) >= 6
    assert agents[0]["done"] >= agents[-1]["done"], "agent 应按完成数倒序"
    running = [a for a in agents if a.get("running")]
    assert running, "示例里应有正在干活的 agent"

    sync = sample["sync"]
    assert len(sync) == 3, "三远端同步需要三个仓库"
    for name, item in sync.items():
        assert name and isinstance(item, dict)
        assert "state" in item
    assert any(item.get("behind") for item in sync.values()), "示例应覆盖“落后”灯态"


def test_web_readme_documents_contract():
    """联调同学只看 web/README.md 就能接上接口。"""
    path = ROOT / "web" / "README.md"
    assert path.is_file(), "缺少 web/README.md（数据契约说明）"
    text = path.read_text(encoding="utf-8")
    for token in ["/api/summary", "/api/stream", "sample-summary.json", "?demo=1",
                  "python3 -m http.server", "counts", "agents", "series", "sync", "events"]:
        assert token in text, f"README 未说明：{token}"


# ---------------------------------------------------------------- JS 静态自检

def test_script_identifiers_exist(html: str, script: str, doc: _Doc):
    refs = set(re.findall(r"\$\(\s*[\"']([^\"']+)[\"']\s*\)", script))
    refs |= set(re.findall(r"getElementById\(\s*[\"']([^\"']+)[\"']\s*\)", script))
    # 脚本自己拼出来的节点（模板字符串里的 id="..."）运行时才进 DOM，静态解析看不到，
    # 不算“引用不存在的 id”；但仍要求这个 id 确实由脚本创建，而不是凭空写错。
    created = set(re.findall(r"""id=\\?['"]([^'"\\]+)\\?['"]""", script))
    created |= set(re.findall(r'id=\\"([^"\\]+)\\"', script))
    missing = sorted(r for r in refs if r not in doc.ids and r not in created)
    assert not missing, f"JS 引用了不存在的 id：{missing}"


def test_script_braces_balanced(script: str):
    assert script.count("{") == script.count("}"), "JS 花括号不配对"
    assert script.count("(") == script.count(")"), "JS 圆括号不配对"


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 语法检查")
def test_javascript_syntax_with_node(script: str):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dashboard.js"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode == 0, proc.stderr


# ------------------------------------------------- 新鲜度口径（T-0783）

def _js_function(script: str, name: str) -> str:
    """按花括号配对截出一个 function 定义，供 node 单独跑。"""
    m = re.search(r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", script)
    assert m, f"页面脚本里找不到函数 {name}"
    depth = 0
    for idx in range(m.end() - 1, len(script)):
        ch = script[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script[m.start():idx + 1]
    raise AssertionError(f"函数 {name} 的花括号不配对")


def test_freshness_thresholds_not_hardcoded(script: str):
    """阈值不许写死 600/1800，必须跟采集周期走。"""
    assert not re.search(r"DATA_(WARN|CRITICAL)_S\s*=", script), "还留着写死的阈值常量"
    for token in ("poll_interval_s", "DEFAULT_POLL_S", "2 * poll", "6 * poll"):
        assert token in script, f"缺少 {token}"


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_data_freshness_follows_poll_interval(script: str):
    """等级由「年龄 ÷ 采集周期」决定：warn=2×poll、critical=6×poll。"""
    fns = "\n".join(
        _js_function(script, n)
        for n in ("parseTime", "pollIntervalS", "freshnessThresholds", "dataFreshness")
    )
    consts = "".join(re.findall(
        r"var\s+(?:DEFAULT_POLL_S|MIN_POLL_S|freshnessWarned)\s*=\s*[^;]+;", script))
    assert "DEFAULT_POLL_S" in consts and "MIN_POLL_S" in consts, "缺周期常量定义"
    cases = [
        ({"data_age_s": 7569, "poll_interval_s": 7200}, "ok"),        # 2.1h，一个周期内
        ({"data_age_s": 7569}, "ok"),                                  # 缺字段回落 2h 周期
        ({"data_age_s": 7569, "poll_interval_s": 3600}, "warn"),       # 1h 周期下才算滞后
        ({"data_age_s": 50000, "poll_interval_s": 7200}, "critical"),
        ({"data_age_s": 100, "poll_interval_s": 7200}, "ok"),
        ({"data_age_s": 30, "poll_interval_s": 5}, "ok"),              # 非法周期→回落，不崩
        ({"data_age_s": None, "data_level": "critical", "data_generated_at": ""}, "critical"),
        ({"data_age_s": None, "data_level": "bogus"}, "unknown"),
    ]
    harness = (
        consts + "\n" + fns
        + "\nvar cases = " + json.dumps([c[0] for c in cases]) + ";\n"
        + "console.log(JSON.stringify(cases.map(function (m) { return dataFreshness(m); })));\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fresh.js"
        path.write_text(harness, encoding="utf-8")
        proc = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = [row["level"] for row in json.loads(proc.stdout)]
    assert got == [c[1] for c in cases], f"等级序列不符：{got}"


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_freshness_prefers_backend_thresholds(script: str):
    """T-0891：meta 给了 data_warn_s/data_critical_s 就照它判，别再自己推。"""
    fns = "\n".join(
        _js_function(script, n)
        for n in ("parseTime", "pollIntervalS", "freshnessThresholds", "dataFreshness")
    )
    consts = "".join(re.findall(
        r"var\s+(?:DEFAULT_POLL_S|MIN_POLL_S|freshnessWarned)\s*=\s*[^;]+;", script))
    cases = [
        # 后端说 warn=100、critical=400：150 秒就该是 warn（按 poll 推会判 ok）
        ({"data_age_s": 150, "poll_interval_s": 7200,
          "data_warn_s": 100, "data_critical_s": 400}, "warn"),
        ({"data_age_s": 500, "poll_interval_s": 7200,
          "data_warn_s": 100, "data_critical_s": 400}, "critical"),
        # 后端阈值非法（critical ≤ warn）→ 退回 2×poll / 6×poll
        ({"data_age_s": 100, "poll_interval_s": 3600,
          "data_warn_s": 400, "data_critical_s": 100}, "ok"),
    ]
    harness = (
        consts + "\n" + fns
        + "\nvar cases = " + json.dumps([c[0] for c in cases]) + ";\n"
        + "console.log(JSON.stringify(cases.map(function (m) { return dataFreshness(m); })));\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fresh_meta.js"
        path.write_text(harness, encoding="utf-8")
        proc = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = [row["level"] for row in json.loads(proc.stdout)]
    assert got == [c[1] for c in cases], f"等级序列不符：{got}"


def test_footer_text_separates_file_mtime_from_api_down(script: str):
    """file-mtime 只说明「上游没写」，不能写成「数据不可信」。"""
    fn = _js_function(script, "renderFooter")
    assert "file-mtime" in fn, "页脚没区分 file-mtime 来源"
    assert "上游状态文件" in fn
    assert "数据不可信" in fn, "对 unknown / 非 file-mtime 仍应保留这句"


def test_saved_time_ledger_present_and_zero_state_safe(html: str, script: str):
    """T-0922：省时账本一行 + N=0 空态说明；sample 缺 saved_time 也不能崩。"""
    assert 'id="savedTime"' in html and 'id="savedTimeText"' in html
    fn = _js_function(script, "renderSavedTime")
    assert "saved_time" in fn
    assert "已记录节省" in fn
    assert "还没有卡填写 est_saved_minutes" in fn, "缺少 N=0 的空态说明"
    assert "缺字段不参与汇总" in fn
    assert "cards_done" in fn and "cards_with_estimate" in fn

