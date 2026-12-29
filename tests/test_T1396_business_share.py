# -*- coding: utf-8 -*-
"""T-1396 验收：按组只读分享令牌（mint / verify / revoke / list / 审计）。

覆盖：
  * mint → verify 成功，payload 字段与签发一致；
  * 过期（now 注入）→ expired；
  * 改一个字节 / 换密钥 → bad_signature；
  * 伪造 role != reader（用真密钥签名）→ bad_role 拒绝；
  * revoke 后 verify → revoked；revoke 未知 jti 报错；
  * 无密钥 → no_secret 报错且不产生令牌 / 不写台账；
  * TTL 超 30 天 / 负数 / 0 / 非整数拒绝；
  * 审计文件成功与失败都写入；
  * list / CLI --json 结构；init-secret 0600 权限；ledger 环境变量 / 参数覆盖。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_share as bs  # noqa: E402

SECRET = "unit-test-secret-for-business-share-0123456789"
NOW = 1_800_000_000  # 固定基准时间（unix 秒）


@pytest.fixture
def env(tmp_path, monkeypatch):
    """隔离密钥 / 台账 / 审计到 tmp_path，避免碰真实 ~/.hive。"""
    secret_file = tmp_path / "secret"
    ledger = tmp_path / "shares.json"
    audit = tmp_path / "audit.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET", SECRET)
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_SECRET_FILE", raising=False)
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_LEDGER", str(ledger))
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_AUDIT", str(audit))
    return {"secret_file": secret_file, "ledger": ledger, "audit": audit}


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sign(secret: str, body: str) -> str:
    return _b64e(hmac.new(secret.encode(), body.encode("ascii"), hashlib.sha256).digest())


def _forge(payload: dict, secret: str = SECRET) -> str:
    body = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())
    return "bs_" + body + "." + _sign(secret, body)


def test_mint_verify_success(env):
    res = bs.mint("fde-v02", minutes=60, label="客户演示", now=NOW)
    assert res["series"] == "fde-v02"
    assert res["iat"] == NOW
    assert res["exp"] == NOW + 60 * 60
    assert res["token"].startswith("bs_")
    assert res["jti"].startswith("bs_")

    payload = bs.verify(res["token"], now=NOW + 10)
    assert payload["kid"] == "bs1"
    assert payload["role"] == "reader"
    assert payload["series"] == "fde-v02"
    assert payload["jti"] == res["jti"]
    assert payload["iat"] == NOW
    assert payload["exp"] == NOW + 3600
    assert payload["label"] == "客户演示"

    # 台账落盘：schema + 一条记录
    ledger = json.loads(env["ledger"].read_text(encoding="utf-8"))
    assert ledger["schema"] == "hiveteam.business-shares/v1"
    assert len(ledger["shares"]) == 1
    row = ledger["shares"][0]
    for key in ("jti", "series", "label", "iat", "exp", "revoked_at", "revoked_by"):
        assert key in row
    assert row["jti"] == res["jti"]
    assert row["revoked_at"] is None


def test_default_ttl_is_seven_days(env):
    res = bs.mint("demo", now=NOW)
    assert res["exp"] - res["iat"] == 10080 * 60


def test_expired(env):
    res = bs.mint("fde-v02", minutes=1, now=NOW)
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(res["token"], now=NOW + 61)
    assert ei.value.reason == "expired"


def test_tampered_byte_is_bad_signature(env):
    res = bs.mint("fde-v02", minutes=60, now=NOW)
    token = res["token"]
    idx = token.index(".") - 1
    flipped = "#" if token[idx] != "#" else "A"
    tampered = token[:idx] + flipped + token[idx + 1:]
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(tampered, now=NOW + 1)
    assert ei.value.reason == "bad_signature"


def test_wrong_secret_is_bad_signature(env):
    res = bs.mint("fde-v02", minutes=60, now=NOW)
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(res["token"], now=NOW + 1, secret="another-secret-with-enough-length-123456")
    assert ei.value.reason == "bad_signature"


def test_forged_role_rejected(env):
    payload = {
        "kid": "bs1", "role": "admin", "series": "fde-v02",
        "iat": NOW, "exp": NOW + 3600, "jti": "bs_forged", "label": "",
    }
    token = _forge(payload)
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(token, now=NOW + 1)
    assert ei.value.reason == "bad_role"


def test_bad_series_rejected_on_mint_and_verify(env):
    for bad in ("FDE", "a b", "-x", "", "x" * 40, "../etc"):
        with pytest.raises(bs.BusinessShareError) as ei:
            bs.mint(bad, now=NOW)
        assert ei.value.reason == "bad_series"

    payload = {
        "kid": "bs1", "role": "reader", "series": "Bad Series",
        "iat": NOW, "exp": NOW + 3600, "jti": "bs_bad_series", "label": "",
    }
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(_forge(payload), now=NOW + 1)
    assert ei.value.reason == "bad_series"


def test_revoke_then_verify_revoked(env):
    res = bs.mint("fde-v02", minutes=60, now=NOW)
    assert bs.verify(res["token"], now=NOW + 1)["jti"] == res["jti"]
    row = bs.revoke(res["jti"], by="ops@example")
    assert row["revoked_at"]
    assert row["revoked_by"] == "ops@example"
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify(res["token"], now=NOW + 2)
    assert ei.value.reason == "revoked"

    # 撤销不存在的 jti → 报错
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.revoke("bs_not_exist", by="ops")
    assert ei.value.reason == "not_found"


def test_no_secret_no_token(env, monkeypatch):
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_SECRET", raising=False)
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_SECRET_FILE", raising=False)
    monkeypatch.setattr(bs, "DEFAULT_SECRET_PATH", env["secret_file"])  # 也不存在
    with pytest.raises(bs.BusinessShareError) as ei:
        bs.mint("fde-v02", now=NOW)
    assert ei.value.reason == "no_secret"
    assert not env["ledger"].exists(), "无密钥时不得产生令牌或写台账"

    with pytest.raises(bs.BusinessShareError) as ei:
        bs.verify("bs_whatever.sig", now=NOW)
    assert ei.value.reason == "no_secret"


def test_secret_file_env(env, monkeypatch):
    monkeypatch.delenv("HIVE_BUSINESS_SHARE_SECRET", raising=False)
    sec = env["secret_file"]
    sec.write_text(SECRET + "\n", encoding="utf-8")
    monkeypatch.setenv("HIVE_BUSINESS_SHARE_SECRET_FILE", str(sec))
    monkeypatch.setattr(bs, "DEFAULT_SECRET_PATH", env["secret_file"].with_name("absent"))
    res = bs.mint("fde-v02", now=NOW)
    assert bs.verify(res["token"], now=NOW + 1)["series"] == "fde-v02"


def test_ttl_bounds_rejected(env):
    with pytest.raises(bs.BusinessShareError):
        bs.mint("fde-v02", minutes=43201, now=NOW)  # 超 30 天
    with pytest.raises(bs.BusinessShareError):
        bs.mint("fde-v02", minutes=0, now=NOW)
    with pytest.raises(bs.BusinessShareError):
        bs.mint("fde-v02", minutes=-5, now=NOW)
    with pytest.raises(bs.BusinessShareError):
        bs.mint("fde-v02", minutes=1.5, now=NOW)
    # 边界值合法
    res = bs.mint("fde-v02", minutes=43200, now=NOW)
    assert res["exp"] - res["iat"] == 43200 * 60
    assert not env["ledger"].exists() or len(json.loads(env["ledger"].read_text())["shares"]) == 1


def test_audit_success_and_failure(env):
    res = bs.mint("fde-v02", minutes=60, now=NOW)
    bs.verify(res["token"], now=NOW + 1)
    with pytest.raises(bs.BusinessShareError):
        bs.verify("not-a-valid-token", now=NOW + 2)

    lines = [json.loads(x) for x in env["audit"].read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 2
    for entry in lines:
        for key in ("at", "jti", "series", "ok", "reason"):
            assert key in entry
    ok_entry, bad_entry = lines
    assert ok_entry["ok"] is True
    assert ok_entry["jti"] == res["jti"]
    assert ok_entry["series"] == "fde-v02"
    assert bad_entry["ok"] is False
    assert bad_entry["reason"] == "bad_format"


def test_audit_can_be_disabled(env):
    res = bs.mint("fde-v02", minutes=60, now=NOW)
    bs.verify(res["token"], now=NOW + 1, audit=False)
    assert not env["audit"].exists()


def test_list_and_json_cli(env, tmp_path, capsys):
    r1 = bs.mint("fde-v02", minutes=60, label="甲", now=NOW)
    r2 = bs.mint("internal-light", minutes=120, now=NOW)
    bs.revoke(r1["jti"], by="tester")
    rows = bs.list_shares()
    assert [r["jti"] for r in rows] == [r1["jti"], r2["jti"]]

    # CLI: list --json 结构
    rc = bs.main(["list", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["schema"] == "hiveteam.business-shares/v1"
    assert len(out["shares"]) == 2
    assert out["shares"][0]["revoked_by"] == "tester"
    assert out["shares"][1]["revoked_at"] is None

    # CLI: mint --json → verify --json
    rc = bs.main(["mint", "--series", "fde-v02", "--minutes", "30", "--label", "客户", "--json"])
    assert rc == 0
    minted = json.loads(capsys.readouterr().out)
    assert set(minted) >= {"token", "jti", "series", "iat", "exp", "label"}

    rc = bs.main(["verify", minted["token"], "--json"])
    assert rc == 0
    verified = json.loads(capsys.readouterr().out)
    assert verified["ok"] is True
    assert verified["payload"]["series"] == "fde-v02"

    # CLI: verify 失败非零且给出 reason
    rc = bs.main(["verify", "not-a-valid-token"])
    assert rc != 0
    captured = capsys.readouterr()
    assert "bad_format" in captured.err

    # CLI: revoke 未知 jti 非零
    rc = bs.main(["revoke", "bs_missing"])
    assert rc != 0


def test_ledger_path_override(env, tmp_path):
    custom = tmp_path / "other-ledger.json"
    res = bs.mint("fde-v02", minutes=60, now=NOW, ledger_path=custom)
    assert custom.is_file()
    assert not env["ledger"].exists()
    assert [r["jti"] for r in bs.list_shares(ledger_path=custom)] == [res["jti"]]
    assert bs.verify(res["token"], now=NOW + 1, ledger_path=custom)["series"] == "fde-v02"


def test_init_secret_mode_and_no_overwrite(env, tmp_path):
    path = tmp_path / "sub" / "secret"
    out = bs.init_secret(path)
    assert out == path and path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(path.read_text().strip()) >= 32
    with pytest.raises(bs.BusinessShareError):
        bs.init_secret(path)  # 已存在不覆盖