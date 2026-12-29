# -*- coding: utf-8 -*-
"""T-1504 验收：分享令牌治理（--ttl/--expires-at、吊销清单、403 share_expired/share_revoked、旧 token 兼容）。"""

from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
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
import dashboard_api as api  # noqa: E402

SECRET = "test-secret-for-T1504-0123456789abcdef"
NOW = 1_800_000_000  # 2027-01-15 08:00:00 UTC


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sign(secret: str, body: str) -> str:
    return _b64e(hmac.new(secret.encode(), body.encode("ascii"), hashlib.sha256).digest())


def _forge(payload: dict, secret: str = SECRET) -> str:
    body = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                            sort_keys=True).encode())
    return "bs_" + body + "." + _sign(secret, body)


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
        return resp.status, resp.read()
    finally:
        conn.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(tmp_path / "shares.json"))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(tmp_path / "audit.jsonl"))
    revoked = tmp_path / "business_revoked.json"
    monkeypatch.setenv("HIVE_BUSINESS_REVOKED", str(revoked))
    coord = tmp_path / "coord"
    coord.mkdir()
    return {"tmp": tmp_path, "coord": coord, "revoked": revoked}


def test_mint_ttl_and_expires_at(env):
    # --ttl：payload exp = iat + ttl 秒
    r = bs.mint("alpha", ttl=120, now=NOW)
    assert r["iat"] == NOW and r["exp"] == NOW + 120
    payload = bs.verify(r["token"], now=NOW + 60)
    assert payload["exp"] == NOW + 120
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(r["token"], now=NOW + 121)
    assert ei.value.reason == "expired"

    # --expires-at：ISO8601 → payload exp unix 秒
    exp_iso = "2027-02-01T00:00:00+08:00"
    exp_ts = int(datetime.datetime.fromisoformat(exp_iso).timestamp())
    r2 = bs.mint("alpha", expires_at=exp_iso, now=NOW)
    assert r2["exp"] == exp_ts
    assert bs.verify(r2["token"], now=NOW + 1)["exp"] == exp_ts
    # Z 结尾也接受
    r3 = bs.mint("alpha", expires_at="2027-02-01T00:00:00Z", now=NOW)
    assert r3["exp"] == int(datetime.datetime.fromisoformat("2027-02-01T00:00:00+00:00").timestamp())

    # 不带新参数 → 旧默认 7 天
    r4 = bs.mint("alpha", now=NOW)
    assert r4["exp"] - r4["iat"] == 10080 * 60


def test_mint_bad_ttl_and_expires_at_rejected(env):
    for kw in (
        {"ttl": 0}, {"ttl": -1}, {"ttl": 43200 * 60 + 1}, {"ttl": 1.5}, {"ttl": True},
        {"ttl": 60, "expires_at": "2027-02-01T00:00:00+08:00"},
        {"expires_at": "not-a-date"}, {"expires_at": ""},
        {"expires_at": "2026-01-01T00:00:00+08:00"},  # 早于 now
        {"expires_at": "2027-03-01T00:00:00+08:00", "now": NOW},  # 超 30 天
    ):
        kw = dict(kw)
        now = kw.pop("now", NOW)
        with pytest.raises(bs.BusinessShareError) as ei:
            bs.mint("alpha", now=now, **kw)
        assert ei.value.reason == "bad_ttl", kw


def test_cli_ttl_expires_at_and_revoke_list(env, capsys):
    rc = bs.main(["mint", "--series", "alpha", "--ttl", "90", "--json"])
    assert rc == 0
    minted = json.loads(capsys.readouterr().out)
    assert minted["exp"] - minted["iat"] == 90

    # CLI：--ttl 与 --minutes 互斥；非法 ttl 非零
    assert bs.main(["mint", "--series", "alpha", "--minutes", "10", "--ttl", "90"]) != 0
    capsys.readouterr()
    assert bs.main(["mint", "--series", "alpha", "--ttl", "0"]) != 0
    capsys.readouterr()

    # CLI：--expires-at（相对当前时间 1 小时后）
    future = (datetime.datetime.now().astimezone() + datetime.timedelta(hours=1))
    future = future.replace(microsecond=0).isoformat()
    rc = bs.main(["mint", "--series", "alpha", "--expires-at", future, "--json"])
    assert rc == 0
    m2 = json.loads(capsys.readouterr().out)
    assert abs(m2["exp"] - int(datetime.datetime.fromisoformat(future).timestamp())) <= 1

    # revoke --jti --reason 写入吊销清单，且重复吊销幂等
    rc = bs.main(["revoke", "--jti", minted["jti"], "--reason", "员工离职", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["reason"] == "员工离职"
    rc = bs.main(["revoke", "--jti", minted["jti"], "--reason", "再次吊销", "--json"])
    assert rc == 0
    capsys.readouterr()

    data = json.loads(env["revoked"].read_text(encoding="utf-8"))
    assert list(data.keys()) == ["revoked"]
    assert len(data["revoked"]) == 1
    assert data["revoked"][0]["jti"] == minted["jti"]
    assert data["revoked"][0]["reason"] == "员工离职"
    assert data["revoked"][0]["revoked_at"]

    # list --json 可读，包含吊销清单
    rc = bs.main(["list", "--json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["schema"] == "hiveteam.business-shares/v1"
    assert len(listed["revoked"]) == 1 and listed["revoked"][0]["jti"] == minted["jti"]

    # verify 看到吊销
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(minted["token"], now=minted["iat"] + 10)
    assert ei.value.reason == "revoked"


def test_api_403_expired_revoked_and_old_token_ok(env):
    # 过期 token（now 早于真实当前时间 1 小时，ttl=10s）
    old_now = time.time() - 3700
    r_exp = bs.mint("alpha", ttl=10, now=old_now)
    # 吊销 token（走 CLI revoke --jti）
    r_rev = bs.mint("alpha", minutes=30)
    assert bs.main(["revoke", "--jti", r_rev["jti"], "--reason", "离职"]) == 0
    # 旧 token（不带新参数）
    r_ok = bs.mint("alpha", minutes=30)

    srv, thread = _serve([_card()], env["coord"])
    try:
        for path, want_status, want_error in (
            (f"/api/business?series=alpha&share={r_exp['token']}", 403, "share_expired"),
            (f"/api/business?series=alpha&share={r_rev['token']}", 403, "share_revoked"),
            (f"/api/business/card?series=alpha&id=T-1401&share={r_rev['token']}", 403, "share_revoked"),
            (f"/api/business/health?series=alpha&share={r_rev['token']}", 403, "share_revoked"),
            (f"/api/business?series=alpha&share={r_ok['token']}", 200, ""),
        ):
            status, body = _get(srv, path)
            assert status == want_status, (path, status, body[:200])
            if want_error:
                assert json.loads(body) == {"error": want_error}
    finally:
        _stop(srv, thread)


def test_legacy_token_without_exp_still_valid(env):
    payload = {
        "kid": "bs1", "role": "reader", "series": "alpha",
        "iat": NOW, "jti": "bs_legacy_noexp", "label": "",
    }
    token = _forge(payload)
    out = bs.verify(token, now=NOW + 10 * 365 * 86400, audit=False)
    assert out["jti"] == "bs_legacy_noexp" and "exp" not in out