# -*- coding: utf-8 -*-
"""governance.permissions —— Agent 权限分层刹车（L1/L2/L3 + 人工双签，fail-closed）。

OPC 可以把文件系统权限交给 agent，但法律上不会因此多出一个责任主体：
**权限可以下放，责任不能下放**。本模块按「动作可逆性」把日常操作切成三档：

  * ``L1_execute``        执行级：可逆、无外部后果，自动放行；
  * ``L2_draft_approval`` 草稿级：agent 可准备，需 1 个已配置人钥签名审批才允许执行；
  * ``L3_human_dual``     人工双签：需 2 个**不同**人钥签名审批才允许执行。

硬规矩：
  1. 未登记操作一律按 L3 处理（fail-closed），不许默认放行；
  2. 审批人必须在 ``config.human_pubkeys`` 里——执行动作的 agent 钥不能当审批人；
  3. 审批只绑定 ``op + action_digest``，调用方必须传**真实动作内容的哈希**；
  4. 本模块纯标准库、不联网、不持长期密钥；签名复用 ``comms.keys`` 的 BIP340，
     不引入第二套密码学。

只做门禁判定，不执行任何真实付款/分账动作。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets as _secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from comms import keys

CONFIG_SCHEMA = "hiveteam.agent-permissions/v1"
APPROVAL_SCHEMA = "hiveteam.permission-approval/v1"

TIER_EXECUTE = "L1_execute"
TIER_DRAFT = "L2_draft_approval"
TIER_DUAL = "L3_human_dual"
TIERS = (TIER_EXECUTE, TIER_DRAFT, TIER_DUAL)

#: 每档需要几个「不同人钥」的有效审批。
REQUIRED_APPROVALS = {
    TIER_EXECUTE: 0,
    TIER_DRAFT: 1,
    TIER_DUAL: 2,
}

#: 默认操作表：必须逐项写明，不允许只写示例。
DEFAULT_OPERATIONS = {
    # L1：工作区内的可逆动作
    "workspace.read": TIER_EXECUTE,
    "workspace.write": TIER_EXECUTE,
    "draft.create": TIER_EXECUTE,
    "test.run": TIER_EXECUTE,
    "research.run": TIER_EXECUTE,
    "doc.write": TIER_EXECUTE,
    "artifact.draft": TIER_EXECUTE,
    # L2：对外可见，需 1 个人钥按下「发送」
    "deliverable.send": TIER_DRAFT,
    "channel.publish": TIER_DRAFT,
    "completion.claim": TIER_DRAFT,
    "merge.request": TIER_DRAFT,
    # L3：不可逆 / 涉及资金与承诺，人工双签
    "quote.submit": TIER_DUAL,
    "order.confirm": TIER_DUAL,
    "scope.change": TIER_DUAL,
    "payment.trigger": TIER_DUAL,
    "split.trigger": TIER_DUAL,
    "contract.sign": TIER_DUAL,
}

DEFAULT_APPROVAL_TTL = 3600

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SIG_RE = re.compile(r"^[0-9a-f]{128}$")
_NONCE_RE = re.compile(r"^[0-9a-f]{32}$")
_OP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class PermissionError_(ValueError):
    """权限配置/凭证构建阶段的不合规输入。"""


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _is_int(value: Any) -> bool:
    # bool 是 int 子类，必须显式排除
    return isinstance(value, int) and not isinstance(value, bool)


def _default_operations() -> dict:
    return dict(DEFAULT_OPERATIONS)


def default_config() -> dict:
    """默认配置：无人钥 + 默认操作表（未配置人钥时 L2/L3 一律拒）。"""
    return {
        "schema": CONFIG_SCHEMA,
        "human_pubkeys": [],
        "operations": _default_operations(),
        "approval_ttl": DEFAULT_APPROVAL_TTL,
    }


def _governance_dir(root=None) -> Path:
    env = os.environ.get("HIVE_GOVERNANCE_DIR")
    if env:
        return Path(env).expanduser()
    base = Path(root) if root else Path(__file__).resolve().parents[1]
    return base / "governance"


def load_config(path=None, root=None) -> dict:
    """读配置；文件缺失或损坏时返回默认配置（fail-closed：无人钥）。

    文件里 ``operations`` 可只写覆盖项，其余沿用 ``DEFAULT_OPERATIONS``。
    """
    cfg_path = Path(path) if path else (_governance_dir(root) / "permissions.json")
    default = default_config()
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return default
    try:
        data = json.loads(text)
    except ValueError:
        return default
    if not isinstance(data, dict):
        return default
    merged = default
    merged["schema"] = data.get("schema", CONFIG_SCHEMA)
    if isinstance(data.get("human_pubkeys"), list):
        merged["human_pubkeys"] = list(data["human_pubkeys"])
    if isinstance(data.get("operations"), dict):
        ops = default_config()["operations"]
        ops.update(data["operations"])
        merged["operations"] = ops
    if "approval_ttl" in data:
        merged["approval_ttl"] = data["approval_ttl"]
    return merged


def validate_config(data) -> list[str]:
    """结构校验；返回问题列表（空列表 = 合法）。"""
    problems: list[str] = []
    if not isinstance(data, dict):
        return ["config 必须是 JSON 对象"]
    if data.get("schema") != CONFIG_SCHEMA:
        problems.append("schema 必须是 " + CONFIG_SCHEMA)
    pks = data.get("human_pubkeys")
    if not isinstance(pks, list):
        problems.append("human_pubkeys 必须是数组")
    else:
        seen = set()
        for i, pk in enumerate(pks):
            if not _is_hex64(pk):
                problems.append("human_pubkeys[%d] 必须是 64 位小写 hex" % i)
                continue
            if pk in seen:
                problems.append("human_pubkeys 重复：" + pk[:12])
            seen.add(pk)
    ops = data.get("operations")
    if not isinstance(ops, dict) or not ops:
        problems.append("operations 必须是非空对象")
    else:
        for op, tier in ops.items():
            if not isinstance(op, str) or not _OP_RE.match(op):
                problems.append("操作名不合法：" + repr(op))
                continue
            if tier not in TIERS:
                problems.append("操作 %s 的档位非法：%r" % (op, tier))
    ttl = data.get("approval_ttl")
    if not _is_int(ttl) or ttl <= 0:
        problems.append("approval_ttl 必须是正整数")
    return problems


def tier_for(op: str, config: dict | None = None) -> str:
    """某操作所处档位。未登记/配置非法一律返回 L3（fail-closed）。"""
    if not isinstance(op, str) or not op:
        return TIER_DUAL
    cfg = config if isinstance(config, dict) else {}
    ops = cfg.get("operations")
    if isinstance(ops, dict) and op in ops:
        tier = ops.get(op)
        return tier if tier in TIERS else TIER_DUAL
    tier = DEFAULT_OPERATIONS.get(op)
    return tier if tier in TIERS else TIER_DUAL


def _approval_payload(approval: dict) -> dict:
    """签名覆盖的字段（canonical JSON 的输入）。"""
    return {
        "schema": approval.get("schema"),
        "op": approval.get("op"),
        "action_digest": approval.get("action_digest"),
        "approver": approval.get("approver"),
        "issued_at": approval.get("issued_at"),
        "ttl": approval.get("ttl"),
        "nonce": approval.get("nonce"),
    }


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def action_digest_of(action: Any) -> str:
    """计算动作内容的 digest（64 位小写 hex）：canonical JSON 的 sha256。

    审批必须绑定**真实动作内容**（如待发送交付物/合入请求），不要传固定常量。
    """
    return hashlib.sha256(_canonical_bytes(action)).hexdigest()


def build_approval(*, op: str, action_digest: str, approver_secret: str,
                   issued_at: int | None = None, ttl: int | None = None) -> dict:
    """构造一条人钥签名审批凭证。"""
    if not isinstance(op, str) or not _OP_RE.match(op):
        raise PermissionError_("op 不合法：" + repr(op))
    if not _is_hex64(action_digest):
        raise PermissionError_("action_digest 必须是 64 位小写 hex")
    issued = int(time.time()) if issued_at is None else issued_at
    if not _is_int(issued) or issued < 0:
        raise PermissionError_("issued_at 必须是非负整数")
    eff_ttl = DEFAULT_APPROVAL_TTL if ttl is None else ttl
    if not _is_int(eff_ttl) or eff_ttl <= 0:
        raise PermissionError_("ttl 必须是正整数")
    try:
        approver = keys.pubkey_from_secret(approver_secret)
    except Exception as exc:
        raise PermissionError_("approver_secret 不是合法私钥") from exc
    approval = {
        "schema": APPROVAL_SCHEMA,
        "op": op,
        "action_digest": action_digest,
        "approver": approver,
        "issued_at": issued,
        "ttl": eff_ttl,
        "nonce": _secrets.token_hex(16),
    }
    approval["sig"] = keys.bip340_sign(
        approver_secret, hashlib.sha256(_canonical_bytes(_approval_payload(approval))).digest())
    return approval


def verify_approval(approval: dict, *, op: str, action_digest: str,
                    config: dict | None = None, now=None) -> tuple[bool, str]:
    """校验一条审批；返回 (ok, reason)。reason 为 "ok" 或明确拒绝码。"""
    if not isinstance(approval, dict):
        return False, "malformed_approval"
    if approval.get("schema") != APPROVAL_SCHEMA:
        return False, "malformed_approval"
    required = ("op", "action_digest", "approver", "issued_at", "ttl", "nonce", "sig")
    if any(k not in approval for k in required):
        return False, "malformed_approval"
    if not isinstance(approval.get("op"), str):
        return False, "malformed_approval"
    if not _is_hex64(approval.get("action_digest")):
        return False, "malformed_approval"
    if not _is_hex64(approval.get("approver")):
        return False, "malformed_approval"
    if not _is_int(approval.get("issued_at")) or not _is_int(approval.get("ttl")) \
            or approval.get("ttl") <= 0:
        return False, "malformed_approval"
    if not isinstance(approval.get("nonce"), str) or not _NONCE_RE.match(approval["nonce"]):
        return False, "malformed_approval"
    if not isinstance(approval.get("sig"), str) or not _SIG_RE.match(approval["sig"]):
        return False, "malformed_approval"

    cfg = config if isinstance(config, dict) else default_config()
    humans = cfg.get("human_pubkeys")
    humans = set(p for p in humans if isinstance(p, str)) if isinstance(humans, list) else set()
    if approval["approver"] not in humans:
        return False, "approver_not_human"
    if approval["op"] != op:
        return False, "op_mismatch"
    if approval["action_digest"] != action_digest:
        return False, "digest_mismatch"

    now_ts = int(time.time()) if now is None else now
    if not _is_int(now_ts) and not isinstance(now_ts, float):
        return False, "malformed_approval"
    configured_ttl = cfg.get("approval_ttl")
    cap_ttl = configured_ttl if _is_int(configured_ttl) and configured_ttl > 0 \
        else DEFAULT_APPROVAL_TTL
    eff_ttl = min(int(approval["ttl"]), cap_ttl)
    if float(now_ts) > float(approval["issued_at"]) + float(eff_ttl):
        return False, "expired"

    digest = hashlib.sha256(_canonical_bytes(_approval_payload(approval))).digest()
    if not keys.bip340_verify(approval["approver"], digest, approval["sig"]):
        return False, "bad_signature"
    return True, "ok"


@dataclass
class Decision:
    allowed: bool
    tier: str
    required: int
    valid_approvers: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "tier": self.tier,
            "required": self.required,
            "valid_approvers": list(self.valid_approvers),
            "reason": self.reason,
        }


def decide(op: str, *, action_digest: str = "", approvals: Iterable = (),
           config: dict | None = None, now=None) -> Decision:
    """按档位判定是否放行。同一人重复签只算 1 个有效审批。"""
    cfg = config if isinstance(config, dict) else load_config()
    tier = tier_for(op, cfg)
    required = REQUIRED_APPROVALS[tier]
    if required == 0:
        return Decision(True, tier, 0, [], "auto_allowed")

    valid: list[str] = []
    seen = set()
    raws = list(approvals or [])
    for approval in raws:
        ok, _reason = verify_approval(
            approval, op=op, action_digest=action_digest, config=cfg, now=now)
        if not ok:
            continue
        approver = approval["approver"]
        if approver in seen:
            continue
        seen.add(approver)
        valid.append(approver)
    if len(valid) >= required:
        reason = "dual_approved" if required >= 2 else "approved"
        return Decision(True, tier, required, valid, reason)
    if not raws:
        reason = "approvals_required"
    else:
        reason = "insufficient_approvals"
    return Decision(False, tier, required, valid, reason)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m governance.permissions",
        description="Agent 权限分层刹车：判定某操作是否允许执行（不执行动作本身）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check", help="检查某操作是否放行")
    check.add_argument("--op", required=True, help="操作名，如 deliverable.send")
    check.add_argument("--action-digest", default="",
                       help="动作内容的 64 位小写 hex 摘要")
    check.add_argument("--approval", action="append", default=[],
                       help="审批凭证 JSON 文件（可重复）")
    check.add_argument("--config", default=None, help="权限配置 JSON 路径")
    check.add_argument("--json", action="store_true", dest="as_json",
                       help="输出 JSON")
    return parser


def _load_approval_file(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError("审批文件必须是 JSON 对象")
    return data


def main(argv=None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if args.cmd != "check":
        return 2

    try:
        if args.config:
            cfg = load_config(args.config)
        else:
            cfg = load_config()
        problems = validate_config(cfg)
        if problems:
            sys.stderr.write("配置非法：" + "；".join(problems) + "\n")
            return 2
        if args.action_digest and not _is_hex64(args.action_digest):
            sys.stderr.write("--action-digest 必须是 64 位小写 hex\n")
            return 2
        approvals = []
        for path in args.approval or []:
            try:
                approvals.append(_load_approval_file(path))
            except (OSError, ValueError) as exc:
                sys.stderr.write("读取审批文件失败 %s：%s\n" % (path, exc))
                return 2
        decision = decide(args.op, action_digest=args.action_digest,
                          approvals=approvals, config=cfg)
    except Exception as exc:  # 参数/配置类错误统一退出码 2
        sys.stderr.write("错误：%s\n" % exc)
        return 2

    if args.as_json:
        sys.stdout.write(json.dumps(decision.to_dict(), ensure_ascii=False) + "\n")
    else:
        sys.stdout.write("%s op=%s tier=%s required=%d valid=%d reason=%s\n" % (
            "ALLOW" if decision.allowed else "DENY", args.op, decision.tier,
            decision.required, len(decision.valid_approvers), decision.reason))
    return 0 if decision.allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())