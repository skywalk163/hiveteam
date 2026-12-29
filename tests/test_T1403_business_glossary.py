# -*- coding: utf-8 -*-
"""T-1403 验收：业务视图术语表（discovery/<组>.memory.json → /api/business + 页面折叠区）。"""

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
| 当前状态 | 已签字 |
| 关联任务组 | alpha |
"""


def _card(tid="T-1901", **extra):
    card = {
        "id": tid,
        "title": "任务 " + tid,
        "state": "done",
        "owner": "doubao-mac",
        "series": "alpha",
        "updated_at": NOW,
        "finished_at": "",
        "business_outcome": "少做 3 次手工核对",
        "demo_ref": "https://example.com/demo/alpha",
    }
    card.update(extra)
    return card


def _memory(series="alpha", schema="fde.memory/v1", **extra):
    data = {
        "schema": schema,
        "series": series,
        "updated_at": NOW,
        "glossary": [
            {"term": "MOU", "meaning": "备忘录，客户内部立项依据"},
            {"term": "周会", "meaning": "每周进度同步会"},
        ],
        "stakeholders": [{"name": "周明", "role": "内部研发负责人"}],
        "compliance_redlines": ["客户敏感信息不得进入演示环境"],
        "data_quirks": ["金额按分存储"],
        "history": [{"date": "2026-12-28", "summary": "Discovery 签字"}],
    }
    data.update(extra)
    return data


def _write_docs(coord: Path, memory=None):
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    (coord / "plans").mkdir(parents=True, exist_ok=True)
    (coord / "discovery" / "alpha.md").write_text(DISCOVERY_MD, encoding="utf-8")
    if memory is not None:
        (coord / "discovery" / "alpha.memory.json").write_text(
            memory if isinstance(memory, str) else json.dumps(memory, ensure_ascii=False),
            encoding="utf-8")


# --------------------------------------------------------------------------- #
# 数据层
# --------------------------------------------------------------------------- #
def test_memory_loaded_and_sanitized(tmp_path):
    mem = _memory()
    mem["glossary"].append({"term": "内网术语", "meaning": r"见 C:\Users\skywalk\secret 与 192.168.1.9"})
    _write_docs(tmp_path, mem)
    view = bv.build_business_view([_card()], tmp_path, None, series="alpha")
    assert [g["term"] for g in view["glossary"]] == ["MOU", "周会", "内网术语"]
    assert view["glossary"][0]["meaning"] == "备忘录，客户内部立项依据"
    assert view["stakeholders"] == [{"name": "周明", "role": "内部研发负责人"}]
    assert view["compliance_redlines"] == ["客户敏感信息不得进入演示环境"]
    assert view["data_quirks"] == ["金额按分存储"]
    assert "memory_ignored" not in view
    text = json.dumps(view, ensure_ascii=False)
    assert "skywalk" not in text and "192.168.1.9" not in text
    assert "[已脱敏]" in text
    # 不把 memory 文件算进 missing_documents
    assert all("memory.json" not in x for x in view["missing_documents"])


def test_memory_missing_returns_empty_arrays_without_error(tmp_path):
    _write_docs(tmp_path)
    view = bv.build_business_view([_card()], tmp_path, None, series="alpha")
    assert view["glossary"] == []
    assert view["stakeholders"] == []
    assert view["compliance_redlines"] == []
    assert view["data_quirks"] == []
    assert "memory_ignored" not in view
    assert all("memory.json" not in x for x in view["missing_documents"])


def test_memory_bad_json_and_mismatch_ignored(tmp_path):
    _write_docs(tmp_path, "{not valid json")
    view = bv.build_business_view([_card()], tmp_path, None, series="alpha")
    assert view["glossary"] == [] and view["stakeholders"] == []
    assert view["memory_ignored"] is True
    assert all("memory.json" not in x for x in view["missing_documents"])

    _write_docs(tmp_path, _memory(schema="fde.memory/v0"))
    v2 = bv.build_business_view([_card()], tmp_path, None, series="alpha")
    assert v2["glossary"] == [] and v2["memory_ignored"] is True

    _write_docs(tmp_path, _memory(series="other-group"))
    v3 = bv.build_business_view([_card()], tmp_path, None, series="alpha")
    assert v3["glossary"] == [] and v3["memory_ignored"] is True


def test_external_projection_keeps_glossary_fields(tmp_path):
    _write_docs(tmp_path, _memory())
    view = bv.build_business_view([_card()], tmp_path, None, series="alpha")
    ext = bv.external_projection(view)
    assert ext["glossary"][0]["term"] == "MOU"
    assert ext["stakeholders"] == [{"name": "周明", "role": "内部研发负责人"}]
    assert ext["compliance_redlines"] == ["客户敏感信息不得进入演示环境"]
    assert ext["data_quirks"] == ["金额按分存储"]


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


def _request(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_api_business_returns_glossary_internal_and_share(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", "test-secret-for-T1403-0123456789abcdef")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    coord = tmp_path / "coord"
    coord.mkdir()
    _write_docs(coord, _memory())
    token = bs.mint("alpha", minutes=60)["token"]
    srv, thread = _serve([_card()], coord)
    try:
        status, body = _request(srv, "/api/business?series=alpha")
        assert status == 200, body[:200]
        data = json.loads(body)
        assert data["glossary"][0]["term"] == "MOU"
        assert data["stakeholders"][0]["name"] == "周明"
        assert data["compliance_redlines"] == ["客户敏感信息不得进入演示环境"]

        status, body = _request(srv, f"/api/business?share={token}")
        assert status == 200, body[:200]
        ext = json.loads(body)
        assert ext["share"]["mode"] == "external"
        assert ext["glossary"][0]["term"] == "MOU"
        assert ext["compliance_redlines"] == ["客户敏感信息不得进入演示环境"]
        assert ext["data_quirks"] == ["金额按分存储"]
    finally:
        _stop(srv, thread)


# --------------------------------------------------------------------------- #
# 前端
# --------------------------------------------------------------------------- #
def test_frontend_glossary_section_structure_and_hide_logic():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    block = html.split('id="businessApp"', 1)[1].split("<script", 1)[0]
    assert 'id="bizGlossaryWrap"' in block
    script = "\n".join(re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I))
    assert "function renderBusinessGlossary" in script
    m = re.search(r"function\s+renderBusinessGlossary\s*\([^)]*\)\s*\{", script)
    assert m
    depth = 0
    for idx in range(m.end() - 1, len(script)):
        ch = script[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                fn = script[m.start():idx + 1]
                break
    assert '<details class="biz-changes" id="bizGlossary">' in fn
    assert "open" not in fn.split("<details")[1].split(">")[0], "术语表详情默认必须折叠"
    assert "业务术语表" in fn
    assert "biz-glossary-table" in fn and "term" in fn and "meaning" in fn
    assert "合规红线" in fn
    assert "wrap.hidden = true" in fn and 'wrap.innerHTML = ""' in fn
    assert "renderBusinessGlossary(d)" in script
    # share 只读模式走同一个 renderBusiness，因此同样渲染
    assert "renderBusiness" in script
    assert "share" in script