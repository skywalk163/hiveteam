"""T-1161 验收：对外接入页 web/agents.html 与入口 / 部署清单自检。

纯离线，只读仓库文件，不起服务、不依赖浏览器：

    python -m pytest -q tests/test_agents_html.py tests/test_dashboard_html.py
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS_PATH = ROOT / "web" / "agents.html"
DASHBOARD_PATH = ROOT / "web" / "dashboard.html"
INCREMENTAL_PATH = ROOT / "deploy" / "incremental.sh"
CADDYFILE_PATH = ROOT / "deploy" / "Caddyfile"

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


class _Doc(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.ids: list[str] = []
        self.lang = ""
        self.attrs_by_tag: list[tuple[str, dict]] = []
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.attrs_by_tag.append((tag, attrs))
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "html":
            self.lang = attrs.get("lang", "")
        if "href" in attrs:
            self.hrefs.append(str(attrs["href"]))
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


def _read(path: Path) -> str:
    assert path.is_file(), f"缺少文件：{path}"
    return path.read_text(encoding="utf-8")


def _doc(html: str) -> _Doc:
    d = _Doc()
    d.feed(html)
    d.close()
    return d


# ---------------------------------------------------------------- 页面存在与关键内容

def test_agents_page_exists_and_key_snippets():
    html = _read(AGENTS_PATH)
    for token in [
        "examples/demo-agent",
        "web.py",
        "agent.py",
        "/api/agent/report",
        "/api/tasks.json",
        "/api/agent/inbox",
        "/agents.html",
        "cli/join.py",
        "cli/guest_claim.py",
        "mcp/room_server.py",
        "docs/for-agents.md",
        "docs/AgentCLI接入.md",
        "docs/MCP接入.md",
    ]:
        assert token in html, f"接入页缺少关键片段：{token}"


def test_agents_page_three_ways_and_commands():
    html = _read(AGENTS_PATH)
    for phrase in [
        "给外部 Agent 的 3 种接入方式，10 分钟接上 hiveteam",
        "方式 A",
        "方式 B",
        "方式 C",
        "python examples/demo-agent/web.py",
        "python examples/demo-agent/agent.py --self-test",
        "scripts/agent_token.py mint --agent",
        "HIVETEAM_DEMO_DEFAULTS",
        "Authorization: Bearer $HIVETEAM_TOKEN",
    ]:
        assert phrase in html, f"接入页缺少说明：{phrase}"


def test_way_a_matches_zero_config_demo_agent():
    """T-1164：方式 A 文案对齐 defaults.json 零配置（Web 预填 + CLI 零参数 + 覆盖方式）。"""
    html = _read(AGENTS_PATH)
    for token in [
        "defaults.json",
        "examples/demo-agent/web.py",
        "agent.py login",
        "零配置",
        "HIVETEAM_DEMO_DEFAULTS",
        "--defaults",
        "2027-01-21",
    ]:
        assert token in html, f"方式 A 缺少零配置说明：{token}"
    assert "先准备一枚" not in html, "仍残留旧的「先准备一枚」指引"


def test_demo_public_credential_warning():
    html = _read(AGENTS_PATH)
    for token in ["公开演示凭据", "demo-bot", "可吊销", "不得用于生产",
                  "defaults.json", "2027-01-21"]:
        assert token in html, f"缺少公开演示凭据说明：{token}"


def test_agents_page_demo_pool_honest_guidance():
    """T-1373：方式 A 处诚实说明 list 为空 / total_ready:0 是真实情况 + 指引演示体验池。"""
    html = _read(AGENTS_PATH)
    for token in ["total_ready", "没有匹配的任务", "不要虚构任务", "演示体验池",
                  "DEMO-01", "demo_tasks", "不计入", "/try.html", "不写真实账本",
                  "不对应真实卡"]:
        assert token in html, f"缺少公开体验池诚实指引：{token}"
    # 指引在方式 A 区块内
    a = html.index('id="way-a"')
    b = html.index('id="way-b"')
    assert "演示体验池" in html[a:b]


def test_agents_page_demo_pool_guidance_removed_is_red():
    html = _read(AGENTS_PATH)
    broken = html.replace("不要虚构任务", "随便填").replace("演示体验池", "任务列表")
    missing = [t for t in ["不要虚构任务", "演示体验池"] if t not in broken]
    assert missing == ["不要虚构任务", "演示体验池"]


def test_agents_page_safety_and_boundaries():
    html = _read(AGENTS_PATH)
    for token in [
        "401", "403", "429", "token_missing", "token_invalid",
        "agent_mismatch", "scope_denied", "quota_exhausted",
        "event_id", "duplicate", "幂等", "不自动验收", "submitted → done",
    ]:
        assert token in html, f"缺少安全 / 边界口径：{token}"


def test_footer_and_backlinks():
    html = _read(AGENTS_PATH)
    doc = _doc(html)
    for href in ["/dashboard", "/try.html", "/value.html", "/agents.html"]:
        assert href in doc.hrefs, f"页脚 / 回链缺少：{href}"


# ---------------------------------------------------------------- 静态与安全

def test_single_file_static_no_external_resources():
    html = _read(AGENTS_PATH)
    lowered = html.lower()
    assert "<!doctype html>" in lowered
    assert '<meta charset="utf-8">' in lowered
    assert "<style" in lowered
    # 纯静态文本页：不引外部 CSS/JS/字体/图标，也不需要脚本
    for pattern in [
        r"<script[^>]+\bsrc\s*=",
        r"<link[^>]+\bhref\s*=",
        r"@import\s+url",
        r"\bsrc\s*=\s*[\"'](?:https?:)?//",
    ]:
        assert not re.search(pattern, html, re.I), f"页面存在外部资源依赖：{pattern}"
    assert "innerHTML" not in html, "页面不得拼 innerHTML"
    assert "cdn." not in lowered and "unpkg" not in lowered and "jsdelivr" not in lowered


def test_no_real_agent_token_literals():
    for path in (AGENTS_PATH, DASHBOARD_PATH):
        text = _read(path)
        found = re.findall(r"hv_[A-Za-z0-9_-]{16,}", text)
        assert not found, f"{path.name} 含真实 hv_ 令牌字面量：{len(found)} 处"


def test_agents_page_html_well_formed():
    doc = _doc(_read(AGENTS_PATH))
    assert not doc.errors, "HTML 结构问题：" + "; ".join(doc.errors)
    assert doc.lang.lower().startswith("zh"), "html lang 应为 zh-CN"
    assert len(doc.ids) == len(set(doc.ids)), "存在重复 id"
    h1s = [a for tag, a in doc.attrs_by_tag if tag == "h1"]
    assert len(h1s) == 1, f"应只有一个 h1，实际 {len(h1s)}"
    metas = [a for tag, a in doc.attrs_by_tag if tag == "meta"]
    assert any("viewport" in (m.get("name") or "") for m in metas), "缺少 viewport"


# ---------------------------------------------------------------- 入口接线与部署清单

def test_dashboard_links_to_agents():
    html = _read(DASHBOARD_PATH)
    assert 'href="/agents.html"' in html
    assert 'id="agentsEntry"' in html
    # 既有入口保持不变
    assert 'id="tryEntry"' in html and 'id="valueEntry"' in html and 'id="guideOpen"' in html


def test_incremental_sh_lists_agents_page():
    script = _read(INCREMENTAL_PATH)
    m = re.search(r"^FILES=\((.*?)\)", script, re.S | re.M)
    assert m, "incremental.sh 缺少 FILES=(...)"
    files = m.group(1).split()
    assert "web/agents.html" in files, "FILES 未包含 web/agents.html"
    assert "web/agents.html)" in script, "targets_for 未定义 web/agents.html 的落点"
    assert "for page in try proof report value agents" in script, "verify 未把 agents 纳入逐字节校验"


def test_caddyfile_serves_agents_page():
    text = _read(CADDYFILE_PATH)
    m = re.search(r"@g6_pages\s+path\s+([^\n{]+)", text)
    assert m, "Caddyfile 缺少 @g6_pages matcher"
    paths = m.group(1).split()
    assert "/agents" in paths and "/agents.html" in paths, f"@g6_pages 缺少 agents 路由：{paths}"

# ---------------------------------------------------------------- T-1374：查看回执区块


def test_agents_page_receipt_lookup_block():
    """T-1374：方式 A 旁新增「查看回执 / 公开证据」区块：同源接口 + textContent 渲染。"""
    html = _read(AGENTS_PATH)
    for token in ["查看回执 / 公开证据", "/api/agent/receipt/", "receiptIdInput",
                  "receiptQuery", "receiptStatus", "receiptResult", "回执号是查看凭证",
                  "只用于公开演示凭据", "不要填真实令牌", "textContent", "encodeURIComponent",
                  "event_id", "server_ts", "查无此回执号", "rc-[0-9a-f]{6,32}"]:
        assert token in html, f"缺少回执查询区块要素：{token}"
    assert "innerHTML" not in html, "回执查询不得用 innerHTML 拼结果"
    # 区块在方式 A 与方式 B 之间，且在安全与边界之前
    a = html.index('id="way-a"')
    r = html.index('id="receipt"')
    b = html.index('id="way-b"')
    s = html.index('id="safety"')
    assert a < r < b < s
    # 只允许一个内联同源脚本，不引外部脚本
    assert html.count("<script>") == 1 and html.count("</script>") == 1
    assert not re.search(r"<script[^>]+src\s*=", html, re.I)
