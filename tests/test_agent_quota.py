# -*- coding: utf-8 -*-
"""演示期配额：闸门真的会落吗。

数字来自 docs/Agent互通-拓扑与密钥.md §4：同 agent 最小间隔 120s、连发 10 次后冷却
1800s、全站每日 500 次。重点验「该拒的拒、拒了不记账、重启不清零、坏档不炸」。

跑法：python -m pytest -q tests/test_agent_quota.py
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod          # dataclass 解析注解要能按模块名找到它
    spec.loader.exec_module(mod)
    return mod


aq = _load(ROOT / "scripts" / "agent_quota.py", "aq_under_test")
T0 = 1_700_000_000.0


def _quota(tmp_path, **policy):
    return aq.Quota(tmp_path / "q.json", aq.Policy(**policy))


def test_first_write_passes_and_second_is_interval_blocked(tmp_path):
    q = _quota(tmp_path)
    assert q.take("a1", now=T0).ok
    denied = q.take("a1", now=T0 + 30)
    assert not denied.ok and denied.reason == "interval"
    assert 85 <= denied.retry_after <= 91, denied.retry_after
    assert denied.next_at.endswith("Z")


def test_blocked_attempt_does_not_consume_quota(tmp_path):
    q = _quota(tmp_path)
    q.take("a1", now=T0)
    q.take("a1", now=T0 + 1)          # 被拒
    ok = q.take("a1", now=T0 + 121)   # 间距够了就该放
    assert ok.ok
    assert ok.burst_left == 8


def test_burst_then_cooldown_then_reset(tmp_path):
    q = _quota(tmp_path, min_interval=1, burst=10, cooldown=1800)
    for i in range(10):
        assert q.take("a1", now=T0 + i).ok, i        # 第 10 次用完即刻进冷却
    blocked = q.take("a1", now=T0 + 20)
    assert not blocked.ok and blocked.reason == "cooldown"
    assert blocked.retry_after > 1700
    assert q.take("a1", now=T0 + 1900).ok            # 冷却到点，重新从 0 数
    assert q.take("a1", now=T0 + 1901).burst_left == 8


def test_state_survives_new_instance(tmp_path):
    q = _quota(tmp_path)
    q.take("a1", now=T0)
    again = _quota(tmp_path)           # 模拟容器重启
    assert again.take("a1", now=T0 + 5).reason == "interval"


def test_agents_have_separate_buckets(tmp_path):
    q = _quota(tmp_path)
    q.take("a1", now=T0)
    assert q.take("a2", now=T0).ok


def test_daily_cap_applies_globally(tmp_path):
    q = _quota(tmp_path, min_interval=1, burst=1000, daily_cap=2)
    assert q.take("a1", now=T0).ok
    assert q.take("a2", now=T0).ok
    denied = q.take("a3", now=T0)
    assert not denied.ok and denied.reason == "daily"
    assert q.take("a3", now=T0 + 86400).ok   # 换自然日恢复


def test_corrupt_state_is_backed_up_not_fatal(tmp_path):
    store = tmp_path / "q.json"
    store.write_text("{not json", encoding="utf-8")
    q = aq.Quota(store)
    assert q.take("a1", now=T0).ok
    assert store.with_suffix(".json.corrupt").exists()
    assert json.loads(store.read_text(encoding="utf-8"))["agents"]["a1"]["burst_used"] == 1


def test_empty_agent_is_rejected(tmp_path):
    q = _quota(tmp_path)
    with pytest.raises(ValueError):
        q.take("   ")


def test_bad_policy_refused():
    with pytest.raises(ValueError):
        aq.Policy(min_interval=0)
    with pytest.raises(ValueError):
        aq.Policy(burst=-1)


def test_peek_does_not_consume(tmp_path):
    q = _quota(tmp_path)
    q.peek("a1", now=T0)
    q.peek("a1", now=T0)
    assert q.take("a1", now=T0).ok
    assert q.take("a1", now=T0 + 500).burst_left == 8