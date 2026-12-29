# -*- coding: utf-8 -*-
"""T-1397 验收：GET /api/business?share=<token> 分享令牌校验 + 外部投影裁剪 + 访问审计。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import business_view as bv  # noqa: E402
import dashboard_api as api  # noqa: E402

NOW = "2026-12-28T12:00:00+08:00"

DISCOVERY_MD = """# Discovery：内部研发协同 · 业务视图分享（internal-light）

> 当前状态：已签字
> 关联任务组：internal-light
> 业务负责人签字：周明（内部研发负责人）

| 字段 | 内容 |
|---|---|
| 客户原始诉求 | 每周都要问三次进度 |
| 真实问题假设 | 负责人需要快速回答三问 |
| 伪需求 / 排除项 | 1. 不做新的卡片类型；2. 不做权限系统 |
| 最小验证实验 | 用只读业务视图做演示 |
| 成功标准 | 一屏回答三问 |
| 业务负责人签字 | 周明（内部研发负责人） |
| 当前状态 | 已签字 |
| 关联任务组 | internal-light |
"""

PLAN_MD = """# 轻量计划：internal-light

## 当前假设

把工程状态翻译成业务三问即可减少手工核对。

## 本阶段目标

1. 一屏回答三问。

## 验证路径

1. 离线样例走通。

## 明确不做

- 不做新的任务卡片类型。
- 不做权限系统。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-20 | 首版计划建立 | Discovery 签字 | 基线冻结 |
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
        _card("T-1407", state="running", series="other-series", title="别的组"),
    ]


def _write_docs(coord: Path):
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    (coord / "plans").mkdir(parents=True, exist_ok=True)
    (coord / "discovery" / "internal-light.md").write_text(DISCOVERY_MD, encoding="utf-8")
    (coord / "plans" / "internal-light-plan.md").write_text(PLAN_MD, encoding="utf-8")


def _serve(cards, hive_dir, first_wait=1.0):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=first_wait,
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
        body = resp.read()
        return resp.status, body
    finally:
        conn.close()


def _all_keys(obj):
    keys = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys |= _all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            keys |= _all_keys(v)
    return keys


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1397-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord)
    return {"tmp": tmp_path, "coord": coord, "audit": audit}


def _mint(series="internal-light", **kw):
    return bs.mint(series, **kw)


def test_external_projection_pure():
    view = bv.build_business_view(_cards(), Path(__file__).parent, None, series="internal-light")
    ext = bv.external_projection(view)
    assert ext["share"] == {"mode": "external", "series": "internal-light"}
    assert "ref" not in ext["discovery"]
    assert "card_title" not in ext["ready"][0]
    assert "state" not in ext["ready"][0]
    assert "blocked_reason" not in ext["blocked"][0]
    assert set(ext["blocked"][0]) == {"id", "title", "business_reason", "reason_text",
                                      "needs_you", "needs_you_label"}
    assert "missing_documents" not in ext or ext["missing_documents"] == []


def test_share_api_ok_and_projection(env):
    coord = env["coord"]
    token = _mint(minutes=60)["token"]
    srv, thread = _serve(_cards(), coord)
    try:
        status, body = _request(srv, "GET", f"/api/business?share={token}")
        assert status == 200, body[:300]
        data = json.loads(body)
        assert data["share"]["mode"] == "external"
        assert data["share"]["series"] == "internal-light"
        assert data["series"] == "internal-light"
        assert [r["id"] for r in data["ready"]] == ["T-1401"]
        assert "少做 3 次" in data["ready"][0]["title"]
        assert {b["id"] for b in data["blocked"]} == {"T-1404"}
        assert data["blocked"][0]["needs_you"] is True
        assert data["out_of_scope"]
        assert data["changes"]
        # 外部投影不带工程字段
        keys = _all_keys(data)
        for forbidden in ("blocked_reason", "state", "card_title", "owner"):
            assert forbidden not in keys
        raw = body.decode("utf-8")
        assert "投影白名单透传 FDE 字段" not in raw
        assert "discovery/internal-light.md" not in raw
        assert "ref" not in data["discovery"]
    finally:
        _stop(srv, thread)
    # 审计有 ok 记录
    rows = [json.loads(x) for x in env["audit"].read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r["ok"] is True and r["series"] == "internal-light" for r in rows)


def test_share_scope_denied(env):
    coord = env["coord"]
    token = _mint(series="internal-light", minutes=60)["token"]
    srv, thread = _serve(_cards(), coord)
    try:
        status, body = _request(srv, "GET", f"/api/business?share={token}&series=other-series")
        assert status == 403
        assert json.loads(body)["error"] == "share_scope_denied"
        # series 与 token 一致时通过
        status, body = _request(srv, "GET", f"/api/business?share={token}&series=internal-light")
        assert status == 200
    finally:
        _stop(srv, thread)


def test_share_invalid_variants(env):
    coord = env["coord"]
    # 过期：签发时间早于当前 1 小时，TTL 1 分钟
    expired = bs.mint("internal-light", minutes=1, now=time.time() - 3600)["token"]
    # 撤销
    minted = _mint(minutes=60)
    revoked = minted["token"]
    bs.revoke(minted["jti"], by="test")
    # 篡改
    good = _mint(minutes=60)["token"]
    tampered = good[:-2] + ("AA" if not good.endswith("AA") else "BB")

    srv, thread = _serve(_cards(), coord)
    try:
        # T-1504：过期 → 403 share_expired；已吊销 → 403 share_revoked；其它无效令牌仍 401 share_invalid
        for path, want_status, want_error in (
            (f"/api/business?share={expired}", 403, "share_expired"),
            (f"/api/business?share={revoked}", 403, "share_revoked"),
            (f"/api/business?share={tampered}", 401, "share_invalid"),
            ("/api/business?share=", 401, "share_invalid"),
            ("/api/business?share=bs_bad.token", 401, "share_invalid"),
        ):
            status, body = _request(srv, "GET", path)
            assert status == want_status, (path, status, body)
            assert json.loads(body) == {"error": want_error}
    finally:
        _stop(srv, thread)
    rows = [json.loads(x) for x in env["audit"].read_text(encoding="utf-8").splitlines() if x.strip()]
    assert any(r["ok"] is False for r in rows)
    assert any(r["reason"] == "expired" for r in rows)
    assert any(r["reason"] == "revoked" for r in rows)


def test_no_share_keeps_internal_view(env):
    coord = env["coord"]
    srv, thread = _serve(_cards(), coord)
    try:
        status, body = _request(srv, "GET", "/api/business?series=internal-light")
        assert status == 200
        data = json.loads(body)
        keys = _all_keys(data)
        assert "state" in keys and "card_title" in keys and "blocked_reason" in keys
        assert "share" not in data
        assert data["discovery"]["ref"] == "discovery/internal-light.md"
    finally:
        _stop(srv, thread)