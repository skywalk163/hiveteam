# -*- coding: utf-8 -*-
"""T-0808 验收：运维可观测层（metrics.json + /api/metrics + 运维条）。

覆盖卡面点名的四类边界：
  * metrics.json 缺失 / 损坏 / 时钟回拨 —— 一律 null，页面显示「未知」，不显示 0；
  * bridge 心跳滞后 —— 按阈值分黄/红，而不是「有文件就算绿」；
  * 契约违规数 —— 从 bridge 的累计值透出；
  * 白名单 —— /api/metrics 只回指标字段，不带路径、环境变量、密钥。

跑法：python3 -m pytest -q tests/test_dashboard_metrics.py
"""

from __future__ import annotations

import http.client
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "bridge"))

import dashboard_api as api  # noqa: E402
import hive_buzz_bridge as bridge  # noqa: E402

TODAY = "2026-12-12"


def _iso(seconds_ago=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))


def _write_metrics(path, **overrides):
    payload = {
        "schema_version": 1,
        "bridge_last_cycle_at": _iso(5),
        "events_published_total": 12,
        "contract_violations_total": 0,
        "last_error": None,
        "interval": 60.0,
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


# --------------------------------------------------------------------------
# 读取 metrics.json：缺 / 坏 / 好
# --------------------------------------------------------------------------
def test_missing_metrics_file_is_unknown(tmp_path):
    data, state = api.read_bridge_metrics(tmp_path / "nope.json")
    assert data == {} and state == "missing"


def test_corrupt_metrics_file_is_unknown(tmp_path):
    path = tmp_path / "metrics.json"
    path.write_text("{not json", encoding="utf-8")
    data, state = api.read_bridge_metrics(path)
    assert data == {} and state == "corrupt"

    path.write_text("[1,2,3]", encoding="utf-8")
    data, state = api.read_bridge_metrics(path)
    assert data == {} and state == "corrupt"


def test_valid_metrics_file_only_keeps_whitelist(tmp_path):
    path = tmp_path / "metrics.json"
    payload = _write_metrics(path, secret="/home/user/.hiveteam/keys/d6-bridge.key")
    data, state = api.read_bridge_metrics(path)
    assert state == "ok"
    assert data["events_published_total"] == 12
    assert data["interval"] == 60.0
    assert "secret" not in data, "未知字段不能透传"


# --------------------------------------------------------------------------
# Dashboard.metrics 口径
# --------------------------------------------------------------------------
def _dashboard(cards=None, data_time=""):
    dash = api.Dashboard(api.StaticStatus(cards or [], data_generated_at=data_time),
                         ttl=60.0, cache_file=None, source_label="test")
    return dash


def test_metrics_null_when_nothing_known(tmp_path):
    dash = _dashboard()
    m = dash.metrics(bridge_path=tmp_path / "missing.json")
    assert m["data_age_seconds"] is None
    assert m["data_level"] is None
    assert m["bridge_state"] == "missing"
    assert m["bridge_lag_seconds"] is None
    assert m["contract_violations"] is None
    assert m["bridge_last_cycle_at"] is None
    assert m["sse_clients"] == 0, "连接数是 0 不是未知：它就是 0"


def test_metrics_lag_from_cycle_time(tmp_path):
    path = tmp_path / "metrics.json"
    _write_metrics(path, bridge_last_cycle_at=_iso(600), interval=60.0)
    m = _dashboard().metrics(bridge_path=path)
    assert m["bridge_state"] == "ok"
    assert 590 <= m["bridge_lag_seconds"] <= 620
    assert m["bridge_lag_critical_s"] == 300.0, "阈值不能低于 5 分钟，否则一抖就红"
    assert m["bridge_lag_warn_s"] == 120.0


def test_metrics_clock_backwards_is_not_fresh(tmp_path):
    path = tmp_path / "metrics.json"
    _write_metrics(path, bridge_last_cycle_at=_iso(-3600))  # 未来一小时
    m = _dashboard().metrics(bridge_path=path)
    assert m["bridge_clock_skew"] is True
    assert m["bridge_lag_seconds"] == 0.0, "时钟回拨按 0 计，但要单独标出"


def test_metrics_contract_violations_surface(tmp_path):
    path = tmp_path / "metrics.json"
    _write_metrics(path, contract_violations_total=4, last_error="relay 503")
    m = _dashboard().metrics(bridge_path=path)
    assert m["contract_violations"] == 4
    assert m["bridge_error"] == "relay 503"


def test_metrics_data_age_from_snapshot():
    cards = [{"id": "T-0001", "title": "卡", "state": "running", "owner": "a",
              "finished_at": TODAY + "T00:00:00+08:00"}]
    dash = _dashboard(cards, data_time=_iso(30))
    dash.refresh(force=True)
    m = dash.metrics(bridge_path=Path("/nonexistent/metrics.json"))
    assert m["data_age_seconds"] is not None
    assert m["data_level"] in ("ok", "warn", "critical")


# --------------------------------------------------------------------------
# bridge 侧写盘：原子、累计、失败不影响发布
# --------------------------------------------------------------------------
def test_bridge_write_metrics_accumulates(tmp_path, monkeypatch):
    path = tmp_path / "bridge" / "metrics.json"
    monkeypatch.setenv("BRIDGE_METRICS_FILE", str(path))
    bridge.write_metrics({"events_published": 3, "contract_violations": 0}, interval=60)
    first = json.loads(path.read_text(encoding="utf-8"))
    assert first["events_published_total"] == 3
    assert first["schema_version"] == 1
    assert first["interval"] == 60.0

    bridge.write_metrics({"events_published": 2, "contract_violations": 1}, interval=60)
    second = json.loads(path.read_text(encoding="utf-8"))
    assert second["events_published_total"] == 5
    assert second["contract_violations_total"] == 1
    # 原子写：目录里不应留临时文件
    assert [p.name for p in path.parent.iterdir() if p.name.startswith(".metrics-")] == []


def test_bridge_write_metrics_survives_corrupt_previous(tmp_path, monkeypatch):
    path = tmp_path / "metrics.json"
    path.write_text("garbage", encoding="utf-8")
    monkeypatch.setenv("BRIDGE_METRICS_FILE", str(path))
    bridge.write_metrics({"events_published": 1, "contract_violations": 0}, interval=30)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["events_published_total"] == 1, "坏文件不能让计数永久归零"


def test_bridge_metrics_write_failure_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGE_METRICS_FILE", str(tmp_path))  # 故意指向目录
    bridge.write_metrics({"events_published": 1, "contract_violations": 0})  # 不抛


# --------------------------------------------------------------------------
# /api/metrics HTTP
# --------------------------------------------------------------------------
@pytest.fixture()
def server(tmp_path, monkeypatch):
    metrics = tmp_path / "metrics.json"
    _write_metrics(metrics, contract_violations_total=2)
    monkeypatch.setenv("BRIDGE_METRICS_FILE", str(metrics))
    cards = [{"id": "T-0001", "title": "卡", "state": "running", "owner": "a",
              "finished_at": TODAY + "T00:00:00+08:00"}]
    dash = _dashboard(cards)
    dash.refresh(force=True)
    srv = api.make_server(dash, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.1, first_wait=1.0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _get_json(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, raw
    finally:
        conn.close()


def test_api_metrics_whitelist(server):
    status, raw = _get_json(server, "/api/metrics")
    assert status == 200
    body = json.loads(raw)
    assert set(body) == {
        "generated_at", "data_age_seconds", "data_level", "data_warn_s",
        "data_critical_s", "bridge_state", "bridge_last_cycle_at",
        "bridge_lag_seconds", "bridge_interval_seconds", "bridge_clock_skew",
        "bridge_lag_warn_s", "bridge_lag_critical_s", "contract_violations",
        "events_published_total", "bridge_error", "sse_clients",
        "provider_failures", "cache_hit", "cache_miss", "uptime_seconds",
    }, "只回白名单字段"
    assert "metrics.json" not in raw and str(ROOT) not in raw, "不能泄露路径"


def test_api_metrics_counts_cache(server):
    _get_json(server, "/api/summary")
    _get_json(server, "/api/summary")
    _, raw = _get_json(server, "/api/metrics")
    body = json.loads(raw)
    assert body["cache_hit"] >= 1
    assert body["uptime_seconds"] >= 0


def test_cache_miss_counted_before_first_snapshot():
    dash = _dashboard([])
    dash.peek(wait=0)  # 冷启动：还没有快照，这次读记一次 miss（后台会补数）
    with dash._lock:
        assert dash._cache_miss >= 1
        assert dash._cache_hit == 0


def test_api_metrics_sse_clients(server):
    sock = socket.create_connection(server.server_address, timeout=5)
    try:
        sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: test\r\nAccept: text/event-stream\r\n\r\n")
        sock.recv(256)  # 读到第一段就够，连接还开着
        deadline = time.time() + 3
        seen = 0
        while time.time() < deadline:
            _, raw = _get_json(server, "/api/metrics")
            seen = json.loads(raw)["sse_clients"]
            if seen >= 1:
                break
            time.sleep(0.05)
        assert seen >= 1, "连着 SSE 时 sse_clients 必须 >= 1"
    finally:
        sock.close()

    deadline = time.time() + 3
    while time.time() < deadline:
        _, raw = _get_json(server, "/api/metrics")
        if json.loads(raw)["sse_clients"] == 0:
            break
        time.sleep(0.05)
    assert json.loads(raw)["sse_clients"] == 0, "断开后计数要回落"


def test_api_metrics_is_read_only(server, tmp_path):
    metrics_path = Path(tmp_path / "metrics.json")
    before = metrics_path.read_bytes()
    _get_json(server, "/api/metrics")
    assert metrics_path.read_bytes() == before


# --------------------------------------------------------------------------
# 页面运维条结构
# --------------------------------------------------------------------------
def test_page_has_ops_bar():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    for anchor in ('id="opsBar"', 'id="opsData"', 'id="opsBridge"',
                   'id="opsContract"', 'id="opsSse"'):
        assert anchor in html
    assert "setInterval(pollMetrics, 1000)" in html, "1 秒轮询 /api/metrics"
    assert 'metrics: "/api/metrics"' in html
    # 不靠颜色单独表意：每个状态都有符号
    assert 'var OPS_LEVEL_ICON' in html

# --------------------------------------------------------------------------
# 结构化日志：同一套字段、单行 JSON、密钥不入日志
# --------------------------------------------------------------------------
def test_bridge_log_event_is_single_json_line(capsys):
    bridge.log_event(tid="T-0001", event="card.claimed", kind="publish",
                     outcome="accepted", duration_ms=42, secret="nsec1" + "q" * 58)
    line = capsys.readouterr().err.strip()
    payload = json.loads(line)
    assert payload["component"] == "bridge"
    for key in ("tid", "event", "kind", "outcome", "duration_ms"):
        assert key in payload
    assert payload["duration_ms"] == 42
    assert "nsec1" not in line, "密钥不能进日志"


def test_api_log_event_masks_keylike_text(capsys):
    api.log_event(tid="T-0002", event="metrics.bridge_state", kind="metrics",
                  outcome="ok", note="pubkey " + "a" * 64)
    line = capsys.readouterr().err.strip()
    payload = json.loads(line)
    assert payload["component"] == "api"
    assert payload["tid"] == "T-0002"
    assert "a" * 64 not in line
    assert "<redacted>" in line


# --------------------------------------------------------------------------
# T-0920：首屏运维条降级口径（不裸奔 ? / 未运行 / 0 个告警）
# --------------------------------------------------------------------------
def test_ops_bar_downgrade_copy_is_explicit():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    assert 'bridgeText = "未运行"' not in html
    assert "本次未采集" in html and "不代表故障" in html
    assert "未上报" in html
    assert "0 个 · 空闲" in html
    # SSE 为 0 不再按告警渲染
    assert 'paintOps("opsSse", "warn"' not in html
    # 缺指标时不再用带问号的「未知」裸奔：接口在但字段缺失时写明「未上报 / 本次未采集」
    assert 'paintOps("opsContract", "unknown", "未上报"' in html
    assert 'bridgeText = "本次未采集"' in html


def test_leaderboard_empty_state_has_no_raw_path():
    html = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
    assert 'reason === "not_initialized"' in html
    assert "尚未初始化" in html
