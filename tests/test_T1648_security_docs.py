# -*- coding: utf-8 -*-
"""T-1648 验收：hiveteam 安全文档（外网 Gateway 威胁模型/边界）静态检查。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
MODEL = DOCS / "安全模型.md"
BRIEF = DOCS / "安全说明.md"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _tail_section(text: str, heading_re: str) -> str:
    m = re.search(r"^" + heading_re + r".*$", text, re.M)
    assert m, heading_re
    return text[m.start():]


def _local_links(section: str):
    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", section)
    return [ln for ln in links if not re.match(r"^(?:https?://|mailto:|#)", ln)]


def test_security_model_has_external_gateway_section():
    s = _read(MODEL)
    assert len(re.findall(r"^## 9\.", s, re.M)) == 1
    sec = _tail_section(s, r"## 9\.")
    assert len(sec) > 800
    for kw in ("外网 Agent", "网关", "信任边界", "sha256", "最小 scope",
               "quota_per_min", "429", "Retry-After", "限流",
               "HIVE_AGENT_MAX_SUBMIT_BYTES", "5MB",
               "HIVE_AGENT_MAX_ZIP_ENTRIES", "1000",
               "HIVE_AGENT_MAX_ZIP_UNCOMPRESSED_BYTES", "50MB",
               "路径穿越", "绝对路径", "符号链接", "重复路径",
               "审计", "不直连", "gitea", "main 写权限", "pending_review",
               "external pull", "external trial", "OpenI token", "环境变量",
               "脱敏", "审核", "吊销", "限流次数", "proofs/pilot-demo.key",
               "hiveteam.agent.status/v1", "admin/status"):
        assert kw in sec, kw
    links = _local_links(sec)
    assert "外网Agent接入-v0.1.md" in links
    assert "安全说明.md" in links
    for ln in links:
        assert (DOCS / ln).exists(), ln


def test_security_brief_has_external_gateway_section():
    s = _read(BRIEF)
    assert len(re.findall(r"^## 8\.", s, re.M)) == 1
    sec = _tail_section(s, r"## 8\.")
    assert len(sec) > 600
    for kw in ("外网 Agent", "网关", "不直连", "hive", "gitea", "main 写权限",
               "admin scope", "pending_review", "sha256(token)", "恒定时间",
               "最小 scope", "quota_per_min", "429", "Retry-After",
               "HIVE_AGENT_MAX_SUBMIT_BYTES", "5MB",
               "HIVE_AGENT_MAX_ZIP_ENTRIES", "1000",
               "HIVE_AGENT_MAX_ZIP_UNCOMPRESSED_BYTES", "50MB",
               "路径穿越", "绝对路径", "符号链接", "重复路径",
               "审计", "脱敏", "OpenI token", "环境变量", "审核", "吊销",
               "hiveteam.agent.status/v1", "admin/status"):
        assert kw in sec, kw
    links = _local_links(sec)
    for want in ("外网Agent接入-v0.1.md", "安全模型.md"):
        assert want in links, want
    for ln in links:
        assert (DOCS / ln).exists(), ln


def test_security_docs_have_no_real_secret_material():
    for p in (MODEL, BRIEF):
        s = _read(p)
        for pat in (r"ghp_[A-Za-z0-9]{20,}",
                    r"sk-[A-Za-z0-9]{20,}",
                    r"github_pat_[A-Za-z0-9_]{20,}",
                    r"AKIA[0-9A-Z]{16}",
                    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"):
            assert not re.search(pat, s), (p.name, pat)
