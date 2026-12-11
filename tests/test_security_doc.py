# -*- coding: utf-8 -*-
"""治理与声誉对外文档的「口径断言」（T-0772 / T-0779）。

不做全文比对，只钉住几条**最容易回退**的事实：
  * relay 不拦「成员加成员」这件事必须写在对外安全说明里；
  * NIP-50 不覆盖 30078 这件事必须写在协议文档里；
  * 9000 改不了 relay 成员表这件事必须写在担保 SOP 里；
  * 对外说明必须写清 non-goals 与回滚方式。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def _read(name: str) -> str:
    return (DOCS / name).read_text(encoding="utf-8")


def test_security_doc_records_member_can_add_member():
    text = _read("安全说明.md")
    assert "relay 不拦" in text
    assert "only owners/admins may change an active member's role" in text
    assert "2026-12-11" in text


def test_protocol_doc_uses_tag_first_and_explains_nip50_gap():
    text = _read("agent-comms-协议.md")
    assert "## 6. 检索（标签优先" in text
    assert "#t" in text and "tag-index" in text
    assert "只索引频道内容" in text


def test_guarantee_sop_states_9000_is_channel_scoped():
    text = _read("m0-担保注册SOP.md")
    assert "9000 改不了 relay 成员表" in text
    assert "--receipt" in text


def test_public_governance_doc_has_non_goals_and_rollback():
    text = _read("治理-对外说明.md")
    assert "T-of-N" in text
    for word in ("区块链", "代币", "闪电网络", "自报声誉"):
        assert word in text
    assert "## 7. 回滚方式" in text
    assert "10×clean" in text


def test_design_doc_keeps_non_goals():
    text = _read("董事会治理与链下声誉设计-v0.md")
    assert "non-goals" in text.lower() or "不做" in text
    assert "FROST" in text
    assert "dispatch_miss" in text


def test_measured_report_exists():
    text = _read("relay-能力实测-2026-12-11.md")
    assert "0.3.0" in text
    for fact in ("NIP-50", "30078", "9000"):
        assert fact in text
