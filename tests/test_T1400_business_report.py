# -*- coding: utf-8 -*-
"""T-1400 验收：业务周报导出（render_report_markdown + GET /api/business/report + 页面导出链接）。"""

from __future__ import annotations

import http.client
import json
import re
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

NOW = "2026-12-28T12:00:00+08:00"
DISCOVERY_MD = """# Discovery：alpha

> 当前状态：已签字
> 关联任务组：alpha
> 业务负责人签字：周明

| 字段 | 内容 |
|---|---|
| 真实问题假设 | 周会前需要手工核对进度 |
| 最小验证实验 | 用业务视图演示三问 |
| 成功标准 | 一屏回答三问 |
| 伪需求 / 排除项 | 1. 不做权限系统；2. 不接外部服务 |
| 当前状态 | 已签字 |
| 关联任务组 | alpha |
"""

PLAN_MD = """# 轻量计划：alpha

## 当前假设

把工程状态翻译成业务三问即可。

## 本阶段目标

1. 一屏回答三问。

## 验证路径

1. 离线样例走通。

## 明确不做

- 不新增任务卡片类型。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-20 | 首版计划建立 | Discovery 签字 | 基线冻结 |
| 2026-12-22 | 明确不做常驻 | 防范围蔓延 | 页面结构定稿 |
"""


def _card(tid="T-1601", **extra):
    card = {
        "id": tid,
        "title": "工程标题 " + tid,
        "state": "running",
        "owner": "doubao-mac",
        "priority": "P0",
        "repo": "hiveteam",
        "series": "alpha",
        "updated_at": NOW,
        "finished_at": "",
    }
    card.update(extra)
    return card


def _cards():
    return [
        _card("T-1601", state="done", discovery_status="signed",
              title="工程标题 投影白名单透传 FDE 字段",
              business_outcome="周报前少做 3 次手工核对",
              demo_ref="https://example.com/demo/alpha", result_agent="周明"),
        _card("T-1602", state="ready", blocked_reason="等待 Discovery 签字"),
        _card("T-1603", state="blocked", blocked_reason="依赖未满足"),
        _card("T-1604", state="running", series="beta"),
    ]


def _write_docs(coord: Path):
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    (coord / "plans").mkdir(parents=True, exist_ok=True)
    (coord / "discovery" / "alpha.md").write_text(DISCOVERY_MD, encoding="utf-8")
    (coord / "plans" / "alpha-plan.md").write_text(PLAN_MD, encoding="utf-8")


def _view(tmp_path):
    _write_docs(tmp_path)
    return bv.build_business_view(_cards(), tmp_path, None, series="alpha",
                                  data_generated_at=NOW)


# --------------------------------------------------------------------------- #
# render_report_markdown
# --------------------------------------------------------------------------- #
def test_render_report_has_title_and_five_sections(tmp_path):
    view = _view(tmp_path)
    md = bv.render_report_markdown(view, today="2026-12-29")
    assert md.startswith("【alpha 业务进展 · 2026-12-29】")
    for header in ("一、正在验证什么", "二、已经能用什么", "三、卡在等谁",
                   "四、本阶段明确不做", "五、最近调整"):
        assert header in md
    assert "假设：周会前需要手工核对进度" in md
    assert "实验：用业务视图演示三问" in md
    assert "阶段：问题已确认" in md
    assert "周报前少做 3 次手工核对" in md
    assert "demo: https://example.com/demo/alpha" in md
    assert "验收人：周明" in md
    assert "不做权限系统" in md and "不接外部服务" in md
    assert "不新增任务卡片类型" in md
    assert "2026-12-22：明确不做常驻" in md
    # 工程标题不进周报（优先业务标题）
    assert "工程标题 投影白名单" not in md


def test_render_report_needs_you_first_and_labeled(tmp_path):
    # blocked 故意打乱顺序，render 也应把 needs_you 置顶并标注
    view = _view(tmp_path)
    view["blocked"] = list(reversed(view["blocked"]))
    md = bv.render_report_markdown(view, today="2026-12-29")
    section = md.split("三、卡在等谁", 1)[1].split("四、本阶段明确不做", 1)[0]
    lines = [x for x in section.strip().splitlines() if x.startswith("- ")]
    assert lines, section
    assert "需要您确认" in lines[0]
    assert "等待外部系统" in "\n".join(lines[1:])


def test_render_report_empty_data_uses_placeholder_but_keeps_sections():
    md = bv.render_report_markdown({"group": "ghost"}, today="2026-12-29")
    assert md.startswith("【ghost 业务进展 · 2026-12-29】")
    for header in ("一、正在验证什么", "二、已经能用什么", "三、卡在等谁",
                   "四、本阶段明确不做", "五、最近调整"):
        assert header in md
    assert md.count("暂无") >= 5
    # 合法 Markdown：有标题与列表，无未替换占位符
    assert "None" not in md and "{" not in md


def test_render_report_sanitizes_free_text():
    view = {
        "group": "alpha",
        "validating": {"hypothesis": r"读取 C:\Users\skywalk\secret 后少做 3 次",
                       "experiment": "demo"}, 
        "blocked": [{"business_reason": r"依赖 192.168.1.9 系统", "needs_you": True}],
        "ready": [],
        "out_of_scope": [r"C:\Users\skywalk\secret\x.docx"],
        "changes": [],
    }
    md = bv.render_report_markdown(view, today="2026-12-29")
    assert "C:\\Users" not in md and "192.168.1.9" not in md
    assert "[已脱敏]" in md


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _serve(cards, hive_dir):
    dashboard = api.Dashboard(api.StaticStatus(cards, data_generated_at=NOW),
                              ttl=60.0, cache_file=None, source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0,
                          hive_dir=str(hive_dir), business_map="")
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, thread


def _stop(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _request(srv, method, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_api_report_md_and_format_branches(tmp_path):
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    srv, thread = _serve(_cards(), coord)
    try:
        status, headers, body = _request(srv, "GET", "/api/business/report?series=alpha")
        assert status == 200, body[:200]
        ctype = {k.lower(): v for k, v in headers.items()}
        assert ctype["content-type"].startswith("text/markdown")
        assert "charset=utf-8" in ctype["content-type"].lower()
        today = time.strftime("%Y%m%d")
        assert ctype["content-disposition"] == (
            f'attachment; filename="business-report-alpha-{today}.md"')
        text = body.decode("utf-8")
        assert "【alpha 业务进展 ·" in text
        assert "一、正在验证什么" in text and "五、最近调整" in text

        # format=json 返回业务视图结构
        status, headers, body = _request(srv, "GET", "/api/business/report?series=alpha&format=json")
        assert status == 200
        assert json.loads(body)["group"] == "alpha"

        # 其他 format → 400
        status, _, body = _request(srv, "GET", "/api/business/report?series=alpha&format=xml")
        assert status == 400
        assert json.loads(body)["error"] == "bad_format"

        # 非法/缺失 series → 400
        for path in ("/api/business/report", "/api/business/report?series=../etc/passwd"):
            status, _, body = _request(srv, "GET", path)
            assert status == 400

        # 缺文档 → 200 且「暂无」
        status, _, body = _request(srv, "GET", "/api/business/report?series=ghost")
        assert status == 200
        assert "暂无" in body.decode("utf-8")

        # 只读：POST 不接
        status, _, _ = _request(srv, "POST", "/api/business/report?series=alpha")
        assert status in (404, 405)
    finally:
        _stop(srv, thread)


def test_api_report_share_mode_and_projection(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1400-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    token = bs.mint("alpha", minutes=60)["token"]
    srv, thread = _serve(_cards(), coord)
    try:
        status, headers, body = _request(srv, "GET", f"/api/business/report?share={token}")
        assert status == 200, body[:200]
        text = body.decode("utf-8")
        assert "【alpha 业务进展 ·" in text
        # 外部投影：不泄露工程字段原文
        assert "等待 Discovery 签字" not in text  # blocked_reason 工程原文
        assert "等待业务负责人确认问题" in text  # 业务语言保留
        assert "工程标题" not in text
        assert "T-1601" not in text
        # 跨组 403
        status, _, body = _request(srv, "GET", f"/api/business/report?share={token}&series=beta")
        assert status == 403
        assert json.loads(body)["error"] == "share_scope_denied"
        # 无效令牌 401
        status, _, body = _request(srv, "GET", "/api/business/report?series=alpha&share=bad.token")
        assert status == 401
        assert json.loads(body)["error"] == "share_invalid"
    finally:
        _stop(srv, thread)


# --------------------------------------------------------------------------- #
# 前端导出链接
# --------------------------------------------------------------------------- #
def test_frontend_export_link_and_params():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="bizExportLink"' in html
    assert "导出周报" in html
    assert "/api/business/report" in html

    def func(name):
        m = re.search(r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", html)
        assert m, name
        depth = 0
        for idx in range(m.end() - 1, len(html)):
            ch = html[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return html[m.start():idx + 1]
        raise AssertionError(name)

    fn = func("bizUpdateExportLink")
    assert "/api/business/report?series=" in fn
    assert "encodeURIComponent(name)" in fn
    assert "/api/business/report?share=" in fn
    assert "encodeURIComponent(bizShareValue)" in fn
    assert "&format=md" in fn
    render = func("renderBusiness")
    assert "bizUpdateExportLink(groupName)" in render