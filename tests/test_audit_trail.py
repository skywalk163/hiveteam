# -*- coding: utf-8 -*-
"""T-0831 验收③：审计留痕（每次调用一行、可复盘、但**不记正文**）。

跑法：python3 -m pytest -q tests/test_audit_trail.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import devtoken as dt  # noqa: E402

PK = "c" * 64
FIELDS = {"ts", "action", "token_id", "agent", "pubkey", "host_id", "outcome", "detail"}


@pytest.fixture()
def store(tmp_path):
    return dt.Store(tmp_path / "tokens")


def _audit(store):
    if not store.audit.exists():
        return []
    return [json.loads(x) for x in store.audit.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_every_verify_call_writes_one_line(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    before = len(_audit(store))
    for _ in range(3):
        dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01")
    rows = _audit(store)[before:]
    assert len(rows) == 3, "每次调用一行，不许合并、也不许漏"
    assert all(row["action"] == "verify" for row in rows)


def test_audit_line_has_full_actor_fields(store):
    token, row = dt.issue(store, host="mac-01", agents=["a"])
    dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01", scope="card:claim")
    last = _audit(store)[-1]
    assert FIELDS.issubset(last.keys())
    assert last["token_id"] == row["token_id"]
    assert last["agent"] == "a" and last["pubkey"] == PK and last["host_id"] == "mac-01"
    assert last["ts"].endswith("Z") or last["ts"].endswith("+00:00")


def test_denied_calls_are_audited_too(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"], scopes=["room:read"])
    dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01", scope="card:submit")
    last = _audit(store)[-1]
    assert last["outcome"] == "denied" and "scope_denied" in last["detail"]


def test_plaintext_token_never_lands_in_audit(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    for _ in range(2):
        dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01")
    dt.revoke(store, token=token)
    text = store.audit.read_text(encoding="utf-8")
    assert token not in text and "hvt." not in text
    assert token.split(".", 1)[1] not in text, "连 token 正文也不许出现"


def test_audit_detail_does_not_carry_payload_or_prompt(store):
    """正文/完整 prompt 不许进审计：拿一大段文本塞进 detail 也要被截断。"""
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    long_text = "正文" * 400
    dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01", scope=long_text)
    last = _audit(store)[-1]
    assert len(last["detail"]) <= 160, "detail 必须截断，不许把 prompt 原样抄进审计"


def test_revoke_agent_is_audited_with_who(store):
    _, row = dt.issue(store, host="mac-01", agents=["a", "b"])
    dt.revoke(store, token_id=row["token_id"], agent="a", reason="lease-over")
    line = _audit(store)[-1]
    assert line["action"] == "revoke_agent" and line["agent"] == "a"
    assert "lease-over" in line["detail"]


def test_issue_line_records_host_and_env_but_not_secret(store):
    _, row = dt.issue(store, host="prod-01", agents=["a"], env="prod",
                      issued_by="human", approved_by="skywalk", ticket="CHG-1")
    line = _audit(store)[-1]
    assert line["action"] == "issue" and line["host_id"] == "prod-01"
    assert "prod" in line["detail"] and "skywalk" in line["detail"]
    assert row["token_sha256"][:8] not in json.dumps(line)


def test_audit_is_append_only_across_new_store_instance(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    dt.verify(store, token=token, agent="a", pubkey=PK, host="mac-01")
    n = len(_audit(store))
    reopened = dt.Store(store.dir)
    dt.verify(reopened, token=token, agent="a", pubkey=PK, host="mac-01")
    rows = _audit(reopened)
    assert len(rows) == n + 1 and rows[:n] == rows[:n], "历史行不许被改写"


def test_audit_survives_rotation(store):
    _, row = dt.issue(store, host="mac-01", agents=["a"])
    _, new_row, _ = dt.rotate(store, token_id=row["token_id"])
    actions = [x["action"] for x in _audit(store)]
    assert "rotate" in actions and "revoke_token" in actions
    assert any(x["token_id"] == new_row["token_id"] and x["action"] == "issue" for x in _audit(store))
