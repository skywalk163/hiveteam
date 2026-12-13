# -*- coding: utf-8 -*-
"""T-0807 验收：部署一致性闸门（构建戳 + /api/version + 发布校验脚本）。

全部离线：构建戳用临时目录，HTTP 用 `127.0.0.1:0` 起真服务再打请求。
`release_verify.sh --selftest` 由 shell 自己验（见 docs/p4-发布校验.md），
这里覆盖它依赖的两块数据：页面构建戳与 `/api/version` 的一致性语义。

跑法：python3 -m pytest -q tests/test_release_verify.py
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

import dashboard_api as api  # noqa: E402
import stamp_build  # noqa: E402

HTML_PATH = ROOT / "web" / "dashboard.html"


# --------------------------------------------------------------------------
# 构建戳注入
# --------------------------------------------------------------------------
def test_page_has_build_meta_and_footer_placeholder():
    html = HTML_PATH.read_text(encoding="utf-8")
    assert '<meta name="hiveteam-build"' in html, "页面必须有只读构建戳"
    assert 'id="footBuild"' in html, "页脚必须显示构建信息"
    assert "renderBuildStamp" in html, "构建戳要渲染到页脚"


def test_render_html_replaces_placeholder():
    html = '<meta name="hiveteam-build" content="unknown/unknown">'
    out = stamp_build.render_html(html, "abc123def456", "hive.v0")
    assert 'content="abc123def456/hive.v0"' in out


def test_render_html_inserts_meta_when_missing():
    html = ('<head><meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>x</title></head>")
    out = stamp_build.render_html(html, "abc123", "hive.v0")
    assert '<meta name="hiveteam-build" content="abc123/hive.v0">' in out


def test_build_info_reads_contract_version_from_bridge():
    info = stamp_build.build_info(ROOT, commit="abc123def456", build_time="2026-01-01T00:00:00Z")
    assert info["commit"] == "abc123def456"
    assert info["contract_version"] == "hive.v0"
    assert info["api_version"] == "1"


def test_build_info_unknown_when_no_commit(tmp_path):
    info = stamp_build.build_info(tmp_path, commit="", build_time="2026-01-01T00:00:00Z")
    assert info["commit"] == "unknown"
    assert info["contract_version"] == "unknown", "取不到契约版本也要写 unknown，不能编"


def test_check_flags_mismatch_and_unknown(tmp_path):
    (tmp_path / "web").mkdir()
    page = tmp_path / "web" / "dashboard.html"
    page.write_text('<meta name="hiveteam-build" content="aaaa/hive.v0">', encoding="utf-8")
    (tmp_path / "web" / "build-info.json").write_text(
        json.dumps({"commit": "bbbb", "contract_version": "hive.v0"}), encoding="utf-8")
    ok, problems = stamp_build.check(tmp_path)
    assert not ok and any("不一致" in item for item in problems)

    page.write_text('<meta name="hiveteam-build" content="unknown/unknown">', encoding="utf-8")
    (tmp_path / "web" / "build-info.json").write_text(
        json.dumps({"commit": "unknown", "contract_version": "unknown"}), encoding="utf-8")
    ok, problems = stamp_build.check(tmp_path)
    assert not ok and any("unknown" in item for item in problems)


# --------------------------------------------------------------------------
# /api/version
# --------------------------------------------------------------------------
@pytest.fixture()
def server(tmp_path):
    info = {"commit": "abc123def456", "contract_version": "hive.v0",
            "build_time": "2026-12-12T00:00:00Z", "api_version": "1"}
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "build-info.json").write_text(json.dumps(info), encoding="utf-8")

    dashboard = api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None, source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0, repo_root=tmp_path)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def test_api_version_returns_build_info(server):
    status, body = _get(server, "/api/version")
    assert status == 200
    assert body == {"commit": "abc123def456", "contract_version": "hive.v0",
                    "build_time": "2026-12-12T00:00:00Z", "api_version": "1"}
    # 白名单字段：不能泄露路径 / 环境 / 密钥
    assert set(body) == {"commit", "contract_version", "build_time", "api_version"}


def test_api_version_unknown_without_build_info(tmp_path):
    dashboard = api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None, source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0, repo_root=tmp_path)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        status, body = _get(srv, "/api/version")
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)
    assert status == 200
    assert body["commit"] == "unknown"
    assert body["build_time"] == "unknown", "构建时间取不到就是 unknown，不回落成当前时间"


def test_api_version_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVETEAM_BUILD_COMMIT", "feedfacecafe")
    monkeypatch.setenv("HIVETEAM_CONTRACT_VERSION", "hive.v1")
    info = api.build_info(tmp_path)
    assert info["commit"] == "feedfacecafe"
    assert info["contract_version"] == "hive.v1"


def test_version_endpoint_listed(server):
    status, body = _get(server, "/api/nope")
    assert status == 404
    assert "/api/version" in body["endpoints"], "未知接口的提示里要列出 /api/version"