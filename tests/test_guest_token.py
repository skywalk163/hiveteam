# -*- coding: utf-8 -*-
"""T-0898 验收：一次性只读访客令牌。

判据的重点不是「能签能验」，而是「错了会不会放行」：
伪造签名、换角色、塞第二张卡、过期一秒、没有密钥——每一条都必须拒绝。

跑法：python -m pytest -q tests/test_guest_token.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "guest_token.py"

SECRET = b"unit-test-secret-0123456789abcdef"


def load_module():
    spec = importlib.util.spec_from_file_location("guest_token_under_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


gt = load_module()


@pytest.fixture()
def no_ambient_secret(monkeypatch, tmp_path):
    """把环境与 HOME 下的密钥都摘掉，验证「没有密钥就报错」而不是兜底。"""
    monkeypatch.delenv(gt.SECRET_ENV, raising=False)
    monkeypatch.setattr(gt, "SECRET_PATH", tmp_path / "guest_secret")
    return tmp_path


def resign(payload: dict, secret: bytes = SECRET) -> str:
    """按真实格式重签一个被改过的 payload，用来模拟「有密钥的坏人」。"""
    body = gt._b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode())
    return gt.PREFIX + body + "." + gt._sign(secret, body)


def test_mint_verify_roundtrip():
    token = gt.mint("T-0888", 60, secret=SECRET)
    payload = gt.verify(token, secret=SECRET)
    assert payload["tid"] == "T-0888"
    assert payload["scope"] == ["T-0888"]
    assert payload["role"] == "reader"
    assert payload["kid"] == "hk1"
    assert payload["exp"] - payload["iat"] == 3600


def test_token_shape_and_prefix():
    token = gt.mint("T-0888", 1, secret=SECRET)
    assert token.startswith("hk_")
    body, dot, sig = token[3:].partition(".")
    assert dot and body and sig
    assert "." not in sig


def test_tampered_payload_is_rejected():
    token = gt.mint("T-0888", 60, secret=SECRET)
    body, _, sig = token[3:].partition(".")
    payload = json.loads(gt._b64d(body))
    payload["tid"] = "T-0001"
    payload["scope"] = ["T-0001"]
    forged = gt.PREFIX + gt._b64e(json.dumps(payload).encode()) + "." + sig
    with pytest.raises(gt.GuestTokenError):
        gt.verify(forged, secret=SECRET)


def test_tampered_signature_is_rejected():
    token = gt.mint("T-0888", 60, secret=SECRET)
    body, _, sig = token[3:].partition(".")
    bad = "A" * len(sig)
    with pytest.raises(gt.GuestTokenError):
        gt.verify(gt.PREFIX + body + "." + bad, secret=SECRET)


def test_expired_by_one_second_is_rejected():
    now = time.time()
    token = gt.mint("T-0888", 1, secret=SECRET, now=now)
    payload = gt.verify(token, secret=SECRET, now=now + 59)
    assert payload["exp"] - int(now) == 60
    with pytest.raises(gt.GuestTokenError):
        gt.verify(token, secret=SECRET, now=now + 61)


def test_role_cannot_be_escalated():
    now = int(time.time())
    forged = resign({
        "kid": "hk1", "role": "writer", "tid": "T-0888", "scope": ["T-0888"],
        "iat": now, "exp": now + 600, "nonce": "x",
    })
    with pytest.raises(gt.GuestTokenError) as ei:
        gt.verify(forged, secret=SECRET)
    assert "reader" in str(ei.value)


def test_scope_must_be_exactly_one_card():
    now = int(time.time())
    forged = resign({
        "kid": "hk1", "role": "reader", "tid": "T-0888",
        "scope": ["T-0888", "T-0889"], "iat": now, "exp": now + 600, "nonce": "x",
    })
    with pytest.raises(gt.GuestTokenError):
        gt.verify(forged, secret=SECRET)


def test_scope_must_match_tid():
    now = int(time.time())
    forged = resign({
        "kid": "hk1", "role": "reader", "tid": "T-0888",
        "scope": ["T-0889"], "iat": now, "exp": now + 600, "nonce": "x",
    })
    with pytest.raises(gt.GuestTokenError):
        gt.verify(forged, secret=SECRET)


def test_ttl_over_24h_is_rejected():
    now = int(time.time())
    forged = resign({
        "kid": "hk1", "role": "reader", "tid": "T-0888", "scope": ["T-0888"],
        "iat": now, "exp": now + 25 * 3600, "nonce": "x",
    })
    with pytest.raises(gt.GuestTokenError):
        gt.verify(forged, secret=SECRET)


def test_future_iat_is_rejected():
    now = int(time.time())
    forged = resign({
        "kid": "hk1", "role": "reader", "tid": "T-0888", "scope": ["T-0888"],
        "iat": now + 300, "exp": now + 900, "nonce": "x",
    })
    with pytest.raises(gt.GuestTokenError):
        gt.verify(forged, secret=SECRET)


@pytest.mark.parametrize("minutes", [0, -1, 1441, 100000])
def test_mint_refuses_out_of_range_minutes(minutes):
    with pytest.raises(gt.GuestTokenError):
        gt.mint("T-0888", minutes, secret=SECRET)


def test_mint_refuses_bad_tid():
    for bad in ("", "T-", "T-x88", "0888", "T-08888x"):
        with pytest.raises(gt.GuestTokenError):
            gt.mint(bad, 60, secret=SECRET)


def test_no_secret_is_a_hard_error(no_ambient_secret):
    with pytest.raises(gt.GuestTokenError) as ei:
        gt.mint("T-0888", 60)
    assert "密钥" in str(ei.value)


def test_short_secret_is_refused(monkeypatch):
    monkeypatch.setenv(gt.SECRET_ENV, "short")
    with pytest.raises(gt.GuestTokenError):
        gt.mint("T-0888", 60)


def test_init_secret_writes_private_file(tmp_path):
    path = tmp_path / "guest_secret"
    gt.init_secret(path)
    data = path.read_bytes()
    assert len(data) >= 32
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600
    with pytest.raises(gt.GuestTokenError):
        gt.init_secret(path)  # 已存在不覆盖


def test_verify_is_read_only(tmp_path, monkeypatch):
    """verify 不许写任何文件：在空目录里跑，跑完还是空的。"""
    monkeypatch.chdir(tmp_path)
    token = gt.mint("T-0888", 60, secret=SECRET)
    gt.verify(token, secret=SECRET)
    assert list(tmp_path.iterdir()) == []


def test_cli_mint_and_verify(monkeypatch, capsys):
    monkeypatch.setenv(gt.SECRET_ENV, SECRET.decode())
    assert gt.main(["mint", "--tid", "T-0888", "--minutes", "30"]) == 0
    out = capsys.readouterr().out
    token = out.strip().splitlines()[0]
    assert token.startswith("hk_")
    assert "接入链接" in out
    assert gt.main(["verify", token]) == 0
    assert "通过" in capsys.readouterr().out


def test_cli_rejects_garbage(monkeypatch, capsys):
    monkeypatch.setenv(gt.SECRET_ENV, SECRET.decode())
    assert gt.main(["verify", "not-a-token"]) == 2
    assert "拒绝" in capsys.readouterr().err