#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对外投影白名单（T-0755）：默认不公开。

规定：
  * `PUBLIC_CARD_FIELDS` 是唯一允许出现在列表接口的字段集；
  * `PUBLIC_CARD_DETAIL_FIELDS` 是单卡详情额外允许的字段；
  * 不在名单里的卡面字段一律丢弃（新增字段默认不可见，必须改这里并写理由）；
  * 投影结果再跑一遍 `assert_public()`：命中绝对路径 / 内网 IP / 机器名 /
    疑似密钥就直接抛错（fail closed，不静默替换成空串）。

这样做的原因：以前是「代码里挑字段」，`_card_detail` 直接把整张卡 dict 丢出去，
卡面每加一个内部字段就自动外泄一次。默认拒绝比逐字段脱敏可靠。

理由：为什么 `summary` 不直接公开？它是自由文本，可能带开发机路径和账户名。
详情里给 `result_summary`，经 `sanitize_text()` 洗过；原始 `summary` 不外发。
"""

from __future__ import annotations

import hashlib
import os
import re

# 列表接口字段（web/dashboard.html 与 /api/summary 已依赖这些键）
PUBLIC_CARD_FIELDS = (
    "id",
    "task_ref",
    "title",
    "state",
    "owner",
    "priority",
    "repo",
    "series",
    "updated_at",
    "finished_at",
    "open",
    "difficulty",
    "domain",
    "est_hours",
    "reward_rep",
    "complexity",
    # FDE 业务视图 / Discovery 徽章所需（T-1380）：只透出看板与业务视图要用的
    # 4 个字段。自由文本（business_outcome / demo_ref / blocked_reason）在
    # project_card 里先过 sanitize_text()，避免一条内网路径把整卡打成
    # projection_skipped；discovery_status 是固定枚举。
    "discovery_status",
    "business_outcome",
    "demo_ref",
    "blocked_reason",
)

# FDE 字段：有值才出现在投影里（老卡/未声明 FDE 的卡一个键都不加）
FDE_PUBLIC_FIELDS = (
    "discovery_status",
    "business_outcome",
    "demo_ref",
    "blocked_reason",
)

# 单卡详情额外字段（顺序即前端可读顺序）
PUBLIC_CARD_DETAIL_EXTRA = (
    "paths",
    "needs",
    "verify",
    "depends_on",
    "timeout_minutes",
    "created",
    "claim_agent",
    "result_agent",
    "commit",
    "result",
    "result_summary",
    "evidence_summary",
    "detail_truncated",
)

DEFAULT_INTERNAL_NAMES = (
    "skywalk",
    "doubao-win",
    "doubao-win10",
    "scnet-win",
    "workbuddy",
    "fb98-dsh",
    "fb88-dsh",
    "mac-trae",
    "trae-win",
)

# 值里出现就不该外发的形状
_VALUE_PATTERNS = (
    (re.compile(r"(?<![\w.-])/(?:home|Users|root)/"), "用户主目录绝对路径"),
    (re.compile(r"\b[A-Za-z]:\\"), "Windows 绝对路径"),
    (re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), "内网地址"),
    (re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "内网地址"),
    (re.compile(r"\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b"), "内网地址"),
    (re.compile(r"\bnsec1[0-9a-z]{20,}\b", re.I), "Nostr 私钥"),
)

_SECRET_KEY_RE = re.compile(r"(?:secret|private|passwd|password|token|nsec|_key$|keyfile)", re.I)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class PublicLeakError(ValueError):
    """投影结果里出现了不该公开的内容。"""


def internal_names() -> tuple:
    raw = os.environ.get("HIVE_INTERNAL_NAMES", "").strip()
    if not raw:
        return DEFAULT_INTERNAL_NAMES
    return tuple(x.strip() for x in raw.split(",") if x.strip())


def _default_mask(value: str) -> str:
    """没有 dashboard 的盐时用的稳定假名（同一输入永远同一代号）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    digest = hashlib.blake2b(text.encode("utf-8"), digest_size=8).hexdigest()
    return "agent-" + digest[:6]


def sanitize_text(text, mask=None) -> str:
    """把自由文本里的路径 / 内网地址 / 机器名替换成占位符。"""
    out = str(text or "")
    for pattern, _label in _VALUE_PATTERNS:
        out = pattern.sub("[已脱敏]", out)
    for name in internal_names():
        if len(name) >= 4:
            out = re.sub(r"(?<![\w.-])%s(?![\w.-])" % re.escape(name), "[已脱敏]", out)
    return out[:2000]


def assert_public(value, path="") -> None:
    """递归扫描，发现不该外发的内容就抛 PublicLeakError。"""
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key)
            here = "%s.%s" % (path, key_text) if path else key_text
            if _SECRET_KEY_RE.search(key_text) and isinstance(item, str) and _HEX64_RE.match(item):
                raise PublicLeakError("%s 看起来是密钥（64 位 hex）" % here)
            assert_public(item, here)
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            assert_public(item, "%s[%d]" % (path, index))
        return
    if not isinstance(value, str):
        return
    for pattern, label in _VALUE_PATTERNS:
        if pattern.search(value):
            raise PublicLeakError("%s 含%s：%s" % (path or "$", label, value[:80]))
    for name in internal_names():
        if len(name) >= 4 and re.search(r"(?<![\w.-])%s(?![\w.-])" % re.escape(name), value):
            raise PublicLeakError("%s 含内部机器名：%s" % (path or "$", value[:80]))


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def evidence_summary(card: dict) -> dict:
    """从卡面 evidence / result 折叠出可公开的证据摘要（不含日志正文）。"""
    evidence = card.get("evidence") if isinstance(card.get("evidence"), dict) else {}
    checks = []
    for item in evidence.get("verify") or card.get("verify") or []:
        if isinstance(item, dict) and item.get("cmd"):
            checks.append({"cmd": str(item["cmd"])[:200], "code": _as_int(item.get("code")) or 0})
    out = {}
    commit = str(evidence.get("commit") or card.get("commit") or "").strip()
    if commit:
        out["commit"] = commit[:40]
    diffstat = evidence.get("diffstat") if isinstance(evidence.get("diffstat"), dict) else {}
    files = _as_int(diffstat.get("files")) if diffstat else _as_int(card.get("changed_files_count"))
    if files is not None:
        out["files"] = files
    added = _as_int(diffstat.get("added")) if diffstat else _as_int(card.get("changed_lines_added"))
    removed = _as_int(diffstat.get("removed")) if diffstat else _as_int(card.get("changed_lines_removed"))
    if added is not None:
        out["added"] = added
    if removed is not None:
        out["removed"] = removed
    if checks:
        out["verify"] = checks
    if card.get("audit_verdict"):
        out["audit"] = str(card["audit_verdict"])[:16]
    reverts = _as_int(card.get("revert_count"))
    if reverts is not None:
        out["reverts"] = reverts
    return out


def project_card(card: dict, *, detail: bool = False, mask=None) -> dict:
    """把一张 hive 卡投影成对外结构；未知字段一律丢弃。"""
    if not isinstance(card, dict):
        raise TypeError("card 必须是 dict")
    mask_fn = mask or _default_mask
    fields = PUBLIC_CARD_FIELDS + (PUBLIC_CARD_DETAIL_EXTRA if detail else ())
    out: dict = {}
    for field in fields:
        if field == "owner":
            out["owner"] = mask_fn(card.get("owner"))
            continue
        if field == "claim_agent":
            out["claim_agent"] = mask_fn(card.get("claim_agent"))
            continue
        if field == "result_agent":
            out["result_agent"] = mask_fn(card.get("result_agent"))
            continue
        if field == "result_summary":
            text = card.get("result_summary") or card.get("summary") or ""
            if text:
                out["result_summary"] = sanitize_text(text)
            continue
        if field == "evidence_summary":
            summary = evidence_summary(card)
            if summary:
                out["evidence_summary"] = summary
            continue
        if field == "state":
            out["state"] = str(card.get("state") or "unknown").strip().lower()
            continue
        if field == "task_ref":
            ref = str(card.get("task_ref") or "").strip()
            if ref:
                out["task_ref"] = ref
            continue
        if field in FDE_PUBLIC_FIELDS:
            raw = card.get(field)
            if raw is None:
                continue
            if field == "discovery_status":
                value = str(raw).strip()
            else:
                value = sanitize_text(raw).strip()
            if value:
                out[field] = value
            continue
        if field in card and card[field] is not None:
            out[field] = card[field]
    assert_public(out)
    return out
