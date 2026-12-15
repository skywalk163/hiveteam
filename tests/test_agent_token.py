# -*- coding: utf-8 -*-
"""hv_ 租约令牌：该拒的必须拒。

重点不是「能签能验」，而是：改一个字节、过期一秒、换个 kid、scope 越界、
吊销之后——每一条都要拒，而且拒的理由要说得出。另外吊销表坏行不能把整个表读废。

跑法：python -m pytest -q tests/test_agent_token.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "agent_token.py"
SECRET = b"unit-test-agent-secret-0123456789"
T0 = 1_700_000_000


def _load():
    spec = importlib.util.spec_from_file_location("agent_token_under_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_token_under_test"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


at = _load()


def _mint(**kw):
    kw.setdefault("agent", "doubao-win")
    kw.setdefault("repos", ["hiveteam"])
    return at.mint(secret=SECRET, now=T0, **kw)


def test_mint_and_verify_roundtrip():
    token = _mint(tids=["T-0905"], days=3)
    payload = at.verify(token, secret=SECRET, now=T0 + 60, revoked=set())
    assert payload["sub"] == "doubao-win"
    assert payload["repos"] == ["hiveteam"]
    assert payload["tids"] == ["T-0905"]
    assert payload["exp"] - payload["iat"] == 3 * 86400
    assert token.startswith("hv_")


def test_tampered_signature_rejected():
    token = _mint()
    body, _, sig = token[3:].partition(".")
    broken = "hv_" + body + "." + ("A" if sig[0] != "A" else "B") + sig[1:]
    with pytest.raises(at.AgentTokenError, match="签名"):
        at.verify(broken, secret=SECRET, now=T0)


def test_expired_one_second_is_rejected():
    token = _mint(days=1)
    at.verify(token, secret=SECRET, now=T0 + 86400, revoked=set())
    with pytest.raises(at.AgentTokenError, match="过期"):
        at.verify(token, secret=SECRET, now=T0 + 86401, revoked=set())


def test_unknown_kid_rejected():
    token = at.mint("doubao-win", ["hiveteam"], secret=SECRET, now=T0, kid="hv2")
    assert at.verify(token, secret=SECRET, now=T0, revoked=set())["kid"] == "hv2"
    with pytest.raises(at.AgentTokenError):
        at.mint("doubao-win", ["hiveteam"], secret=SECRET, now=T0, kid="hv9")


def test_bad_agent_and_empty_repos_refused():
    with pytest.raises(at.AgentTokenError, match="agent 名"):
        at.mint("Doubao Win", ["hiveteam"], secret=SECRET, now=T0)
    with pytest.raises(at.AgentTokenError, match="repos"):
        at.mint("doubao-win", [], secret=SECRET, now=T0)
    with pytest.raises(at.AgentTokenError, match="repo 名"):
        at.mint("doubao-win", ["hive/team"], secret=SECRET, now=T0)


def test_bad_tid_and_empty_tids_refused():
    with pytest.raises(at.AgentTokenError, match="tid"):
        at.mint("doubao-win", ["hiveteam"], ["0905"], secret=SECRET, now=T0)
    with pytest.raises(at.AgentTokenError, match="tids"):
        at.mint("doubao-win", ["hiveteam"], [], secret=SECRET, now=T0)


def test_ttl_over_limit_refused():
    with pytest.raises(at.AgentTokenError, match="days"):
        at.mint("doubao-win", ["hiveteam"], secret=SECRET, now=T0, days=31)
    with pytest.raises(at.AgentTokenError, match="days"):
        at.mint("doubao-win", ["hiveteam"], secret=SECRET, now=T0, days=0)


def test_scope_allows_is_narrow():
    payload = at.verify(_mint(tids=["T-0905"]), secret=SECRET, now=T0, revoked=set())
    assert at.allows(payload, "hiveteam", "T-0905")
    assert not at.allows(payload, "hiveteam", "T-0906")
    assert not at.allows(payload, "light", "T-0905")


def test_star_tid_allows_any_card_in_repo():
    payload = at.verify(_mint(), secret=SECRET, now=T0, revoked=set())
    assert at.allows(payload, "hiveteam", "T-0999")


def test_revoked_token_rejected(tmp_path):
    token = _mint()
    payload = at.verify(token, secret=SECRET, now=T0, revoked=set())
    at.revoke(payload["jti"], "泄露", path=tmp_path / "revoked.jsonl", now=T0)
    revoked, bad = at.load_revoked(tmp_path / "revoked.jsonl")
    assert bad == 0 and payload["jti"] in revoked
    with pytest.raises(at.AgentTokenError, match="吊销"):
        at.verify(token, secret=SECRET, now=T0, revoked=revoked)


def test_bad_lines_in_revoked_table_counted_not_fatal(tmp_path):
    path = tmp_path / "revoked.jsonl"
    path.write_text('{"jti":"aaaaaaaa"}\n{not json\n\n', encoding="utf-8")
    revoked, bad = at.load_revoked(path)
    assert revoked == {"aaaaaaaa"} and bad == 1


def test_missing_secret_is_an_error_not_a_default(monkeypatch, tmp_path):
    monkeypatch.delenv(at.SECRET_ENV, raising=False)
    monkeypatch.setattr(at, "SECRET_PATH", tmp_path / "nope")
    with pytest.raises(at.AgentTokenError, match="没有 agent 密钥"):
        at.load_secret()


def test_secret_from_env_must_not_be_weak(monkeypatch):
    monkeypatch.setenv(at.SECRET_ENV, "short")
    with pytest.raises(at.AgentTokenError, match="太短"):
        at.load_secret()


def test_revoke_requires_jti():
    with pytest.raises(at.AgentTokenError, match="jti"):
        at.revoke("short")


def test_payload_is_canonical_json():
    """同一组参数签两次，只有 jti 不同：载荷字段顺序固定，便于人肉比对。"""
    a = _mint()
    b = _mint()
    body_a = json.loads(at._b64d(a[3:].partition(".")[0]))
    body_b = json.loads(at._b64d(b[3:].partition(".")[0]))
    body_a.pop("jti")
    body_b.pop("jti")
    assert body_a == body_b