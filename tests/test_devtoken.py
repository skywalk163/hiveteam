# -*- coding: utf-8 -*-
"""T-0809 验收：开发期令牌（一 host 一 token + allowlist + 按 agent 吊销）。

覆盖完成标准：
  * 同机 3 agent 共用 host token：审计三行 token_id 相同、pubkey/agent 不同；
  * allowlist 外 403；A 机 token 到 B 机 403；
  * `revoke --agent` 后该 agent 401、同机其余继续可用；`revoke --token` 整机断、别的机器不受影响；
  * 过期 401；dev token 打生产 403；
  * `card:approve` 结构上不可签发；
  * 注册表 / 审计 / 会话文件里搜不到明文。

跑法：python3 -m pytest -q tests/test_devtoken.py
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import devtoken as dt  # noqa: E402


def pubkey(name):
    return hashlib.sha256(name.encode()).hexdigest()


@pytest.fixture()
def store(tmp_path):
    return dt.Store(tmp_path / "tokens")


def test_issue_returns_plaintext_once_and_registry_only_hash(store):
    token, row = dt.issue(store, host="mac-01", agents=["mac-trae", "trae-mac"])
    assert token.startswith("hvt.")
    text = store.registry.read_text(encoding="utf-8")
    assert token not in text, "注册表不能有明文"
    assert row["token_sha256"] in text
    saved = json.loads(text.strip())
    assert saved["token_id"] == row["token_id"]
    assert saved["agents"] == ["mac-trae", "trae-mac"]
    assert saved["host_id"] == "mac-01"


def test_card_approve_cannot_be_issued(store):
    with pytest.raises(ValueError):
        dt.issue(store, host="mac-01", agents=["a"], scopes=["card:read", "card:approve"])
    assert not store.registry.exists(), "被拒绝的签发不应留下半条记录"


def test_bind_three_agents_same_token_distinct_audit(store):
    token, row = dt.issue(store, host="mac-01", agents=["mac-trae", "trae-mac", "doubao-mac"])
    for name in ("mac-trae", "trae-mac", "doubao-mac"):
        code, payload = dt.verify(store, token=token, agent=name,
                                  pubkey=pubkey(name), host="mac-01", bind=True)
        assert code == 200
        assert payload["session_id"].startswith("sess_")

    audit = [json.loads(line) for line in store.audit.read_text().splitlines()]
    binds = [item for item in audit if item["action"] == "bind"]
    assert len(binds) == 3
    assert len({item["token_id"] for item in binds}) == 1
    assert len({item["pubkey"] for item in binds}) == 3
    assert len({item["agent"] for item in binds}) == 3
    assert token not in store.audit.read_text()


def test_allowlist_miss_is_403(store):
    token, _ = dt.issue(store, host="mac-01", agents=["mac-trae"])
    code, payload = dt.verify(store, token=token, agent="stranger", pubkey=pubkey("x"),
                              host="mac-01")
    assert code == 403 and payload["reason"] == "agent_not_allowed"


def test_wrong_host_is_403(store):
    token, _ = dt.issue(store, host="mac-01", agents=["mac-trae"])
    code, payload = dt.verify(store, token=token, agent="mac-trae",
                              pubkey=pubkey("mac-trae"), host="win-01")
    assert code == 403 and payload["reason"] == "wrong_host"


def test_dev_token_cannot_hit_prod(store):
    token, _ = dt.issue(store, host="mac-01", agents=["mac-trae"], env="dev")
    code, payload = dt.verify(store, token=token, agent="mac-trae",
                              pubkey=pubkey("mac-trae"), host="mac-01", env="prod")
    assert code == 403 and payload["reason"] == "env_mismatch"
    assert "key" not in json.dumps(payload).lower()


def test_scope_not_granted_is_403(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"], scopes=["card:read"])
    code, payload = dt.verify(store, token=token, agent="a", pubkey=pubkey("a"),
                              host="mac-01", scope="card:claim")
    assert code == 403 and payload["reason"] == "scope_denied"


def test_revoke_agent_only_hits_that_agent(store):
    token, row = dt.issue(store, host="mac-01", agents=["mac-trae", "trae-mac"])
    result = dt.revoke(store, token_id=row["token_id"], agent="mac-trae")
    assert result["revoked_agent"] == "mac-trae"
    assert result["token_still_valid_for"] == ["trae-mac"]

    code, payload = dt.verify(store, token=token, agent="mac-trae",
                              pubkey=pubkey("mac-trae"), host="mac-01")
    assert code == 401 and payload["reason"] == "agent_revoked"
    code, _ = dt.verify(store, token=token, agent="trae-mac",
                        pubkey=pubkey("trae-mac"), host="mac-01")
    assert code == 200, "同机其余 agent 不受影响"
    assert token not in store.registry.read_text(), "不需要重发 host token"


def test_revoke_token_kills_host_only(store):
    token, row = dt.issue(store, host="mac-01", agents=["mac-trae"])
    other, other_row = dt.issue(store, host="win-01", agents=["doubao-win"])
    dt.revoke(store, token_id=row["token_id"])
    code, payload = dt.verify(store, token=token, agent="mac-trae",
                              pubkey=pubkey("mac-trae"), host="mac-01")
    assert code == 401 and payload["reason"] == "revoked"
    code, _ = dt.verify(store, token=other, agent="doubao-win",
                        pubkey=pubkey("doubao-win"), host="win-01")
    assert code == 200, "其他机器不受影响"


def test_expired_token_is_401(store):
    token, row = dt.issue(store, host="mac-01", agents=["a"], ttl="1s")
    rows = store.rows()
    for item in rows:
        if item["token_id"] == row["token_id"]:
            item["expires_at"] = dt.iso(dt.utcnow() - timedelta(seconds=1))
    store.save(rows)
    code, payload = dt.verify(store, token=token, agent="a", pubkey=pubkey("a"),
                              host="mac-01")
    assert code == 401 and payload["reason"] == "expired"


def test_renew_extends_and_revoked_cannot_renew(store):
    token, row = dt.issue(store, host="mac-01", agents=["a"], ttl="1h")
    before = row["expires_at"]
    result = dt.renew(store, token_id=row["token_id"], ttl="12h")
    assert result["expires_at"] > before
    dt.revoke(store, token_id=row["token_id"])
    with pytest.raises(ValueError):
        dt.renew(store, token_id=row["token_id"])


def test_from_hive_registry_groups_by_host(tmp_path):
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "mac-trae.json").write_text(json.dumps({"id": "mac-trae", "host": "mac-01"}))
    (agents / "trae-mac.json").write_text(json.dumps({"id": "trae-mac", "host": "mac-01"}))
    (agents / "doubao-win.json").write_text(json.dumps({"id": "doubao-win", "host": "win-01"}))
    groups = dt.from_hive_registry(agents)
    assert groups["mac-01"] == ["mac-trae", "trae-mac"]
    assert groups["win-01"] == ["doubao-win"]


def test_list_never_shows_plaintext(store):
    token, row = dt.issue(store, host="mac-01", agents=["a"])
    listed = json.dumps(dt.list_tokens(store), ensure_ascii=False)
    assert row["token_id"] in listed
    assert token not in listed
    assert "token_sha256" not in listed, "列 token 不需要回哈希"


def test_plaintext_absent_from_all_files(store):
    token, _ = dt.issue(store, host="mac-01", agents=["a"])
    dt.verify(store, token=token, agent="a", pubkey=pubkey("a"), host="mac-01", bind=True)
    for path in (store.registry, store.audit, store.sessions):
        assert token not in path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# CLI：--token-out 与 bootstrap 脚本
# --------------------------------------------------------------------------
def _run(args, env_extra=None):
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "devtoken.py")] + args,
                          capture_output=True, text=True, env=env, timeout=30)


def test_cli_issue_token_out_does_not_echo(tmp_path):
    token_file = tmp_path / "mac-05.token"
    result = _run(["--dir", str(tmp_path / "tokens"), "issue", "--host", "mac-05",
                   "--agents", "a,b", "--token-out", str(token_file)])
    assert result.returncode == 0, result.stderr
    assert token_file.exists()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    plaintext = token_file.read_text()
    assert plaintext.startswith("hvt.")
    assert plaintext not in result.stdout and plaintext not in result.stderr
    assert "token_id" in result.stdout


def test_bootstrap_script_writes_600_without_echo(tmp_path):
    token_dir = tmp_path / "tokens"
    home = tmp_path / "home"
    env = {"DEVTOKEN_DIR": str(token_dir), "DEVTOKEN_HOME": str(home), "PYTHON": sys.executable}
    result = subprocess.run(
        ["sh", str(ROOT / "scripts" / "devtoken.sh"), "bootstrap",
         "--host", "mac-07", "--agents", "a,b"],
        capture_output=True, text=True, env={**os.environ, **env}, timeout=30)
    assert result.returncode == 0, result.stderr
    token_file = home / "mac-07.token"
    assert token_file.exists()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    plaintext = token_file.read_text().strip()
    assert plaintext not in result.stdout and plaintext not in result.stderr
    assert (token_dir / "registry.jsonl").exists()
    assert plaintext not in (token_dir / "registry.jsonl").read_text()
