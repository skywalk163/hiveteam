# -*- coding: utf-8 -*-
"""T-1382 验收：业务视图数据层（状态映射表配置 + business_view + /api/business）。

覆盖：
  * 临时协调仓夹具（discovery/internal-light.md + plans/internal-light-plan.md）三问字段；
  * 映射表配置生效与覆盖（改文案/环境变量/自定义路径，输出随之变化）；
  * done 无 demo 不进 ready（只进 pending_demo）；
  * 阻塞映射与 needs_you（需业务方动作标「需要您确认」）且阻塞置顶；
  * 排除项（Discovery 排除项 + 计划明确不做）合并去重；
  * 自由文本脱敏（路径 / 内网 IP / 机器名 → [已脱敏]）；
  * 缺失文档空态（不 500、不编造）；
  * GET /api/business 响应（无 series 只回 groups；非法参数 400；POST 不接）。
"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402
import public_projection as pp  # noqa: E402

NOW = "2026-12-28T12:00:00+08:00"

DISCOVERY_MD = """# Discovery：内部研发协同 · 光明工具链交付可见性（internal-light）

> 本文件是内部项目演练样例，用于验证 Discovery → 轻量计划 → Build 卡的完整链路。

> 当前状态：已签字
> 关联任务组：internal-light
> 业务负责人签字：周明（内部研发负责人）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 我们每周都要问三次「这批任务到底做到哪了、哪些能用了、卡在谁那里」 | 原话照抄 |
| 真实问题假设 | 内部研发负责人每周在晨会和周报前被卡住，需要手工翻群聊与任务列表拼进度，预计每次 30–45 分钟、每周 3 次。 | 谁、场景、损失 |
| 伪需求 / 排除项 | 1. 不做新的任务卡片类型；2. 不做权限系统与客户只读外链；3. 本阶段不接 LightMem、不调外部服务。 | 至少 1 条 |
| 最小验证实验 | 在 HiveTeam 看板新增只读业务视图 `?view=business`，用内部 internal-light 组的样例卡演示三问 + 明确不做，由内部研发负责人在周会上验收。 | 可演示 |
| 成功标准 | 内部研发负责人每周进度同步前少做 3 次手工核对，打开业务视图 1 屏内能回答三问。 | 业务可感知 |
| 业务负责人签字 | 周明（内部研发负责人） | 与机读行一致 |
| 当前状态 | 已签字 | 四选一 |
| 关联任务组 | internal-light | 与卡面 series 一致 |
"""

PLAN_MD = """# 轻量计划：internal-light

> 配套 Discovery：`discovery/internal-light.md`（已签字）。

## 当前假设

内部研发负责人每周需手工拼进度；把离散任务卡翻译成业务语言的三问只读视图，可以显著减少手工核对。

## 本阶段目标

1. 内部 internal-light 组能通过 ?view=business 一屏回答三问。
2. 「本阶段明确不做」常驻页面。

## 验证路径

1. 固化模板
2. 看板透出业务视图
3. 样例卡走通端到端

## 明确不做

- 不新增任务卡片类型、不新造 group 字段（分组统一复用 series）。
- 不做权限系统与客户只读外链。
- 本阶段不接 LightMem、不调外部服务。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-20 | 首版计划建立 | Discovery 访谈签字 | 基线冻结 |
| 2026-12-21 | 补业务视图接口 | 页面需要数据 | 后端加只读路由 |
| 2026-12-22 | 明确不做常驻 | 防范围蔓延 | 页面结构定稿 |
| 2026-12-23 | demo 口径收紧 | done 无 demo 不算可用 | ready 只收带 demo |
| 2026-12-24 | 阻塞置顶 | 周会先看卡点 | 排序调整 |
| 2026-12-28 | 验证路径优先离线样例 | 周会前无法接真实数据 | 验收改用样例卡 |
"""


def _card(tid="T-1401", **extra):
    card = {
        "id": tid,
        "title": "任务 " + tid,
        "state": "running",
        "owner": "doubao-mac",
        "priority": "P0",
        "repo": "hiveteam",
        "series": "internal-light",
        "updated_at": NOW,
        "finished_at": "",
        "paths": ["scripts"],
        "needs": ["code"],
        "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


def _write_docs(coord: Path):
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    (coord / "plans").mkdir(parents=True, exist_ok=True)
    (coord / "discovery" / "internal-light.md").write_text(DISCOVERY_MD, encoding="utf-8")
    (coord / "plans" / "internal-light-plan.md").write_text(PLAN_MD, encoding="utf-8")


def _cards():
    return [
        _card("T-1401", state="done", discovery_status="signed",
              title="投影白名单透传 FDE 字段",
              business_outcome="周报前少做 3 次手工核对，一眼看到能用的结果",
              demo_ref="https://example.com/demo/internal-light",
              result_agent="周明"),
        _card("T-1402", state="running", discovery_status="pending",
              title="业务视图页面", business_outcome="打开一屏回答三问"),
        _card("T-1403", state="done", discovery_status="signed",
              title="按组折叠视图", business_outcome="按任务组折叠展开",
              demo_ref=""),
        _card("T-1404", state="ready", discovery_status="pending",
              title="等待签字的任务", blocked_reason="等待 Discovery 签字"),
        _card("T-1405", state="blocked", title="等外部系统的任务",
              blocked_reason="依赖未满足"),
        _card("T-1406", state="ready", title="等 IT 支持的任务",
              blocked_reason="外部阻塞"),
        _card("T-1407", state="running", series="other-series", title="别的组"),
    ]


def _build(tmp_path, cards=None, status_map=None):
    coord = tmp_path
    _write_docs(coord)
    return bv.build_business_view(cards or _cards(), coord, status_map, series="internal-light")


# --------------------------------------------------------------------------- #
# 文档解析
# --------------------------------------------------------------------------- #
def test_parse_discovery_and_plan_docs():
    disc = bv.parse_discovery_doc(DISCOVERY_MD)
    assert disc["status"] == "signed"
    assert disc["status_raw"] == "已签字"
    assert disc["关联任务组"] == "internal-light"
    assert disc["业务负责人签字"].startswith("周明")
    assert "内部研发负责人" in disc["真实问题假设"]
    assert "?view=business" in disc["最小验证实验"]
    assert "少做 3 次" in disc["成功标准"]
    assert len(disc["exclusions"]) == 3
    assert any("不做新的任务卡片类型" in x for x in disc["exclusions"])
    assert any("不接 LightMem" in x for x in disc["exclusions"])

    plan = bv.parse_plan_doc(PLAN_MD)
    assert "手工拼进度" in plan["hypothesis"]
    assert "一屏回答三问" in plan["goals"]
    assert "看板透出业务视图" in plan["validation_path"]
    assert len(plan["out_of_scope"]) == 3
    assert len(plan["changes"]) == 6
    assert plan["changes"][0]["日期"] == "2026-12-20"
    assert plan["changes"][-1]["变化"] == "验证路径优先离线样例"


# --------------------------------------------------------------------------- #
# 三问字段
# --------------------------------------------------------------------------- #
def test_three_questions_fields(tmp_path):
    view = _build(tmp_path)
    assert view["group"] == "internal-light"
    assert view["series"] == "internal-light"
    v = view["validating"]
    assert "内部研发负责人" in v["hypothesis"]
    assert "?view=business" in v["experiment"]
    assert "少做 3 次" in v["expected"]
    assert v["stage"] == "问题已确认"
    assert "一屏回答三问" in v["goal"]
    assert v["discovery_present"] is True and v["plan_present"] is True

    # 已经能用什么：只有 done + demo_ref 的卡
    assert [r["id"] for r in view["ready"]] == ["T-1401"]
    r = view["ready"][0]
    assert r["status"] == "已验证可用" and r["status_label"] == "已验证可用"
    assert r["demo_ref"] == "https://example.com/demo/internal-light"
    assert r["acceptor"] == "周明"
    assert "少做 3 次" in r["title"]

    # 明确不做：Discovery 排除项 + 计划明确不做
    assert view["out_of_scope_label"] == "本阶段明确不做"
    joined = "\n".join(view["out_of_scope"])
    assert "不做新的任务卡片类型" in joined
    assert "不新增任务卡片类型" in joined
    assert "不做权限系统与客户只读外链" in joined

    # 最近调整：最近 5 条
    assert view["changes_label"] == "最近调整"
    assert len(view["changes"]) == 5
    assert view["changes"][0]["日期"] == "2026-12-21"
    assert view["changes"][-1]["变化"] == "验证路径优先离线样例"
    assert view["changes"][-1]["change"] == "验证路径优先离线样例"

    # 组列表
    groups = {g["name"]: g for g in view["groups"]}
    assert groups["internal-light"]["total"] == 6
    assert groups["other-series"]["total"] == 1
    assert groups["internal-light"]["blocked"] == 3


def test_done_without_demo_not_in_ready(tmp_path):
    view = _build(tmp_path)
    ready_ids = {r["id"] for r in view["ready"]}
    assert "T-1403" not in ready_ids
    pending_ids = {p["id"] for p in view["pending_demo"]}
    assert pending_ids == {"T-1403"}
    p = view["pending_demo"][0]
    assert p["status"] == "待补 demo"
    assert p["status_label"] == "待补 demo"
    assert p["demo_ref"] == ""


# --------------------------------------------------------------------------- #
# 阻塞映射与 needs_you
# --------------------------------------------------------------------------- #
def test_blocked_mapping_and_needs_you(tmp_path):
    view = _build(tmp_path)
    by_id = {b["id"]: b for b in view["blocked"]}
    assert set(by_id) == {"T-1404", "T-1405", "T-1406"}

    b1 = by_id["T-1404"]  # 等待 Discovery 签字
    assert b1["business_reason"] == "等待业务负责人确认问题"
    assert b1["needs_you"] is True
    assert b1["needs_you_label"] == "需要您确认"
    assert b1["blocked_reason"] == "等待 Discovery 签字"

    b2 = by_id["T-1405"]  # 依赖未满足
    assert b2["business_reason"] == "等待外部系统"
    assert b2["needs_you"] is False and b2["needs_you_label"] == ""

    b3 = by_id["T-1406"]  # 外部阻塞
    assert b3["business_reason"] == "等待 IT 支持"
    assert b3["needs_you"] is False

    # 阻塞置顶：需要您确认的排最前
    assert view["blocked"][0]["id"] == "T-1404"
    assert view["what_blocked"][0]["needs_you"] is True
    assert view["what_blocked"][0]["needs_you_label"] == "需要您确认"


def test_blocked_reason_mapping_rules():
    sm = bv.load_status_map()
    assert bv.map_blocked_reason("等待业务方确认规则", sm) == ("等待业务方确认规则", True)
    assert bv.map_blocked_reason("依赖未满足", sm)[0] == "等待外部系统"
    assert bv.map_blocked_reason("外部阻塞（等第三方接口）", sm)[0] == "等待 IT 支持"
    # 未知原因走兜底文案
    assert bv.map_blocked_reason("某个没见过的原因", sm) == ("状态待确认", False)


# --------------------------------------------------------------------------- #
# 映射表配置生效与覆盖
# --------------------------------------------------------------------------- #
def test_status_map_config_and_override(tmp_path, monkeypatch):
    # 默认配置生效
    view = _build(tmp_path)
    assert view["blocked"][0]["business_reason"] == "等待业务负责人确认问题"

    # 自定义配置：改阻塞文案与 done 文案
    custom = json.loads((ROOT / "config" / "business-status-map.json").read_text(encoding="utf-8"))
    custom["blocked_reasons"]["等待 Discovery 签字"]["text"] = "需要老板拍板"
    custom["blocked_reasons"]["等待 Discovery 签字"]["needs_you"] = False
    custom["card_states"]["done"] = "已经上线可用"
    custom["labels"]["verified"] = "已经上线可用"
    custom_file = tmp_path / "custom-map.json"
    custom_file.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")

    # 显式路径
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    v2 = bv.build_business_view(_cards(), coord, custom_file, series="internal-light")
    b1 = {b["id"]: b for b in v2["blocked"]}["T-1404"]
    assert b1["business_reason"] == "需要老板拍板"
    assert b1["needs_you"] is False and b1["needs_you_label"] == ""
    assert v2["ready"][0]["status"] == "已经上线可用"

    # 环境变量 BUSINESS_STATUS_MAP 覆盖默认
    monkeypatch.setenv("BUSINESS_STATUS_MAP", str(custom_file))
    v3 = bv.build_business_view(_cards(), coord, None, series="internal-light")
    assert {b["id"]: b for b in v3["blocked"]}["T-1404"]["business_reason"] == "需要老板拍板"
    # load_status_map() 也优先读环境变量
    assert bv.load_status_map()["blocked_reasons"]["等待 Discovery 签字"]["text"] == "需要老板拍板"


# --------------------------------------------------------------------------- #
# 脱敏
# --------------------------------------------------------------------------- #
def test_free_text_is_sanitized(tmp_path):
    cards = [
        _card("T-1410", state="done", discovery_status="signed",
              title=r"C:\Users\skywalk\secret\project.xlsx 的报表",
              business_outcome=r"读取 C:\Users\skywalk\secret 与 192.168.1.9 后少做 3 次核对，机器 doubao-win",
              demo_ref=r"https://192.168.1.9/share/demo.html",
              result_agent="skywalk"),
        _card("T-1411", state="ready", blocked_reason="等待业务方确认规则（192.168.1.9 上）"),
    ]
    view = _build(tmp_path, cards=cards)
    text = json.dumps(view, ensure_ascii=False)
    for leaked in ("C:\\\\Users", "192.168.1.9", "skywalk\\secret", "doubao-win"):
        assert leaked not in text, f"业务视图泄漏敏感串：{leaked}"
    assert "[已脱敏]" in view["ready"][0]["title"]
    assert "[已脱敏]" in view["ready"][0]["demo_ref"]
    assert "[已脱敏]" in view["blocked"][0]["blocked_reason"]
    # 验收人也走脱敏
    assert "skywalk" not in view["ready"][0]["acceptor"]


# --------------------------------------------------------------------------- #
# 缺失文档 & 未指定 series
# --------------------------------------------------------------------------- #
def test_missing_docs_return_structured_empty_state(tmp_path):
    empty_coord = tmp_path / "no-docs"
    empty_coord.mkdir()
    view = bv.build_business_view(_cards(), empty_coord, None, series="ghost-series")
    assert view["missing_documents"]
    assert "discovery/ghost-series.md" in view["missing_documents"]
    assert "plans/ghost-series-plan.md" in view["missing_documents"]
    v = view["validating"]
    assert v["hypothesis"] is None
    assert v["experiment"] is None
    assert v["expected"] is None
    assert v["stage"] is None
    assert v["discovery_present"] is False and v["plan_present"] is False
    assert view["out_of_scope"] == []
    assert view["changes"] == []
    assert view["ready"] == [] and view["blocked"] == [] and view["pending_demo"] == []
    assert view["empty"] is True


def test_no_series_only_returns_groups(tmp_path):
    view = bv.build_business_view(_cards(), tmp_path, None, series=None)
    assert view["group"] is None
    assert set(view.keys()) == {"group", "groups"}
    names = {g["name"] for g in view["groups"]}
    assert names == {"internal-light", "other-series"}
    assert "" not in names


def test_load_status_map_falls_back_when_missing():
    sm = bv.load_status_map("/nonexistent/path/map.json")
    assert sm["card_states"]["done"] == "已验证可用"


# --------------------------------------------------------------------------- #
# /api/business 路由
# --------------------------------------------------------------------------- #
def _serve(cards, hive_dir, business_map="", first_wait=1.0):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=first_wait,
                          hive_dir=str(hive_dir), business_map=str(business_map or ""))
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
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def test_api_business_response_and_errors(tmp_path):
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    srv, thread = _serve(_cards(), coord)
    try:
        # 1) 带 series：三问 + 明细
        status, body = _request(srv, "GET", "/api/business?series=internal-light")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["group"] == "internal-light"
        assert [r["id"] for r in data["ready"]] == ["T-1401"]
        assert [p["id"] for p in data["pending_demo"]] == ["T-1403"]
        bmap = {b["id"]: b for b in data["blocked"]}
        assert bmap["T-1404"]["needs_you"] is True
        assert bmap["T-1404"]["needs_you_label"] == "需要您确认"
        assert "少做 3 次" in data["validating"]["expected"]
        assert data["out_of_scope"]
        assert len(data["changes"]) == 5
        assert data["meta"]["data_generated_at"] is None or isinstance(data["meta"]["data_generated_at"], str)

        # 2) 不带 series：只回组列表
        status, body = _request(srv, "GET", "/api/business")
        assert status == 200
        data = json.loads(body)
        assert data["group"] is None
        assert {g["name"] for g in data["groups"]} >= {"internal-light", "other-series"}

        # 3) 非法 series → 400
        status, body = _request(srv, "GET", "/api/business?series=../etc/passwd")
        assert status == 400
        assert json.loads(body)["error"] == "bad_series"

        # 4) 未知 series → 200 空态 + missing_documents
        status, body = _request(srv, "GET", "/api/business?series=ghost-group")
        assert status == 200
        data = json.loads(body)
        assert data["ready"] == [] and data["blocked"] == []
        assert "discovery/ghost-group.md" in data["missing_documents"]
        assert data["validating"]["hypothesis"] is None

        # 5) /api 端点清单含 /api/business
        status, body = _request(srv, "GET", "/api")
        assert status == 200
        assert "/api/business" in json.loads(body)["endpoints"]

        # 6) 不接 POST
        status, body = _request(srv, "POST", "/api/business")
        assert status == 404
    finally:
        _stop(srv, thread)


def test_api_business_uses_override_map(tmp_path):
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    custom = json.loads((ROOT / "config" / "business-status-map.json").read_text(encoding="utf-8"))
    custom["blocked_reasons"]["等待 Discovery 签字"]["text"] = "接口覆盖后的文案"
    map_file = tmp_path / "override.json"
    map_file.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")
    srv, thread = _serve(_cards(), coord, business_map=map_file)
    try:
        status, body = _request(srv, "GET", "/api/business?series=internal-light")
        assert status == 200
        data = json.loads(body)
        bmap = {b["id"]: b for b in data["blocked"]}
        assert bmap["T-1404"]["business_reason"] == "接口覆盖后的文案"
    finally:
        _stop(srv, thread)


def test_api_business_does_not_write_files(tmp_path):
    """只读：请求 /api/business 前后协调仓目录无新增/修改。"""
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    before = {str(p.relative_to(coord)): p.read_bytes()
              for p in coord.rglob("*") if p.is_file()}
    srv, thread = _serve(_cards(), coord)
    try:
        status, _ = _request(srv, "GET", "/api/business?series=internal-light")
        assert status == 200
    finally:
        _stop(srv, thread)
    after = {str(p.relative_to(coord)): p.read_bytes()
             for p in coord.rglob("*") if p.is_file()}
    assert before == after
