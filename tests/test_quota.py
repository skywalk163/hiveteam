# -*- coding: utf-8 -*-
"""T-0831 验收②：配额（按 pubkey 计、假时钟推进窗口、被拒不丢事件也不半写）。

跑法：python3 -m pytest -q tests/test_quota.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import devtoken as dt  # noqa: E402

PK_A = "a" * 64
PK_B = "b" * 64


class FakeClock:
    """可推进的假钟：整份测试不 sleep 一秒。"""

    def __init__(self):
        self.now = dt.datetime(2026, 12, 13, 9, 0, 0, tzinfo=dt.timezone.utc)

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture(autouse=True)
def clock():
    fake = FakeClock()
    dt.set_clock(fake)
    yield fake
    dt.set_clock(None)


@pytest.fixture()
def ledger(tmp_path):
    return dt.QuotaLedger(dt.Store(tmp_path / "tokens"), max_leases=2,
                          writes_per_min=3, max_payload=512)


def _rows(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_lease_denied_at_cap_and_no_row_written(ledger):
    assert ledger.lease(PK_A, "hiveteam", "L1")["ok"] is True
    assert ledger.lease(PK_A, "hiveteam", "L2")["ok"] is True
    denied = ledger.lease(PK_A, "hiveteam", "L3")
    assert denied["ok"] is False
    assert denied["code"] == "E_QUOTA_EXCEEDED" and denied["limit"] == "max_leases"
    assert denied["used"] == denied["cap"] == 2
    assert len(_rows(ledger.leases)) == 2, "被拒的领卡不能留下半条租约"


def test_lease_idempotent_for_same_lease(ledger):
    ledger.lease(PK_A, "hiveteam", "L1")
    again = ledger.lease(PK_A, "hiveteam", "L1")
    assert again["ok"] is True and again.get("idempotent") is True
    assert len(_rows(ledger.leases)) == 1


def test_quota_is_per_pubkey_not_per_token(ledger):
    """同一条 token 上的两个 agent，各自有自己的额度。"""
    ledger.lease(PK_A, "hiveteam", "L1")
    ledger.lease(PK_A, "hiveteam", "L2")
    assert ledger.lease(PK_A, "hiveteam", "L3")["ok"] is False
    assert ledger.lease(PK_B, "hiveteam", "L4")["ok"] is True, "换 pubkey 必须另有额度"


def test_release_frees_a_slot(ledger):
    ledger.lease(PK_A, "hiveteam", "L1")
    ledger.lease(PK_A, "hiveteam", "L2")
    ledger.release("L1")
    assert ledger.lease(PK_A, "hiveteam", "L3")["ok"] is True
    assert len(_rows(ledger.leases)) == 3  # 台账只追加，逻辑上 L1 已 released


def test_release_unknown_lease_is_a_noop(ledger):
    assert ledger.release("nope")["released"] is False


def test_write_window_uses_injected_clock(ledger, clock):
    for _ in range(3):
        assert ledger.record_write(PK_A, "hiveteam", "card_claim", 10)["ok"] is True
    over = ledger.record_write(PK_A, "hiveteam", "card_claim", 10)
    assert over["ok"] is False and over["limit"] == "writes_per_min"
    assert 1 <= over["retry_after_s"] <= 60
    clock.tick(61)
    assert ledger.record_write(PK_A, "hiveteam", "card_claim", 10)["ok"] is True


def test_denied_write_leaves_event_count_unchanged(ledger):
    for _ in range(3):
        ledger.record_write(PK_A, "hiveteam", "card_claim", 10)
    ledger.record_write(PK_A, "hiveteam", "card_claim", 10)
    assert len(_rows(ledger.events)) == 3, "被拒的写不能记成一条事件"


def test_retry_after_deny_still_single_event(ledger, clock):
    """触发配额 → 重试 → 窗口过去后只多一条：不丢事件、也不出现两条。"""
    for _ in range(3):
        ledger.record_write(PK_A, "hiveteam", "card_submit", 10)
    assert ledger.record_write(PK_A, "hiveteam", "card_submit", 10)["ok"] is False
    clock.tick(61)
    ok = ledger.record_write(PK_A, "hiveteam", "card_submit", 10)
    assert ok["ok"] is True
    assert len(_rows(ledger.events)) == 4
    rows = _rows(ledger.events)
    assert rows[-1]["tool"] == "card_submit" and rows[-1]["at"] == dt.iso(clock.now)


def test_payload_cap_checked_before_write(ledger):
    big = ledger.record_write(PK_A, "hiveteam", "card_submit", 513)
    assert big["ok"] is False and big["limit"] == "max_payload"
    assert _rows(ledger.events) == []
    assert ledger.record_write(PK_A, "hiveteam", "card_submit", 512)["ok"] is True


def test_write_window_is_per_room(ledger):
    for _ in range(3):
        ledger.record_write(PK_A, "room-1", "card_claim", 10)
    assert ledger.record_write(PK_A, "room-1", "card_claim", 10)["ok"] is False
    assert ledger.record_write(PK_A, "room-2", "card_claim", 10)["ok"] is True


def test_status_reports_usage(ledger, clock):
    ledger.lease(PK_A, "hiveteam", "L1")
    ledger.record_write(PK_A, "hiveteam", "card_claim", 10)
    status = ledger.status(PK_A)
    assert status["active_leases"] == 1 and status["lease_cap"] == 2
    assert status["writes_last_minute"] == 1 and status["write_cap_per_room"] == 3
    assert status["payload_cap"] == 512
    clock.tick(120)
    assert ledger.status(PK_A)["writes_last_minute"] == 0


def test_cli_quota_lease_returns_nonzero_when_denied(tmp_path):
    env = {"PATH": str(Path(sys.executable).parent) + ":" + "/usr/bin:/bin"}
    base = [sys.executable, str(ROOT / "scripts" / "devtoken.py"),
            "--dir", str(tmp_path / "tokens"), "quota"]
    args = ["lease", "--pubkey", PK_A, "--room", "hiveteam", "--max-leases", "1"]
    first = subprocess.run(base + args + ["--lease-id", "L1"], capture_output=True, text=True, env=env)
    assert first.returncode == 0, first.stderr
    second = subprocess.run(base + args + ["--lease-id", "L2"], capture_output=True, text=True, env=env)
    assert second.returncode == 1
    payload = json.loads(second.stdout)
    assert payload["code"] == "E_QUOTA_EXCEEDED" and payload["limit"] == "max_leases"
