# -*- coding: utf-8 -*-
"""T-1434 验收：业务视图 v0.3 文档收口（纯静态）。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC_V03 = ROOT / "docs" / "业务视图-v0.3.md"
DOC_MAIN = ROOT / "docs" / "业务视图.md"
DOC_LINK = ROOT / "docs" / "业务视图-客户只读链接.md"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_v03_doc_exists_and_covers_all_sections():
    assert DOC_V03.is_file(), "缺少 docs/业务视图-v0.3.md"
    text = _read(DOC_V03)
    required = [
        # 多租户
        "tenants.json", "hiveteam.tenants/v1", "tenant", "tenant_not_found",
        "tenant_scope_denied", "share_scope_denied", "HIVE_BUSINESS_TENANTS",
        # 审计
        "audit", "hiveteam.business-audit-view/v1", "audit_forbidden", "bad_ok",
        "bad_pagination", "HIVE_BUSINESS_SHARE_AUDIT",
        # 快照与 diff
        "business_snapshot.py", "HIVE_BUSINESS_SNAPSHOT_LEDGER", "diff", "available",
        "insufficient_snapshots", "hiveteam.business-diff/v1",
        # 通知
        "business_notify.py", "subscribe", "run", "send", "outbox", "HIVE_BUSINESS_OUTBOX",
        "HIVE_BUSINESS_SUBSCRIPTIONS", "dry-run", "webhook", "sent_ok", "sent_fail",
        # 指标
        "metrics", "hiveteam.business-metrics/v1", "demo_coverage", "avg_done_seconds",
        "stale_signed_days",
        # 只读页增强
        "打印", "复制摘要", "navigator.clipboard", "术语", "tooltip", "title",
        # 试测报告
        "business_trial_report.py", "HIVE_BUSINESS_TRIAL_LEDGER",
        "hiveteam.business-trial-report/v1", "暂无试测记录",
        # E2E
        "business_browser_e2e.py", "--allow-skip", "playwright_missing", "skipped",
        # 部署核验
        "incremental.sh", "post_release_verify.py", "business_diff", "business_metrics",
        "业务视图-上线清单.md", "config/tenants.json",
    ]
    for token in required:
        assert token in text, f"业务视图-v0.3.md 缺少：{token}"


def test_v03_doc_records_honest_limitations():
    text = _read(DOC_V03)
    for token in ("未测", "离线", "未执行真实线上部署", "未真实发起外部 webhook",
                  "真实 chromium 实机走查未执行", "null", "不造数"):
        assert token in text, f"缺少如实口径：{token}"


def test_old_docs_link_to_v03():
    main = _read(DOC_MAIN)
    link = _read(DOC_LINK)
    assert "业务视图-v0.3.md" in main
    assert "v0.3" in main and "tenant" in main and "audit" in main
    assert "业务视图-v0.3.md" in link
    assert "v0.3" in link
    for token in ("share", "tenant", "audit", "打印", "复制摘要", "术语", "tooltip"):
        assert token in link, f"客户只读链接文档缺少 v0.3 说明：{token}"


def test_docs_have_no_real_secret_or_token():
    texts = {
        "v03": _read(DOC_V03),
        "main": _read(DOC_MAIN),
        "link": _read(DOC_LINK),
    }
    patterns = [
        re.compile(r"bs_[A-Za-z0-9_-]{16,}"),          # 真实分享令牌形状
        re.compile(r"\b[0-9a-f]{40,}\b", re.I),        # 长 hex 密钥
        re.compile(r"sk-[A-Za-z0-9]{16,}"),            # API key 形状
        re.compile(r"nsec1[0-9a-z]{20,}", re.I),       # Nostr 私钥
        re.compile(r"HIVE_BUSINESS_SHARE_SECRET\s*=\s*[\"'][A-Za-z0-9_+/-]{8,}[\"']"),
    ]
    for name, text in texts.items():
        for rx in patterns:
            m = rx.search(text)
            assert not m, f"{name} 出现疑似真实密钥/令牌：{m.group(0)[:24]}"
    # 示例里只用占位符
    assert "<分享令牌>" in _read(DOC_LINK) or "<令牌>" in _read(DOC_LINK)
