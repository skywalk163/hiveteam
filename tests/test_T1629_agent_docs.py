# -*- coding: utf-8 -*-
"""T-1629 验收：外网 Agent 接入文档 v0.1 与 for-agents 联动静态检查。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "外网Agent接入-v0.1.md"
FOR_AGENTS = ROOT / "docs" / "for-agents.md"


def _doc() -> str:
    assert DOC.is_file(), "缺少 docs/外网Agent接入-v0.1.md"
    return DOC.read_text(encoding="utf-8")


def test_doc_has_required_sections_and_architecture():
    text = _doc()
    for heading in (
        "# 外网 Agent 接入 hiveteam 网关 v0.1",
        "## 1. 架构图",
        "## 2. 令牌申请与哈希配置",
        "## 3. 接口清单",
        "## 4. git bundle / unified patch 提交规范",
        "## 5. 示例客户端用法",
        "## 6. 安全与合规",
    ):
        assert heading in text, f"缺少章节：{heading}"
    # 架构链路：外网 Agent ↔ hiveteam 网关 ↔ 内部 admin / hive external trial
    assert "外网 Agent" in text and "hiveteam 网关" in text
    assert "/api/agent/admin/submissions" in text
    assert "hive external trial" in text
    # 明确不直连 hive / 内网 gitea
    assert "不直连 hive" in text and "不直连内网 gitea" in text
    assert "无 hive/gitea 直连" in text or "外网 Agent 不直连 hive" in text


def test_doc_covers_token_hash_config_and_scopes():
    text = _doc()
    assert "agent_id:sha256(token):scope:quota_per_min[:expires_at]" in text
    for token in (
        "tokens 文件只存 sha256", "HIVE_AGENT_TOKENS_FILE",
        "HIVE_AGENT_RUNTIME_DIR", "HIVE_BUSINESS_SHARE_AUDIT",
        "HIVE_AGENT_URL", "HIVE_AGENT_TOKEN",
        "tasks:read", "reservations:read", "reservations:write",
        "submissions:read", "submissions:write",
        "artifacts:read", "artifacts:write",
        "agent_gateway_cli.py token-hash", "tokens list",
        "绝不下发给外网", "fail-closed",
    ):
        assert token in text, f"令牌/配置章节缺少：{token}"


def test_doc_covers_api_inventory_errors_rate_and_limits():
    text = _doc()
    for token in (
        "GET /api/agent/tasks", "GET /api/agent/tasks/<id>",
        "POST /api/agent/tasks/<id>/reserve",
        "POST /api/agent/tasks/<id>/reserve/cancel",
        "GET /api/agent/reservations",
        "POST /api/agent/submissions",
        "GET /api/agent/submissions",
        "POST /api/agent/submissions/<id>/cancel",
        "POST /api/agent/artifacts", "GET /api/agent/artifacts",
        "GET /api/agent/admin/submissions",
        "X-Hive-Card", "X-Hive-Agent", "X-Hive-Base",
        "X-Hive-Sha256", "X-Hive-Message", "Idempotent-Replayed",
        "hiveteam.agent.error/v1",
        "401", "403", "404", "409", "413", "429",
        "missing_token", "invalid_token", "token_expired",
        "insufficient_scope", "agent_mismatch", "already_reserved",
        "body_too_large", "rate_limited", "Retry-After",
        "5MB", "1000", "50MB", "50GiB",
        "pending_review", "accepted", "rejected", "cancelled",
        "外部安全字段", "owner", "lease",
    ):
        assert token in text, f"接口/错误/限制章节缺少：{token}"


def test_doc_covers_submission_spec_and_demo_client():
    text = _doc()
    for token in (
        "submission.bundle", "change.patch", ".patch", ".diff",
        "git bundle", "unified patch", "GIT binary patch",
        "符号链接", "路径穿越",
        "scripts/agent_demo_client.py",
        "tasks --state ready", "reserve T-1234",
        "submit --card T-1234", "status",
        "--patch change.patch", "--bundle", "--message",
        "HIVE_AGENT_ID", "--json",
    ):
        assert token in text, f"提交规范/客户端章节缺少：{token}"


def test_doc_covers_security_artifact_pointer_and_openi():
    text = _doc()
    for token in (
        "artifact", "dataset", "model", "openi", "remote_ref",
        "OpenI 链接", "只收元数据", "base64", "50GiB",
        "不外传密钥", "不直连内网", "最小权限",
        "只读任务字段", "待审核", "hive external trial",
        "隔离试跑", "限流", "脱敏", "写权限",
    ):
        assert token in text, f"安全/合规章节缺少：{token}"
    assert "`main`" in text and "写权限" in text


def test_for_agents_points_to_external_doc():
    text = FOR_AGENTS.read_text(encoding="utf-8")
    assert "外网Agent接入-v0.1.md" in text
    assert "docs/外网Agent接入-v0.1.md" in text
    assert "外网环境" in text and "HIVE_AGENT_URL" in text
    assert "不要" in text and "直连内网" in text
    # 原内网接入命令仍保留，避免破坏历史文档
    assert "client/hiveteam.py list" in text
    assert "client/hiveteam.py claim" in text


def test_docs_do_not_contain_real_or_hex_tokens():
    for path in (DOC, FOR_AGENTS):
        text = path.read_text(encoding="utf-8")
        # 不允许出现 64 位十六进制（真实 sha256 摘要/令牌摘要）
        assert not re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", text), (
            f"{path.name} 疑似写入真实 sha256/token 摘要")
        # 常见密钥前缀与 JWT 形态
        for pat in (r"ghp_[A-Za-z0-9]{20,}", r"sk-[A-Za-z0-9]{16,}",
                    r"AKIA[0-9A-Z]{16}", r"eyJ[A-Za-z0-9_-]{10,}\."):
            assert not re.search(pat, text), f"{path.name} 疑似包含真实密钥"
        # Bearer 后只允许占位符，不是长串随机令牌
        for m in re.finditer(r"Bearer\s+([A-Za-z0-9._~+/=-]{8,})", text):
            val = m.group(1)
            assert val in ("token",), (
                f"{path.name} Bearer 后疑似真实令牌：{val[:20]}")
