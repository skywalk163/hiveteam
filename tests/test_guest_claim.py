# -*- coding: utf-8 -*-
"""领卡接线验收：一次性令牌真正用来领卡。

重点不是「能领」，而是「领错了会不会放行，领过会不会再放」：
签名被改、角色被换、过期一秒、同一枚用两次、没有密钥又不想承认——每条都要拒。
另外两条负向断言：凭证里不许出现明文令牌与绝对路径。

跑法：python -m pytest -q tests/test_guest_claim.py
"""

from __future__ import annotations

import base64
import importlib.util
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOKEN_PATH = ROOT / "scripts" / "guest_token.py"
CLAIM_PATH = ROOT / "cli" / "guest_claim.py"
SECRET = b"unit-test-secret-0123456789abcdef"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


gt = _load(TOKEN_PATH, "gt_for_claim_tests")
gc = _load(CLAIM_PATH, "gc_under_test")


def _token(tid="T-0999", minutes=60, now=None):
    return gt.mint(tid, minutes, secret=SECRET, now=now if now is not None else time.time())


def test_claim_ok_and_writes_receipt(tmp_path):
    token = _token()
    rec = gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    assert rec["tid"] == "T-0999"
    assert rec["verified"] is True
    assert rec["readonly"] is True
    assert rec["scope"] == ["T-0999"]
    assert (tmp_path / (rec["claim_id"] + ".json")).exists()
    used = (tmp_path / "used.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(used) == 1 and json.loads(used[0])["claim_id"] == rec["claim_id"]


def test_receipt_has_no_token_and_no_abs_path(tmp_path):
    token = _token()
    rec = gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    blob = json.dumps(rec, ensure_ascii=False)
    assert "hk_" not in blob
    assert str(tmp_path) not in blob
    # 指纹必须是对「验签通过的那份载荷」算的，不能是另一份拼出来的
    assert rec["payload_sha256"] == gc.fingerprint(gt.verify(token, secret=SECRET))
    assert len(rec["payload_sha256"]) == 64


def test_reuse_is_refused(tmp_path):
    token = _token()
    gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    with pytest.raises(gc.GuestClaimError) as ei:
        gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    assert ei.value.code == "E_GUEST_REUSED"
    assert ei.value.exit_code == gc.EXIT_GUEST


def test_expired_is_refused(tmp_path):
    past = time.time() - 7200
    token = _token(minutes=30, now=past)
    with pytest.raises(gc.GuestClaimError) as ei:
        gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    assert ei.value.code == "E_GUEST_EXPIRED"


def test_tampered_signature_is_refused(tmp_path):
    token = _token()
    body, _, sig = token[len("hk_"):].partition(".")
    forged = "hk_" + body + "." + ("A" * len(sig))
    with pytest.raises(gc.GuestClaimError) as ei:
        gc.claim(forged, store=tmp_path, offline=True, secret=SECRET)
    assert ei.value.code == "E_GUEST_SIGNATURE"


def test_writer_role_is_refused(tmp_path):
    payload = {"kid": "hk1", "role": "writer", "tid": "T-0999", "scope": ["T-0999"],
               "iat": int(time.time()), "exp": int(time.time()) + 600, "nonce": "deadbeef0001"}
    body = base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
    token = "hk_" + body + "." + gt._sign(SECRET, body)
    with pytest.raises(gc.GuestClaimError) as ei:
        gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    assert ei.value.code == "E_GUEST_ROLE"


def test_two_cards_in_scope_is_refused(tmp_path):
    payload = {"kid": "hk1", "role": "reader", "tid": "T-0999", "scope": ["T-0999", "T-0904"],
               "iat": int(time.time()), "exp": int(time.time()) + 600, "nonce": "deadbeef0002"}
    body = base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).decode().rstrip("=")
    token = "hk_" + body + "." + gt._sign(SECRET, body)
    with pytest.raises(gc.GuestClaimError) as ei:
        gc.claim(token, store=tmp_path, offline=True, secret=SECRET)
    assert ei.value.code == "E_GUEST_SCOPE"


def test_no_secret_refuses_unless_acknowledged(tmp_path, monkeypatch):
    token = _token()
    monkeypatch.setattr(gc, "_secret_or_none", lambda s: None)
    with pytest.raises(gc.GuestClaimError) as ei:
        gc.claim(token, store=tmp_path, offline=True)
    assert ei.value.code == "E_GUEST_NO_SECRET"

    rec = gc.claim(token, store=tmp_path, offline=True, accept_unverified=True)
    assert rec["verified"] is False


def test_offline_keeps_card_unknown(tmp_path):
    rec = gc.claim(_token(), store=tmp_path, offline=True, secret=SECRET)
    assert rec["card"] is None
    assert rec["source"]["api"] is None


def test_cli_prints_json_and_exit_codes(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(gt.SECRET_ENV, SECRET.decode())
    token = _token()
    rc = gc.main(["--token", token, "--store", str(tmp_path), "--offline", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["tid"] == "T-0999"

    rc2 = gc.main(["--token", token, "--store", str(tmp_path), "--offline", "--json"])
    assert rc2 == gc.EXIT_GUEST
    err = json.loads(capsys.readouterr().err)
    assert err["code"] == "E_GUEST_REUSED"