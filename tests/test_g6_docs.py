# -*- coding: utf-8 -*-
"""T-0894 验收：G6 赛制与资源落地单的文档判据。

判据只有一条原则：**要么有官方来源，要么写「未公开」并给默认假设**。
所以这里既查「五节齐全」，也查「每节三态分明（已知 / 未公开 / 默认假设）」，
再查「默认假设不是空话」「来源不是空块」。

跑法：python -m pytest -q tests/test_g6_docs.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "G6-赛制落地单.md"

SECTIONS = [
    (1, "截止与赛程"),
    (2, "评审维度与权重"),
    (3, "云服务器"),
    (4, "人气规则"),
    (5, "合规红线"),
]

PLACEHOLDERS = ("TODO", "TBD", "待填", "占位", "xxx", "……待")


def split_sections(text: str) -> dict[str, str]:
    """按二级标题切块，返回 {标题: 正文}。标题去掉编号前的 '## '。"""
    parts = re.split(r"(?m)^##\s+(.+?)\s*$", text)
    out: dict[str, str] = {}
    for i in range(1, len(parts) - 1, 2):
        out[parts[i].strip()] = parts[i + 1]
    return out


def find_section(sections: dict[str, str], num: int) -> tuple[str, str] | None:
    prefix = f"{num}."
    for title, body in sections.items():
        if title.startswith(prefix):
            return title, body
    return None


def block(body: str, marker: str) -> str | None:
    """取从 marker 到下一个 marker / 下一个小标题之间的内容。"""
    idx = body.find(marker)
    if idx < 0:
        return None
    rest = body[idx + len(marker):]
    stop = len(rest)
    for other in ("**已知**", "**未公开**", "**默认假设**", "**来源**"):
        if other == marker:
            continue
        j = rest.find(other)
        if 0 <= j < stop:
            stop = j
    return rest[:stop]


def bullets(chunk: str) -> list[str]:
    return [ln[2:].strip() for ln in chunk.splitlines() if ln.strip().startswith("- ")]


def check_doc(text: str) -> list[str]:
    """返回问题列表；空列表表示通过。"""
    issues: list[str] = []
    sections = split_sections(text)

    # 1) 结论速览：在第一节之前，且五行齐全
    overview_key = next((t for t in sections if "结论速览" in t), None)
    if not overview_key:
        issues.append("缺「结论速览」小节")
    else:
        first_num = next((i for i, t in enumerate(sections) if re.match(r"1\.", t)), None)
        if first_num is not None and list(sections).index(overview_key) > first_num:
            issues.append("「结论速览」不在正文第一节之前")
        ov = sections[overview_key]
        for n in range(1, 6):
            if not re.search(rf"(?m)^\|\s*{n}\s*\|", ov):
                issues.append(f"结论速览缺第 {n} 行")
        if "| 状态 |" not in ov:
            issues.append("结论速览表缺「状态」列")

    # 2) 五节齐全且顺序正确
    found = []
    for num, keyword in SECTIONS:
        hit = find_section(sections, num)
        if not hit:
            issues.append(f"缺第 {num} 节（{keyword}）")
            continue
        title, body = hit
        found.append(num)
        if keyword not in title:
            issues.append(f"第 {num} 节标题应含「{keyword}」，实为「{title}」")

        # 3) 三态分明且顺序不乱
        marks = ["**已知**", "**未公开**", "**默认假设**"]
        pos = [body.find(m) for m in marks]
        for m, p in zip(marks, pos):
            if p < 0:
                issues.append(f"第 {num} 节缺「{m.strip('*')}」")
        if all(p >= 0 for p in pos) and pos != sorted(pos):
            issues.append(f"第 {num} 节三态顺序不是 已知 → 未公开 → 默认假设")

        # 4) 默认假设必须是可执行的条目，不是一句空话
        if pos[2] >= 0:
            chunk = block(body, "**默认假设**") or ""
            items = [b for b in bullets(chunk) if len(b) >= 8]
            if not items:
                issues.append(f"第 {num} 节的默认假设没有可执行的条目")

        # 5) 来源：至少一条链接或显式「主办方未公开」
        chunk = block(body, "**来源**")
        if chunk is None:
            issues.append(f"第 {num} 节缺「来源」块")
        else:
            if not re.search(r"https?://\S+", chunk) and "主办方未公开" not in chunk:
                issues.append(f"第 {num} 节来源既无链接也未标「主办方未公开」")

    if found and found != sorted(found):
        issues.append("五节顺序应按 1→5 排列")

    # 6) 不许留占位符
    for bad in PLACEHOLDERS:
        if bad in text:
            issues.append(f"文档含占位符「{bad}」")

    # 7) 文末来源清单：≥6 条独立链接
    appendix = next((t for t in sections if "来源清单" in t), None)
    if not appendix:
        issues.append("缺「附：来源清单」")
    else:
        links = set(re.findall(r"https?://[^\s|)]+", sections[appendix]))
        if len(links) < 6:
            issues.append(f"来源清单只有 {len(links)} 条链接，至少 6 条")

    return issues


@pytest.fixture(scope="module")
def doc_text() -> str:
    assert DOC.exists(), f"文档不存在：{DOC}"
    return DOC.read_text(encoding="utf-8")


def test_document_exists_and_is_not_a_stub(doc_text):
    assert len(doc_text) > 2000, "文档太短，像是占位稿"
    assert "未公开" in doc_text, "全文一次「未公开」都没有，说明把推测写成了结论"


def test_structure_is_clean(doc_text):
    assert check_doc(doc_text) == []


def test_overview_table_has_five_rows_before_body(doc_text):
    sections = split_sections(doc_text)
    overview = next(v for k, v in sections.items() if "结论速览" in k)
    rows = re.findall(r"(?m)^\|\s*(\d)\s*\|", overview)
    assert rows == ["1", "2", "3", "4", "5"]
    assert doc_text.index("结论速览") < doc_text.index("## 1. 截止与赛程")


def test_each_section_keeps_three_states_apart(doc_text):
    sections = split_sections(doc_text)
    for num, keyword in SECTIONS:
        title, body = find_section(sections, num)
        assert keyword in title
        assert body.index("**已知**") < body.index("**未公开**") < body.index("**默认假设**")


def test_each_section_has_actionable_assumption(doc_text):
    sections = split_sections(doc_text)
    for num, _ in SECTIONS:
        _, body = find_section(sections, num)
        chunk = block(body, "**默认假设**") or ""
        assert [b for b in bullets(chunk) if len(b) >= 8], f"第 {num} 节默认假设为空"


def test_no_unknown_section_silently_claims_facts(doc_text):
    """每节都要有「未公开」条目：一节都没写，等于假装什么都知道。"""
    sections = split_sections(doc_text)
    for num, _ in SECTIONS:
        _, body = find_section(sections, num)
        chunk = block(body, "**未公开**") or ""
        assert bullets(chunk), f"第 {num} 节的「未公开」是空的"


def test_appendix_links_are_real_urls(doc_text):
    sections = split_sections(doc_text)
    appendix = next(v for k, v in sections.items() if "来源清单" in k)
    links = re.findall(r"https?://[^\s|)]+", appendix)
    assert len(set(links)) >= 6
    for link in links:
        assert " " not in link


# ---------------- 反例：证明判据会红，不是永远绿 ----------------


def test_missing_assumption_block_is_red(doc_text):
    broken = doc_text.replace("**默认假设**", "**假设**", 1)
    issues = check_doc(broken)
    assert any("默认假设" in i for i in issues)


def test_deleted_section_is_red(doc_text):
    sections = split_sections(doc_text)
    title, _ = find_section(sections, 2)
    broken = doc_text.replace(f"## {title}", "## 评审随便写写")
    issues = check_doc(broken)
    assert any("第 2 节" in i for i in issues)


def test_empty_assumption_is_red(doc_text):
    sections = split_sections(doc_text)
    _, body = find_section(sections, 4)
    chunk = block(body, "**默认假设**") or ""
    broken_sec = body.replace(chunk, "\n（回头再说）\n")
    broken = doc_text.replace(body, broken_sec, 1)
    issues = check_doc(broken)
    assert any("默认假设" in i for i in issues)


def test_dangling_section_without_source_is_red(doc_text):
    sections = split_sections(doc_text)
    _, body = find_section(sections, 3)
    chunk = block(body, "**来源**") or ""
    broken_sec = body.replace(chunk, "\n见上文\n")
    broken = doc_text.replace(body, broken_sec, 1)
    issues = check_doc(broken)
    assert any("来源" in i for i in issues)