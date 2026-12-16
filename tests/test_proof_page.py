# -*- coding: utf-8 -*-
"""T-0896 验收：/proof.html 验卡页的页面判据。

这一页最容易犯的错是「为了让页面好看而补数据」。
所以判据盯着：缺段要写缺段、哈希不可用要写未计算、404 与断网要分开报、不许外链。

跑法：python -m pytest -q tests/test_proof_page.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROOF = ROOT / "web" / "proof.html"
DASH = ROOT / "web" / "dashboard.html"


def check_proof(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 取数：只读、现取、不缓存
    if "/api/card/" not in text:
        issues.append("没有调 /api/card/<tid>")
    if 'cache: "no-store"' not in text:
        issues.append("请求没有禁用缓存")
    if "现取" not in text:
        issues.append("页脚缺「现取」声明")

    # 2) 卡号解析
    if "tid=" not in text or "decodeURIComponent" not in text:
        issues.append("缺 ?tid= 解析")

    # 3) 三态兜底各说各话
    for phrase in ("没给卡号", "卡号不存在", "取不到数据"):
        if phrase not in text:
            issues.append(f"缺兜底文案：{phrase}")
    if "HTTP " not in text:
        issues.append("网络失败时没有带上 HTTP 状态")

    # 4) 缺段如实写
    if "该卡无此段记录" not in text:
        issues.append("缺「该卡无此段记录」")
    if "接口未给领取时刻" not in text:
        issues.append("领取时刻缺失时没有如实说明")

    # 5) 哈希口径与降级
    if "canonical(" not in text or "SHA-256" not in text:
        issues.append("缺规范化 + SHA-256")
    if "未计算" not in text:
        issues.append("缺哈希不可用时的「未计算」")
    if "不证明链上事件本身" not in text:
        issues.append("没有写清哈希的边界，容易被读成链上可信")

    # 6) 只读声明与不写库
    if "不缓存、不改数据" not in text:
        issues.append("页脚缺「不缓存、不改数据」")

    # 7) 不引外部资源
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址")

    # 7.5) T-0919：数据边界必须明说（快照没含 created/claimed 时不许装作有）
    if "数据边界" not in text:
        issues.append("缺「数据边界」说明")
    if "不补零、不估时" not in text:
        issues.append("缺「不补零、不估时」口径")
    if "timeline_scope" not in text:
        issues.append("页面没有读取接口的 timeline_scope 边界字段")
    if "公开快照未含创建时间" not in text or "公开快照未含认领段" not in text:
        issues.append("缺 created / claimed 缺段的具体边界文案")

    # 8) 不泄露绝对路径 / 内网地址
    for pat in (r"[A-Za-z]:\\", r"/home/", r"/Users/", r"\b192\.168\.\d+\.\d+\b"):
        if re.search(pat, text):
            issues.append(f"页面里出现敏感路径/地址：{pat}")

    # 9) 状态徽标既给颜色也给文字
    if 'data-state="done"' not in text or "已完成" not in text:
        issues.append("状态徽标没有「颜色 + 文字」两套表达")

    # 10) 移动端
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")

    return issues


@pytest.fixture(scope="module")
def proof_text() -> str:
    assert PROOF.exists(), f"页面不存在：{PROOF}"
    return PROOF.read_text(encoding="utf-8")


def test_proof_page_is_clean(proof_text):
    assert check_proof(proof_text) == []


def test_verify_checks_render_exit_code(proof_text):
    assert "exit " in proof_text
    assert "verify" in proof_text
    # 线上接口的 verify 可能是单条对象，也可能是数组；两种都得认
    assert "Array.isArray(v)" in proof_text and "verifyList" in proof_text


def test_dashboard_has_proof_entry_once():
    text = DASH.read_text(encoding="utf-8")
    assert text.count('id="detailProof"') == 1
    assert "/proof.html?tid=" in text
    assert 'target="_blank"' in text and 'rel="noopener"' in text
    # 只加一行，不复制详情弹层
    assert text.count('id="detailDialog"') == 1


# ---------------- 反例：证明判据会红 ----------------


def test_missing_404_branch_is_red(proof_text):
    issues = check_proof(proof_text.replace("卡号不存在", "出错了"))
    assert any("卡号不存在" in i for i in issues)


def test_faking_claim_time_is_red(proof_text):
    issues = check_proof(proof_text.replace("接口未给领取时刻", "约 2 分钟前"))
    assert any("领取时刻" in i for i in issues)


def test_claiming_chain_trust_is_red(proof_text):
    issues = check_proof(proof_text.replace("不证明链上事件本身", "等于链上可信"))
    assert any("边界" in i for i in issues)


def test_external_cdn_is_red(proof_text):
    issues = check_proof(proof_text.replace("</head>", '<script src="https://cdn.example.com/p.js"></script></head>'))
    assert any("外部" in i for i in issues)


def test_absolute_path_leak_is_red(proof_text):
    issues = check_proof(proof_text.replace("</footer>", "<!-- G:\\dswork\\secret --></footer>"))
    assert any("敏感" in i for i in issues)


def test_missing_boundary_note_is_red(proof_text):
    issues = check_proof(proof_text.replace("数据边界", "其他说明"))
    assert any("数据边界" in i for i in issues)


def test_claiming_chain_no_longer_oversells(proof_text):
    assert "一张卡的公开快照" in proof_text
    assert "一张卡的证据链" not in proof_text


# ---------------- T-0919：接口边界字段（不补造时间） ----------------


def _load_dashboard_api():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "dashboard_api_proof", ROOT / "scripts" / "dashboard_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_timeline_scope_helper_marks_missing_segments():
    api = _load_dashboard_api()
    scope = api.card_timeline_scope({"id": "T-0915", "claim_agent": "", "result_agent": "agent-1"})
    assert scope["created"] == "not_in_snapshot"
    assert scope["claimed"] == "not_in_snapshot"
    assert scope["source"] == "hive-status+result"
    assert "不补零、不估时" in scope["note"]
    # result_agent 不能被当成认领时刻/认领人
    assert "claim_agent" not in scope


def test_timeline_scope_helper_keeps_provided_values():
    api = _load_dashboard_api()
    full = api.card_timeline_scope({
        "created": "2026-12-16T09:00:00+08:00",
        "claim_agent": "agent-abc",
        "claimed_at": "2026-12-16T09:01:00+08:00",
    })
    assert full["created"] == "included" and full["claimed"] == "included"
    partial = api.card_timeline_scope({"claim_agent": "agent-abc"})
    assert partial["claimed"] == "agent_without_time"
    assert partial["created"] == "not_in_snapshot"