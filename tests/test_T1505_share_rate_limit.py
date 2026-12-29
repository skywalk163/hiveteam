# -*- coding: utf-8 -*-
"""T-1505 验收：分享访问限流（每 jti 每分钟 N 次 → 429 + Retry-After + 审计）。"""

from __future__ import annotations

import http.client
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402
import dashboard_api as api  # noqa: E402

SECRET = "test-secret-for-T1505-0123456789abcdef"
NOW = 1_800_000_000


def _card(tid="T-1401", **extra):
    card = {
        "id": tid, "title": "任务 " + tid, "state": "running", "owner": "doubao-mac",
        "priority": "P0", "repo": "hiveteam", "series": "alpha",
        "updated_at": "2026-12-29T10:00:00+08:00", "finished_at": "",
        "paths": ["scripts"], "needs": ["code"], "verify": ["pytest -q"],
    }
    card.update(extra)
    return card


def _serve(cards, hive_dir):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="test")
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


def _get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Retry-After"), resp.read()
    finally:
        conn.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    monkeypatch.setenv("HIVE_BUSINESS_REVOKED", str(tmp_path / "revoked.json"))
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_RATE_LIMIT", raising=False)
    monkeypatch.delenv("HIVE_BUSINESS_NOW", raising=False)
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord, "audit": audit}


def test_limiter_unit_window_and_retry_after(env):
    limiter = bs.ShareRateLimiter(limit=2)
    assert limiter.check("j1", now=1000.0) == (True, 0)
    assert limiter.check("j1", now=1001.0) == (True, 0)
    allowed, retry = limiter.check("j1", now=1002.0)
    assert allowed is False and retry == 58  # ceil(60 - (1002-1000))
    # 别的 jti 不受影响
    assert limiter.check("j2", now=1002.0) == (True, 0)
    # 同一分钟内仍被限（只剩更近的命中）
    allowed, retry2 = limiter.check("j1", now=1030.0)
    assert allowed is False and retry2 == 30  # ceil(60 - (1030-1000))，最早命中决定
    # 窗口过后恢复（1001/1002 的命中都过期）
    assert limiter.check("j1", now=1062.0) == (True, 0)


def test_default_and_invalid_config_unlimited(env, monkeypatch):
    limiter = bs.ShareRateLimiter()
    for i in range(50):
        assert limiter.check("j1", now=1000.0 + i * 0.001) == (True, 0)
    for bad in ("abc", "-3", "0", ""):
        monkeypatch.setenv("HIVE_BUSINESS_SHARE_RATE_LIMIT", bad)
        limiter2 = bs.ShareRateLimiter()
        assert limiter2.limit == 0
        assert limiter2.check("j1", now=1000.0) == (True, 0)


def test_api_429_retry_after_audit_and_recovery(env, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_RATE_LIMIT", "2")
    monkeypatch.setenv("HIVE_BUSINESS_NOW", "1000")
    res = bs.mint("alpha", ttl=3600, now=1000)

    srv, thread = _serve([_card()], env["coord"])
    try:
        path = f"/api/business?series=alpha&share={res['token']}"
        for _ in range(2):
            status, retry, body = _get(srv, path)
            assert status == 200, body[:200]

        status, retry, body = _get(srv, path)
        assert status == 429, body[:200]
        assert json.loads(body) == {"error": "rate_limited"}
        assert retry is not None and retry.isdigit() and int(retry) > 0
        assert 1 <= int(retry) <= 60

        # 审计落一条 ok:false, reason:rate_limited
        lines = [json.loads(x) for x in env["audit"].read_text(encoding="utf-8").splitlines()
                 if x.strip()]
        rl = [x for x in lines if x.get("reason") == "rate_limited"]
        assert len(rl) == 1
        assert rl[0]["ok"] is False and rl[0]["jti"] == res["jti"]
        assert rl[0]["series"] == "alpha"

        # 窗口过后恢复
        monkeypatch.setenv("HIVE_BUSINESS_NOW", str(1000 + 61))
        status, _, body = _get(srv, path)
        assert status == 200, body[:200]
    finally:
        _stop(srv, thread)


def test_api_default_no_limit(env, monkeypatch):
    res = bs.mint("alpha", minutes=60)
    srv, thread = _serve([_card()], env["coord"])
    try:
        path = f"/api/business?series=alpha&share={res['token']}"
        for _ in range(12):
            status, _, body = _get(srv, path)
            assert status == 200, body[:200]
    finally:
        _stop(srv, thread)


def test_api_invalid_rate_limit_env_treated_unlimited(env, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_RATE_LIMIT", "not-a-number")
    res = bs.mint("alpha", minutes=60)
    srv, thread = _serve([_card()], env["coord"])
    try:
        path = f"/api/business?series=alpha&share={res['token']}"
        for _ in range(5):
            status, _, body = _get(srv, path)
            assert status == 200, body[:200]
    finally:
        _stop(srv, thread)