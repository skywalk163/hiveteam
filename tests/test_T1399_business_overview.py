# -*- coding: utf-8 -*-
"""T-1399 验收：业务视图多组总览 overview=1 + 数据新鲜度 + 手动刷新静态结构。"""

from __future__ import annotations

import http.client
import json
import re
import sys
import threading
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
| 伪需求 / 排除项 | 不做权限系统 |
| 当前状态 | 已签字 |
| 关联任务组 | alpha |
"""


def _card(tid, series, state="running", **extra):
    card = {
        "id": tid,
        "title": "任务 " + tid,
        "state": state,
        "owner": "doubao-mac",
        "priority": "P1",
        "repo": "hiveteam",
        "series": series,
        "updated_at": NOW,
        "created": "2026-12-20T10:00:00+08:00",
        "finished_at": "",
    }
    card.update(extra)
    return card


def _cards():
    return [
        # alpha：1 个 needs_you 阻塞 + 1 done
        _card("T-1501", "alpha", state="done", discovery_status="signed",
              business_outcome="可用的结果", demo_ref="https://example.com/demo/alpha",
              updated_at="2026-12-28T10:00:00+08:00"),
        _card("T-1502", "alpha", state="ready", blocked_reason="等待 Discovery 签字",
              updated_at="2026-12-28T11:00:00+08:00"),
        # beta：无 discovery 文档，1 个普通阻塞 + 1 running
        _card("T-1503", "beta", state="blocked", blocked_reason="依赖未满足",
              updated_at="2026-12-27T09:00:00+08:00", finished_at="2026-12-27T12:00:00+08:00"),
        _card("T-1504", "beta", state="running",
              updated_at="2026-12-26T09:00:00+08:00"),
        # gamma：2 个 needs_you 阻塞，无时间字段
        _card("T-1505", "gamma", state="ready", blocked_reason="等待业务方确认规则",
              updated_at="", created=""),
        _card("T-1506", "gamma", state="ready", blocked_reason="等待 Discovery 签字",
              updated_at="", created=""),
        _card("T-1507", "other", state="running"),
    ]


def _write_docs(coord: Path):
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    (coord / "plans").mkdir(parents=True, exist_ok=True)
    (coord / "discovery" / "alpha.md").write_text(DISCOVERY_MD, encoding="utf-8")


# --------------------------------------------------------------------------- #
# build_overview
# --------------------------------------------------------------------------- #
def test_build_overview_structure_counts_and_sort(tmp_path):
    _write_docs(tmp_path)
    out = bv.build_overview(_cards(), tmp_path, now=1700000000)
    assert set(out.keys()) == {"overview", "generated_at"}
    rows = {r["name"]: r for r in out["overview"]}
    assert set(rows) == {"alpha", "beta", "gamma", "other"}
    a = rows["alpha"]
    assert set(a) == {"name", "total", "done", "running", "blocked",
                      "needs_you", "stage", "last_updated"}
    assert a["total"] == 2 and a["done"] == 1 and a["running"] == 0
    assert a["blocked"] == 1 and a["needs_you"] == 1
    assert a["stage"] == "问题已确认"
    assert a["last_updated"] == "2026-12-28T11:00:00+08:00"

    b = rows["beta"]
    assert b["total"] == 2 and b["blocked"] == 1 and b["needs_you"] == 0
    # 无 Discovery 文档：用卡片阶段映射文案（最近更新卡状态 blocked → 等待处理）
    assert b["stage"] == "等待处理"
    assert b["last_updated"] == "2026-12-27T12:00:00+08:00"

    g = rows["gamma"]
    assert g["needs_you"] == 2 and g["blocked"] == 2
    assert g["stage"] == "待开始"
    assert g["last_updated"] is None

    # 排序：needs_you 降序、blocked 降序、name 升序
    names = [r["name"] for r in out["overview"]]
    assert names[0] == "gamma"
    assert names[1] == "alpha"
    assert names[2] == "beta"
    assert names[3] == "other"


def test_build_overview_empty_and_stage_fallback(tmp_path):
    out = bv.build_overview([], tmp_path)
    assert out["overview"] == []
    # 无文档、无 state 卡片 → 状态待确认
    out2 = bv.build_overview([_card("T-1510", "delta", state="")], tmp_path)
    assert out2["overview"][0]["stage"] == "状态待确认"


# --------------------------------------------------------------------------- #
# freshness
# --------------------------------------------------------------------------- #
def test_freshness_flips_with_injected_now(tmp_path, monkeypatch):
    _write_docs(tmp_path)
    monkeypatch.setenv("BUSINESS_VIEW_STALE_S", "3600")
    fresh_ts = "2026-12-28T11:30:00+08:00"
    now_ts = bv._parse_iso_ts("2026-12-28T13:30:00+08:00")  # 2 小时后 → 7200s
    v = bv.build_business_view(_cards(), tmp_path, None, series="alpha",
                               data_generated_at=fresh_ts, now=now_ts)
    f = v["freshness"]
    assert f["data_generated_at"] == fresh_ts
    assert f["age_seconds"] == 7200
    assert f["stale"] is True  # 7200s > 3600s

    # 注入更早的时刻 → age 变大但 stale 仍真；换阈值大一些 → 不 stale
    monkeypatch.setenv("BUSINESS_VIEW_STALE_S", "999999999")
    v2 = bv.build_business_view(_cards(), tmp_path, None, series="alpha",
                                data_generated_at=fresh_ts, now=now_ts)
    assert v2["freshness"]["stale"] is False

    # 无时刻 → stale=true
    v3 = bv.build_business_view(_cards(), tmp_path, None, series="alpha",
                                data_generated_at=None, now=now_ts)
    assert v3["freshness"] == {"data_generated_at": None, "age_seconds": None, "stale": True}

    # 未来/新鲜时刻：age=0，不 stale
    monkeypatch.setenv("BUSINESS_VIEW_STALE_S", "3600")
    v4 = bv.build_business_view(_cards(), tmp_path, None, series="alpha",
                                data_generated_at="2026-12-28T11:30:00+08:00",
                                now=bv._parse_iso_ts("2026-12-28T11:30:00+08:00"))
    assert v4["freshness"]["age_seconds"] == 0 and v4["freshness"]["stale"] is False


def test_no_series_shape_unchanged(tmp_path):
    view = bv.build_business_view(_cards(), tmp_path, None, series=None)
    assert set(view.keys()) == {"group", "groups"}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _serve(cards, hive_dir, data_generated_at=""):
    dashboard = api.Dashboard(api.StaticStatus(cards, data_generated_at=data_generated_at),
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
        return resp.status, resp.read()
    finally:
        conn.close()


def test_api_overview_and_freshness(tmp_path):
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    srv, thread = _serve(_cards(), coord, data_generated_at="2020-01-01T00:00:00+00:00")
    try:
        status, body = _request(srv, "GET", "/api/business?overview=1")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert "overview" in data and isinstance(data["overview"], list)
        names = [r["name"] for r in data["overview"]]
        assert names[0] == "gamma" and "alpha" in names
        alpha = [r for r in data["overview"] if r["name"] == "alpha"][0]
        assert alpha["needs_you"] == 1 and alpha["stage"] == "问题已确认"
        # 旧数据时刻 → stale
        assert data["freshness"]["stale"] is True

        # 单组响应带 freshness 且旧时间 stale=true
        status, body = _request(srv, "GET", "/api/business?series=alpha")
        assert status == 200
        data = json.loads(body)
        assert data["freshness"]["data_generated_at"] == "2020-01-01T00:00:00+00:00"
        assert data["freshness"]["stale"] is True
        assert isinstance(data["freshness"]["age_seconds"], int)
    finally:
        _stop(srv, thread)


def test_api_share_overview_only_returns_token_group(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1399-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    token = bs.mint("alpha", minutes=60)["token"]
    srv, thread = _serve(_cards(), coord, data_generated_at=NOW)
    try:
        status, body = _request(srv, "GET", f"/api/business?overview=1&share={token}")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert [r["name"] for r in data["overview"]] == ["alpha"]
        assert data["share"] == {"mode": "external", "series": "alpha"}
        raw = body.decode("utf-8")
        assert "gamma" not in raw and "beta" not in raw
        # 跨组仍拒绝
        status, _ = _request(srv, "GET", f"/api/business?overview=1&share={token}&series=beta")
        assert status == 403
    finally:
        _stop(srv, thread)


# --------------------------------------------------------------------------- #
# 前端静态结构
# --------------------------------------------------------------------------- #
def test_frontend_overview_and_manual_refresh_structure():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    for token in ('id="bizDataTime"', 'id="bizRefreshBtn"', 'id="bizStaleHint"',
                  "数据可能过时", "数据时刻", "刷新"):
        assert token in html, f"缺少：{token}"

    def func(name):
        m = re.search(r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", html)
        assert m, f"找不到函数 {name}"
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

    groups = func("loadBusinessGroups")
    assert "overview=1" in groups
    assert "renderBizFreshness" in groups
    group_list = func("renderBizGroupList")
    assert "needs_you" in group_list and "stage" in group_list and "last_updated" in group_list
    bind = func("bindBusinessEvents")
    assert "bizRefreshBtn" in bind and "refreshBusinessView" in bind
    fresh = func("renderBizFreshness")
    assert "data_generated_at" in fresh and "stale" in fresh
    # 只手动刷新，不新增定时轮询
    assert "setInterval(refreshBusinessView" not in html
    assert "setInterval(loadBusiness" not in html
    # 客户只读模式不拉多组总览
    init = func("initBusinessView")
    share_branch = init.split("if (bizShareValue)")[1].split("return;")[0]
    assert "loadSharedBusiness" in share_branch
    assert "overview" not in share_branch