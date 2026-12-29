# -*- coding: utf-8 -*-
"""T-1467 验收：业务视图 v0.4 文档收口（纯静态检查）。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC_V04 = ROOT / "docs" / "业务视图-v0.4.md"
DOC_MAIN = ROOT / "docs" / "业务视图.md"

REQUIRED_KEYWORDS = (
    "tenant", "feishu", "email", "dead_letter", "history",
    "audit/export", "prune", "health", "api/tenants", "card",
    "share/stats", "business_health",
)

SECRET_PATTERNS = (
    r"sk-[A-Za-z0-9]{16,}",
    r"Bearer\s+[A-Za-z0-9._-]{16,}",
    r"\b[A-Fa-f0-9]{32,}\b",
    r"https?://[^\s)]*[?&]token=[A-Za-z0-9._-]{8,}",
)


def test_v04_doc_exists_and_covers_keywords():
    assert DOC_V04.is_file(), "缺少 docs/业务视图-v0.4.md"
    text = DOC_V04.read_text(encoding="utf-8")
    lowered = text.lower()
    for kw in REQUIRED_KEYWORDS:
        assert kw.lower() in lowered, f"业务视图-v0.4.md 缺少关键词：{kw}"
    # 关键 schema / 错误码口径也需落到文档
    for token in (
        "hiveteam.business-health/v1",
        "hiveteam.business-history/v1",
        "hiveteam.business-share-stats/v1",
        "hiveteam.tenants-view/v1",
        "tenant_not_found",
        "share_scope_denied",
        "report_not_found",
        "card_not_found",
        "bad_time_range",
        "HIVE_BUSINESS_REPORTS_DIR",
    ):
        assert token in text, f"业务视图-v0.4.md 缺少契约口径：{token}"


def test_main_doc_links_v04():
    text = DOC_MAIN.read_text(encoding="utf-8")
    assert "业务视图-v0.4.md" in text, "docs/业务视图.md 缺少 v0.4 文档链接"
    assert re.search(r"\[[^\]]*v0\.4[^\]]*\]\(业务视图-v0\.4\.md\)", text), (
        "docs/业务视图.md 应包含指向 业务视图-v0.4.md 的 Markdown 链接")


def test_v04_doc_has_no_secret_or_token_values():
    for doc in (DOC_V04, DOC_MAIN):
        text = doc.read_text(encoding="utf-8")
        for pat in SECRET_PATTERNS:
            m = re.search(pat, text)
            assert not m, f"{doc.name} 疑似包含真实密钥/token 样式文本：{m.group(0)[:20]}"


def test_v04_doc_covers_cli_and_boundary_sections():
    text = DOC_V04.read_text(encoding="utf-8")
    for token in (
        "business_notify.py format",
        "--retries",
        "--backoff",
        "--payload-format",
        "--reports-dir",
        "--force",
        "business_audit_prune.py",
        "--dry-run",
        "--apply",
        "post_release_verify.py",
        "deploy/incremental.sh",
        "playwright",
        "未测",
    ):
        assert token in text, f"业务视图-v0.4.md 缺少 CLI/边界说明：{token}"