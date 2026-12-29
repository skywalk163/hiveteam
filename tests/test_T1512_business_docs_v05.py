# -*- coding: utf-8 -*-
"""T-1512 验收：业务视图 v0.5 文档收口（静态断言关键节、接口/命令、参数与错误码）。"""

from __future__ import annotations

from pathlib import Path

DOC_V05 = Path(__file__).resolve().parents[1] / "docs" / "业务视图-v0.5.md"
DOC_MAIN = Path(__file__).resolve().parents[1] / "docs" / "业务视图.md"


def _text(path: Path) -> str:
    assert path.is_file(), f"缺少文档：{path}"
    return path.read_text(encoding="utf-8")


def test_v05_doc_covers_all_sections():
    text = _text(DOC_V05)
    for token in (
        # T-1501
        "business_audit_prune.py", "--now", "bad_now", "ISO8601",
        # T-1502
        "/api/business/openapi", "openapi", "3.0.3", "0.5.0",
        "docs/业务视图-openapi-v0.5.json", "audit_forbidden",
        # T-1503
        "/api/business/audit/verify", "hiveteam.business-audit-chain/v1",
        "prev_hash", "entry_hash", "broken_index", "legacy",
        # T-1504
        "share_expired", "share_revoked", "share_invalid",
        "HIVE_BUSINESS_REVOKED", "business_share.py revoke", "--jti", "revoke", "幂等",
        # T-1505
        "HIVE_BUSINESS_SHARE_RATE_LIMIT", "rate_limited", "429", "Retry-After",
        "ShareRateLimiter", "HIVE_BUSINESS_NOW",
        # T-1506
        "X-Hive-Signature", "hmac-sha256", "signature_alg", "--secret-file",
        # T-1507
        "/api/business/subscriptions", "mask_target", "subscriptions",
        "series_required", "bad_series", "audit_forbidden", "bizSubscriptionsWrap",
        # T-1508
        "HIVE_BUSINESS_HEALTH_LEDGER", "/api/business/health/history",
        "/api/business/health/record", "hiveteam.business-health-history/v1",
        "bad_limit", "health_recorded", "bizHealthTrend", "暂无历史",
        # T-1509
        "/api/business/cards", "hiveteam.business-cards/v1", "bad_paging",
        "share_scope_denied", "state_label", "business_outcome", "bizCardsSearchWrap",
        # T-1510
        "business_browser_e2e.py", "--allow-skip", "skipped", "playwright_missing",
        "internal_card_search", "internal_subscriptions_section",
        "internal_health_trend", "share_v3_controls_hidden",
        "share_expired_notice", "share_revoked_notice",
        # T-1511
        "deploy/incremental.sh", "scripts/business_openapi.py",
        "post_release_verify.py", "business_openapi", "business_audit_chain",
        "--selftest",
    ):
        assert token in text, f"v0.5 文档缺少：{token}"


def test_v05_doc_section_headings_cover_t1501_to_t1511():
    text = _text(DOC_V05)
    headings = [ln for ln in text.splitlines() if ln.startswith("## ")]
    assert len(headings) >= 12, headings
    for num in range(1, 13):
        assert any(h.startswith(f"## {num}.") for h in headings), f"缺少第 {num} 节"
    for card in ("T-1501", "T-1502", "T-1503", "T-1504", "T-1505", "T-1506",
                 "T-1507", "T-1508", "T-1509", "T-1510", "T-1511"):
        assert card in text, f"v0.5 文档未覆盖 {card}"


def test_main_doc_links_v05_without_breaking_v04():
    text = _text(DOC_MAIN)
    assert "业务视图-v0.5.md" in text, "业务视图.md 缺少 v0.5 文档链接"
    # 既有内容仍在
    for token in ("业务视图-v0.3.md", "业务视图-v0.4.md", "## 11. v0.3 能力索引",
                  "## 12. v0.4 能力索引", "## 13. v0.5 能力索引"):
        assert token in text, f"业务视图.md 缺少：{token}"


def test_docs_do_not_contain_real_secret_like_tokens():
    for path in (DOC_V05, DOC_MAIN):
        text = _text(path)
        for forbidden in ("-----BEGIN", "hive_share_", "ghp_", "sk-"):
            assert forbidden not in text, f"{path.name} 出现疑似密钥内容：{forbidden}"