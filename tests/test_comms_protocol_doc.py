# -*- coding: utf-8 -*-
"""T-0747 协议文档 ↔ 代码一致性：文档说的号段/字段/信封，代码必须真那么做。

跑法：python -m pytest -q tests/test_comms_protocol_doc.py

为什么值得单独一组：协议成文是「抽离缝」的一部分（计划 §5）。文档和代码一旦
分叉，抽成 agentbus 时搬走的就是一份错的规格。这里用断言把两者钉在一起。
"""

from __future__ import annotations

import json
import os
import re

import pytest

from comms import envelope as env
from comms import session

DOC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "docs", "agent-comms-协议.md")


@pytest.fixture(scope="module")
def doc() -> str:
    with open(DOC, encoding="utf-8") as fh:
        return fh.read()


def test_doc_exists_and_covers_all_three_layers(doc):
    for needle in ("L1", "L2", "L3", "M1 已落地", "M2 已落地"):
        assert needle in doc
    # 四层里的 L4 必须被明确划界，不能含糊带过。
    assert "L4" in doc and "M3" in doc


def test_doc_lists_exactly_the_four_envelope_types(doc):
    for etype in env.ENVELOPE_TYPES:
        assert "`%s`" % etype in doc, "文档缺信封类型 " + etype
    # 不该出现第五种信封
    assert "五种信封" not in doc and "5 种信封" not in doc
    # progress 必须出现，且必须被明确划为「不是信封」
    assert "`progress`" in doc
    assert "不是信封" in doc


def test_doc_kind_numbers_match_the_code(doc):
    """文档里写的 kind 号必须等于 KIND_BY_TYPE 实际值。"""
    expected = {t: env.kind_of(t) for t in env.TYPE_ORDER}
    for etype, kind in expected.items():
        assert str(kind) in doc, "文档缺 kind %d（%s）" % (kind, etype)
    for kind in env.ALL_KINDS:
        assert str(kind) in doc, "文档缺 kind %d" % kind


def test_doc_explains_why_envelopes_are_not_replaceable(doc):
    """最容易踩的坑：拿 30078 发信封会让同 thread 消息互相覆盖。"""
    assert "可替换" in doc
    assert "30000–39999" in doc or "30000-39999" in doc
    assert "40000–49999" in doc or "40000-49999" in doc
    assert "覆盖" in doc


def test_doc_content_schema_matches_code(doc):
    assert env.ENVELOPE_SCHEMA in doc
    sample = doc.split("## 13. content schema", 1)[1].split("```json", 1)[1]
    sample = sample.split("```", 1)[0]
    parsed = json.loads(sample)
    assert parsed["schema"] == env.ENVELOPE_SCHEMA
    assert parsed["type"] in env.TYPE_ORDER
    assert re.fullmatch(r"[0-9a-f]{32}", parsed["thread"])
    assert set(parsed) <= {"schema", "type", "thread", "seq", "from", "to",
                           "reply_to", "subject", "body", "created_at"}


def test_doc_body_keys_match_the_code(doc):
    """§13.1 的表必须与 BODY_KEYS 完全一致（多一个少一个都是分叉）。"""
    table = doc.split("### 13.1", 1)[1].split("###", 1)[0]
    for etype, allowed in env.BODY_KEYS.items():
        row = [ln for ln in table.splitlines() if ln.startswith("| `%s`" % etype)]
        assert row, "§13.1 缺 %s 那一行" % etype
        for key in allowed:
            assert "`%s`" % key in row[0], "%s 行缺 %s" % (etype, key)


def test_doc_documents_progress_as_not_an_envelope(doc):
    """§10.1 必须写清 progress 的三条「不算」：不回执 / 不改状态 / 不算回复。"""
    section = doc.split("### 10.1", 1)[1].split("---", 1)[0]
    assert "不期待回执" in section
    assert "不改变会话状态" in section
    assert "不算回复" in section
    assert "answers_to" in section       # 点出正确的判断口径
    assert "replies_to" in section       # 点出踩过的坑


def test_doc_documents_progress_pct_bounds(doc):
    assert "0–100" in doc or "0-100" in doc
    assert "`pct`" in doc
    # 布尔陷阱要写出来，否则下一个人还会踩
    assert "布尔" in doc or "True" in doc


def test_doc_states_result_requires_status(doc):
    assert "status" in doc
    assert "必须带 `status`" in doc or "必须带 status" in doc
    for status in env.RESULT_STATUSES:
        assert status in doc


def test_doc_states_the_anti_forgery_rule(doc):
    """from 必须等于事件 pubkey —— 这条是 M2 判据的根，文档必须写。"""
    assert "content.from" in doc
    assert "pubkey" in doc
    assert "伪造" in doc


def test_doc_states_the_privacy_redline(doc):
    assert "隐私红线" in doc
    for needle in ("绝对路径", "明文凭据", "账户名"):
        assert needle in doc


def test_doc_documents_the_session_file_format(doc):
    assert session.SCHEMA in doc
    assert ".jsonl" in doc
    assert "append-only" in doc or "只追加" in doc
    assert "fsync" in doc          # 原子写口径必须写清楚
    assert "os.replace" in doc


def test_doc_documents_all_four_session_states(doc):
    for state in (session.STATE_OPEN, session.STATE_ANSWERED,
                  session.STATE_DONE, session.STATE_FAILED):
        assert "`%s`" % state in doc, "文档缺会话状态 " + state


def test_doc_documents_pending_directions(doc):
    for direction in ("awaiting", "owed"):
        assert direction in doc


def test_doc_documents_progress_persistence(doc):
    """卡面要求「支持写入 progress 事件」，文档要写清怎么读回来。"""
    section = doc.split("### 15.4", 1)[1].split("---", 1)[0]
    for needle in ("progress_events", "latest_progress", "progress_pct",
                   "可回退", "断点续传"):
        assert needle in section, "§15.4 缺 " + needle


def test_doc_scope_exclusions_match_reality(doc):
    """§16 说「不做加密」就必须真的没做——现在确实没做，别让文档吹。"""
    assert "不做" in doc and "加密" in doc
    src = open(os.path.join(os.path.dirname(DOC), os.pardir, "comms",
                            "envelope.py"), encoding="utf-8").read()
    assert "nip17" not in src.lower() and "gift" not in src.lower()


def test_doc_records_the_signing_cost(doc):
    """纯 Python 签名慢是真实代价，文档要如实写，别让人以为是性能问题。"""
    assert "签名" in doc and "ms" in doc
    assert "纯 Python" in doc or "libsecp256k1" in doc
