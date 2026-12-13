# -*- coding: utf-8 -*-
"""T-0814 文档契约：状态词、豁免字段、禁用表述。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROTOCOL = ROOT / "docs" / "G1-门禁.md"
RECORDS = sorted((ROOT / "docs").glob("走查记录-*.md"))

ALLOWED = ("machine-pass", "human-waived", "fail", "deploy-pending")


def test_protocol_doc_exists():
    assert PROTOCOL.is_file(), "缺 docs/G1-门禁.md"


def test_protocol_covers_six_segments():
    text = PROTOCOL.read_text(encoding="utf-8")
    for key in ("verify_all.sh", "release_verify.sh", "test_dashboard_metrics.py",
                "visual_check.sh", "devtoken.py", "walkthrough.sh"):
        assert key in text, "协议缺段落：" + key
    assert "5 场景 × 3 视口 × 4 步" in text
    assert "SKIP" in text and "PASS" in text


def test_protocol_states_exit_codes():
    text = PROTOCOL.read_text(encoding="utf-8")
    assert "退出码" in text
    assert "`2` = 有 SKIP" in text or "2` = 有 SKIP" in text
    assert "deploy-pending" in text
    assert "人授权" in text


def test_protocol_lists_four_proxy_metrics():
    text = PROTOCOL.read_text(encoding="utf-8")
    for k in ("firstInteractiveMs", "visibleChips", "minTap", "minFont"):
        assert k in text, "缺代理指标：" + k


def test_walkthrough_record_exists_with_exemption_fields():
    assert RECORDS, "缺 docs/走查记录-*.md"
    text = RECORDS[-1].read_text(encoding="utf-8")
    for k in ("豁免人", "豁免原因", "复核触发条件"):
        assert k in text, "记录缺字段：" + k
    assert "machine-pass" in text
    assert "deploy-pending" in text


NEGATION = ("未验证", "没有", "不许", "不得", "禁止", "不接受", "不写", "别写", "仍未", "不构成",
            "不能说明", "不在任何文档")
BANNED = ("非技术观众已验证看懂", "非技术观众已确认看懂", "非技术观众已验证通过")


def _claims(text: str):
    """只挑「替真人下结论」的行：出现禁用短语且同一行没有否定语。"""
    bad = []
    for line in text.splitlines():
        if not any(b in line for b in BANNED):
            continue
        if any(n in line for n in NEGATION):
            continue
        bad.append(line.strip())
    return bad


def test_status_words_are_restricted():
    for doc in [PROTOCOL] + RECORDS:
        text = doc.read_text(encoding="utf-8")
        assert not _claims(text), "%s 在替真人下结论：%s" % (doc.name, _claims(text))


def test_no_claim_that_nonexpert_audience_passed():
    """任何文档都不许写「非技术观众已验证看懂」（说「未验证 / 不许写」的除外）。"""
    hits = []
    for p in ROOT.rglob("*.md"):
        if any(part in (".git", "node_modules", ".hive") for part in p.parts):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        if _claims(text):
            hits.append(str(p.relative_to(ROOT)))
    assert not hits, "这些文档在替真人下结论：" + ", ".join(hits)


def test_skip_is_never_recorded_as_pass():
    text = PROTOCOL.read_text(encoding="utf-8")
    assert "SKIP 不是 PASS" in text
    assert "不计入 PASS" in text