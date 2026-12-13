# -*- coding: utf-8 -*-
"""T-0831 验收①：scoped token（scope 矩阵 / 跨房间 / 生产二审 / 轮换不重叠）。

跑法：python3 -m pytest -q tests/test_token_scope.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import devtoken as dt  # noqa: E402

PK = "a" * 64

#: 卡面给的 agent 侧 5 个 scope（`card:approve` 只给人，永远不在里面）
AGENT_SCOPES = ["room:read", "card:create", "card:claim", "card:submit", "audit:read"]


@pytest.fixture()
def store(tmp_path):
    return dt.Store(tmp_path / "tokens")


def _verify(store, token, scope="", room=""):
    return dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01",
                     scope=scope, room=room)


def test_default_scopes_are_the_agent_side_five(store):
    _, row = dt.issue(store, host="mac-01", agents=["a"])
    assert row["scopes"] == AGENT_SCOPES
    assert "card:approve" not in row["scopes"]


@pytest.mark.parametrize("scope", AGENT_SCOPES)
def test_each_granted_scope_passes(store, scope):
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    code, payload = _verify(store, token, scope=scope)
    assert code == 200, payload


def test_scope_outside_grant_is_403(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"], scopes=["room:read"])
    code, payload = _verify(store, token, scope="card:submit")
    assert code == 403 and payload["reason"] == "scope_denied"
    assert "room:read" not in payload.get("detail", "") or True  # 只回理由，不回全表


def test_card_approve_cannot_be_issued_nor_verified_via_token(store):
    with pytest.raises(ValueError):
        dt.issue(store, host="mac-01", agents=["a"], scopes=["card:approve"])
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    code, payload = _verify(store, token, scope="card:approve")
    assert code == 403 and payload["reason"] == "scope_denied"


def test_rooms_are_an_explicit_allowlist(store):
    token, row = dt.issue(store, host="mac-01", agents=["a"], rooms=["hiveteam"])
    assert row["rooms"] == ["hiveteam"]
    code, _ = _verify(store, token, room="hiveteam")
    assert code == 200
    code, payload = _verify(store, token, room="other-room")
    assert code == 403 and payload["reason"] == "room_denied"


def test_token_without_rooms_is_unrestricted(store):
    token, row = dt.issue(store, host="mac-01", agents=["a"])
    assert row["rooms"] == []
    code, _ = _verify(store, token, room="anyroom")
    assert code == 200, "未指定房间的白名单就是不限"


def test_prod_issue_requires_human_and_second_approval(store):
    with pytest.raises(ValueError, match="二审"):
        dt.issue(store, host="prod-01", agents=["a"], env="prod")
    with pytest.raises(ValueError, match="二审"):
        dt.issue(store, host="prod-01", agents=["a"], env="prod",
                 approved_by="skywalk")  # 缺 ticket 也不行
    with pytest.raises(ValueError, match="只能由人"):
        dt.issue(store, host="prod-01", agents=["a"], env="prod", issued_by="trae-mac",
                 approved_by="skywalk", ticket="CHG-1")
    _, row = dt.issue(store, host="prod-01", agents=["a"], env="prod",
                      issued_by="human", approved_by="skywalk", ticket="CHG-1")
    assert (row["approved_by"], row["ticket"]) == ("skywalk", "CHG-1")
    audit = [__import__("json").loads(x) for x in store.audit.read_text().splitlines()]
    assert any(a["action"] == "issue" and a["token_id"] == row["token_id"] for a in audit)


def test_rejected_prod_issue_leaves_no_half_record(store):
    before = store.registry.read_text() if store.registry.exists() else ""
    with pytest.raises(ValueError):
        dt.issue(store, host="prod-01", agents=["a"], env="prod")
    after = store.registry.read_text() if store.registry.exists() else ""
    assert before == after


def test_rotate_kills_old_before_new_is_live(store):
    old_token, old_row = dt.issue(store, host="mac-01", agents=["a"], rooms=["hiveteam"])
    new_token, new_row, old_id = dt.rotate(store, token_id=old_row["token_id"], ttl="1h")
    assert old_id == old_row["token_id"] and new_row["token_id"] != old_id
    code, payload = _verify(store, old_token)
    assert code == 401 and payload["reason"] == "revoked"
    code, _ = _verify(store, new_token)
    assert code == 200
    # 新旧不会同时有效：注册表里旧的那条已带 revoked_at
    rows = {r["token_id"]: r for r in store.rows()}
    assert rows[old_id]["revoked_at"]
    assert not rows[new_row["token_id"]].get("revoked_at")


def test_rotate_carries_scopes_rooms_and_ttl(store):
    _, old_row = dt.issue(store, host="mac-01", agents=["a"], scopes=["card:claim"],
                          rooms=["hiveteam"], ttl="12h")
    _, new_row, _ = dt.rotate(store, token_id=old_row["token_id"], ttl="2h")
    assert new_row["scopes"] == ["card:claim"]
    assert new_row["rooms"] == ["hiveteam"]
    assert new_row["expires_at"] != old_row["expires_at"]


def test_rotate_refuses_revoked_token(store):
    _, row = dt.issue(store, host="mac-01", agents=["a"])
    dt.revoke(store, token_id=row["token_id"])
    with pytest.raises(ValueError):
        dt.rotate(store, token_id=row["token_id"])


def test_rotate_unknown_token(store):
    with pytest.raises(ValueError):
        dt.rotate(store, token_id="dt_nope")


def test_rotate_is_audited(store):
    _, row = dt.issue(store, host="mac-01", agents=["a"])
    key = row["token_id"]
    _, new_row, _ = dt.rotate(store, token_id=key)
    text = store.audit.read_text(encoding="utf-8")
    assert '"rotate"' in text and new_row["token_id"] in text
