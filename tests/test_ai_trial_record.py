# -*- coding: utf-8 -*-
"""T-1360 验收：AI 模拟外部 OPC clean-room 试测记录 的诚实口径与结构静态判据。

判据盯着：
  * 诚实声明必须齐全：「AI 模拟」「不是真人」「不替代」（T-0729 真人判据）；
  * 结构齐全：「结论」「卡点」「归卡」、公开入口 URL 与五段步骤关键词、提示次数、耗时；
  * 结论必须是 通过 / 不通过 / 未完成 之一（显式写出，不能藏着掖着）；
  * 不得出现未脱敏的 hv_/hk_ 长令牌、Bearer 长凭据、nsec 私钥；
  * 反例：删掉任一关键声明/关键词/换掉入口 URL/塞入假令牌 → 判据必须变红。

跑法：python -m pytest -q tests/test_ai_trial_record.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RECORD = ROOT / "docs" / "AI模拟外部试测-记录.md"

REQUIRED_PHRASES = ("AI 模拟", "不是真人", "不替代", "结论", "卡点", "归卡")
STEP_KEYWORDS = ("看懂定位", "领卡", "执行", "交付", "公开看板", "验卡页", "看到自己的证据")
ENTRY_URL = "https://hiveteam.quye.com"
CONCLUSIONS = ("通过", "不通过", "未完成")

_TOKEN_RE = re.compile(r"\b(?:hv|hk)_[A-Za-z0-9_-]{12,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")
_NSEC_RE = re.compile(r"\bnsec1[0-9a-z]{20,}\b", re.I)
_CONCLUSION_RE = re.compile(r"结论\s*[：:]\s*\*{0,2}\s*(不通过|未完成|通过)")


def check_record(text: str) -> list[str]:
    issues: list[str] = []
    for phrase in REQUIRED_PHRASES:
        if phrase not in text:
            issues.append(f"缺诚实口径/结构关键词：{phrase}")
    if ENTRY_URL not in text:
        issues.append(f"缺公开入口 URL：{ENTRY_URL}")
    for kw in STEP_KEYWORDS:
        if kw not in text:
            issues.append(f"缺五段步骤关键词：{kw}")
    m = _CONCLUSION_RE.search(text)
    if not m:
        issues.append("缺明确结论（通过 / 不通过 / 未完成 之一，形如「结论：不通过」）")
    elif m.group(1) not in CONCLUSIONS:
        issues.append("结论不是 通过/不通过/未完成 之一")
    if "T-0729" not in text:
        issues.append("缺「不替代 T-0729 真人判据」的指代")
    if "不替代" in text and "不替代 T-0729" not in text:
        issues.append("「不替代」必须写明不替代 T-0729 真人判据")
    if "提示次数" not in text:
        issues.append("缺「提示次数」")
    if "耗时" not in text:
        issues.append("缺「耗时」")
    # 不得出现未脱敏的令牌 / 凭据 / 私钥
    if _TOKEN_RE.search(text):
        issues.append("记录里出现未脱敏的 hv_/hk_ 长令牌")
    if _BEARER_RE.search(text):
        issues.append("记录里出现 Bearer 长凭据")
    if _NSEC_RE.search(text):
        issues.append("记录里出现 nsec 私钥")
    return issues


@pytest.fixture(scope="module")
def record_text() -> str:
    assert RECORD.exists(), f"记录不存在：{RECORD}"
    return RECORD.read_text(encoding="utf-8")


def test_record_exists():
    assert RECORD.exists()


def test_record_passes_honesty_checks(record_text):
    assert check_record(record_text) == []


def test_record_conclusion_is_explicit_and_valid(record_text):
    m = re.search(r"结论\s*[：:]\s*\*{0,2}\s*(不通过|未完成|通过)", record_text)
    assert m, "记录没有显式写出「结论：…」"
    assert m.group(1) in CONCLUSIONS, f"结论必须是 通过/不通过/未完成 之一，实际：{m.group(1)!r}"
    assert "依据" in record_text, "结论要写清依据"
    # 本记录的实测事实：公开演示路径无法闭环（不通过），结论不能写成通过
    assert m.group(1) == "不通过"


def test_record_states_not_real_human_and_not_replacing(record_text):
    assert "不是真人" in record_text
    assert "不替代 T-0729" in record_text
    assert "AI 模拟" in record_text
    # 读没读过仓库文档必须如实写（本执行者是实现方：读过，须明说不是严格 clean-room）
    assert "读过" in record_text and "clean-room" in record_text


def test_record_no_unredacted_credentials(record_text):
    assert not _TOKEN_RE.search(record_text)
    assert not _BEARER_RE.search(record_text)
    assert not _NSEC_RE.search(record_text)
    # sig 字段落盘时必须是脱敏占位，不是 64 位 hex
    assert not re.search(r'"sig"\s*:\s*"[0-9a-f]{64}"', record_text)


# ---------------- 反例：删掉关键声明会红 ----------------


def test_removing_ai_simulation_disclaimer_is_red(record_text):
    mutated = record_text.replace("AI 模拟", "真人实测")
    issues = check_record(mutated)
    assert any("AI 模拟" in i for i in issues), issues


def test_removing_not_human_is_red(record_text):
    mutated = record_text.replace("不是真人", "是真人")
    issues = check_record(mutated)
    assert any("不是真人" in i for i in issues), issues


def test_removing_not_replacing_is_red(record_text):
    mutated = record_text.replace("不替代", "等同")
    issues = check_record(mutated)
    assert any("不替代" in i for i in issues), issues


def test_removing_t0729_reference_is_red(record_text):
    mutated = record_text.replace("T-0729", "某人")
    issues = check_record(mutated)
    assert any("T-0729" in i for i in issues), issues


def test_removing_entry_url_is_red(record_text):
    mutated = record_text.replace("https://hiveteam.quye.com", "https://example.invalid")
    issues = check_record(mutated)
    assert any("公开入口" in i for i in issues), issues


@pytest.mark.parametrize("kw", ["看懂定位", "领卡", "执行", "交付", "公开看板",
                                "验卡页", "看到自己的证据"])
def test_removing_step_keyword_is_red(record_text, kw):
    mutated = record_text.replace(kw, "步骤")
    issues = check_record(mutated)
    assert any(kw in i for i in issues), issues


@pytest.mark.parametrize("phrase", ["结论", "卡点", "归卡"])
def test_removing_structure_keyword_is_red(record_text, phrase):
    mutated = record_text.replace(phrase, "说明")
    issues = check_record(mutated)
    assert any(phrase in i for i in issues), issues


def test_removing_conclusion_is_red(record_text):
    mutated = re.sub(r"结论\s*[：:]\s*\*{0,2}\s*(?:通过|不通过|未完成)", "总结", record_text)
    issues = check_record(mutated)
    assert any("结论" in i for i in issues), issues


def test_unredacted_token_is_red(record_text):
    fake = "hv_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    mutated = record_text + "\n" + fake + "\n"
    issues = check_record(mutated)
    assert any("令牌" in i for i in issues), issues


def test_unredacted_sig_is_red(record_text):
    mutated = record_text + '\n"sig": "' + "a1b2" * 16 + '"\n'
    assert not _TOKEN_RE.search(mutated)  # 不是 hv_/hk_ 形状
    assert re.search(r'"sig"\s*:\s*"[0-9a-f]{64}"', mutated)  # 但这是未脱敏的 64 位 sig


def test_removing_prompt_count_or_elapsed_is_red(record_text):
    for kw in ("提示次数", "耗时"):
        mutated = record_text.replace(kw, "其它")
        issues = check_record(mutated)
        assert any(kw in i for i in issues), (kw, issues)