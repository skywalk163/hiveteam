# -*- coding: utf-8 -*-
"""governance.splits —— 分润角色绑定：角色—agent—OPC—比例四元组与版本化调权。

分润跟角色走，不跟「谁认识谁」走：分润单位不是「合作方 OPC」，而是「agent 在这次任务里
承担的角色」。同一个 OPC 可以持有多个角色，但每个角色必须绑定明确 agent，同一 agent
不能同时绑定两个分润角色。

重要边界：本模块只做**分账规则与计算凭证**（纯标准库、不联网、不持钥、不碰资金）。
真正触发付款/分账（``split.trigger`` / ``payment.trigger``）必须走 T-0911 的
L3 人工双签门禁；本模块不执行任何转账、不接任何支付接口。
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import time
from typing import Any

SPLIT_SCHEMA = "hiveteam.split-plan/v1"
ROLES = ("acquisition", "delivery", "review", "reserve")
DEFAULT_TEMPLATE_BP = {
    "acquisition": 2000,
    "delivery": 5500,
    "review": 1500,
    "reserve": 1000,
}
TOTAL_BP = 10000
SETTLEMENT_OP = "split.trigger"

ROLE_FIELDS = ("role", "agent_pubkey", "opc_pubkey", "share_bp")
HISTORY_FIELDS = ("version", "changes", "reason", "evidence_refs", "approver", "adjusted_at")

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class SplitError(ValueError):
    """分润计划输入/校验不通过。"""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _check_share_bp(value: Any, where: str) -> int:
    if not _is_int(value):
        raise SplitError("%s 必须是整数基点（显式拒绝 bool/float/字符串）：%r" % (where, value))
    if value < 0:
        raise SplitError("%s 不能为负：%r" % (where, value))
    return value


def new_plan(deal_id: str, bindings: dict, *, shares: dict | None = None,
             created_at: int | None = None) -> dict:
    """新建 version=1 分润计划。``bindings`` 必须覆盖全部四个角色。"""
    if not isinstance(deal_id, str) or not deal_id.strip() or len(deal_id) > 64:
        raise SplitError("deal_id 必须是非空字符串且 ≤64 字符")
    if not isinstance(bindings, dict):
        raise SplitError("bindings 必须是对象：{role: {agent_pubkey, opc_pubkey}}")
    unknown = set(bindings) - set(ROLES)
    if unknown:
        raise SplitError("bindings 含未知角色：" + ",".join(sorted(unknown)))
    missing = [r for r in ROLES if r not in bindings]
    if missing:
        raise SplitError("bindings 缺失角色：" + ",".join(missing))

    share_map = dict(DEFAULT_TEMPLATE_BP) if shares is None else shares
    if not isinstance(share_map, dict):
        raise SplitError("shares 必须是 {role: bp} 对象")
    extra_shares = set(share_map) - set(ROLES)
    if extra_shares:
        raise SplitError("shares 含未知角色：" + ",".join(sorted(extra_shares)))
    missing_shares = [r for r in ROLES if r not in share_map]
    if missing_shares:
        raise SplitError("shares 缺失角色：" + ",".join(missing_shares))

    roles = []
    for role in ROLES:
        b = bindings.get(role)
        if not isinstance(b, dict):
            raise SplitError("bindings.%s 必须是对象" % role)
        extra_b = set(b) - {"agent_pubkey", "opc_pubkey"}
        if extra_b:
            raise SplitError("bindings.%s 含未知字段：%s" % (role, ",".join(sorted(extra_b))))
        agent = b.get("agent_pubkey")
        opc = b.get("opc_pubkey")
        if not _is_hex64(agent):
            raise SplitError("%s.agent_pubkey 必须是 64 位小写 hex" % role)
        if not _is_hex64(opc):
            raise SplitError("%s.opc_pubkey 必须是 64 位小写 hex" % role)
        bp = _check_share_bp(share_map.get(role), "%s.share_bp" % role)
        roles.append({
            "role": role,
            "agent_pubkey": agent,
            "opc_pubkey": opc,
            "share_bp": bp,
        })

    created = int(time.time()) if created_at is None else created_at
    if not _is_int(created) or created <= 0:
        raise SplitError("created_at 必须是正整数 Unix 秒")

    plan = {
        "schema": SPLIT_SCHEMA,
        "deal_id": deal_id,
        "version": 1,
        "created_at": created,
        "roles": roles,
        "history": [],
    }
    problems = validate_plan(plan)
    if problems:
        raise SplitError("分润计划不合法：" + "；".join(problems))
    return plan


def validate_plan(plan: Any) -> list[str]:
    """返回问题列表（空 = 合法）。"""
    problems: list[str] = []
    if not isinstance(plan, dict):
        return ["plan 必须是 JSON 对象"]
    if plan.get("schema") != SPLIT_SCHEMA:
        problems.append("schema 必须是 " + SPLIT_SCHEMA)
    deal_id = plan.get("deal_id")
    if not isinstance(deal_id, str) or not deal_id.strip() or len(deal_id) > 64:
        problems.append("deal_id 必须是非空字符串且 ≤64 字符")
    if not _is_int(plan.get("version")) or plan.get("version") <= 0:
        problems.append("version 必须是正整数")
    if not _is_int(plan.get("created_at")) or plan.get("created_at") <= 0:
        problems.append("created_at 必须是正整数")

    roles = plan.get("roles")
    if not isinstance(roles, list) or len(roles) != 4:
        problems.append("roles 必须恰好 4 条")
        roles = roles if isinstance(roles, list) else []
    seen_roles: list[str] = []
    seen_agents: list[str] = []
    total_bp = 0
    for i, row in enumerate(roles):
        if not isinstance(row, dict):
            problems.append("roles[%d] 必须是对象" % i)
            continue
        extra = set(row) - set(ROLE_FIELDS)
        if extra:
            problems.append("roles[%d] 含未知字段：%s" % (i, ",".join(sorted(extra))))
        missing = [k for k in ROLE_FIELDS if k not in row]
        if missing:
            problems.append("roles[%d] 缺字段：%s" % (i, ",".join(missing)))
            continue
        role = row.get("role")
        if role not in ROLES:
            problems.append("roles[%d].role 非法：%r" % (i, role))
        else:
            seen_roles.append(role)
        agent = row.get("agent_pubkey")
        if not _is_hex64(agent):
            problems.append("roles[%d].agent_pubkey 必须是 64 位小写 hex" % i)
        else:
            if agent in seen_agents:
                problems.append("同一 agent_pubkey 不能绑定两个角色：" + agent[:12])
            seen_agents.append(agent)
        opc = row.get("opc_pubkey")
        if not _is_hex64(opc):
            problems.append("roles[%d].opc_pubkey 必须是 64 位小写 hex" % i)
        bp = row.get("share_bp")
        if not _is_int(bp) or bp < 0:
            problems.append("roles[%d].share_bp 必须是非负整数" % i)
        else:
            total_bp += bp
    if len(roles) == 4:
        if len(seen_roles) != 4 or set(seen_roles) != set(ROLES):
            problems.append("roles 必须四项角色不重不漏（实际：%s）" % ",".join(seen_roles))
        if total_bp != TOTAL_BP:
            problems.append("share_bp 总和必须等于 %d（实际 %d）" % (TOTAL_BP, total_bp))

    history = plan.get("history")
    if not isinstance(history, list):
        problems.append("history 必须是列表")
    else:
        for i, h in enumerate(history):
            if not isinstance(h, dict):
                problems.append("history[%d] 必须是对象" % i)
                continue
            extra = set(h) - set(HISTORY_FIELDS)
            if extra:
                problems.append("history[%d] 含未知字段：%s" % (i, ",".join(sorted(extra))))
            missing = [k for k in HISTORY_FIELDS if k not in h]
            if missing:
                problems.append("history[%d] 缺字段：%s" % (i, ",".join(missing)))
                continue
            if not _is_int(h.get("version")) or h.get("version") <= 0:
                problems.append("history[%d].version 必须是正整数" % i)
            if not isinstance(h.get("changes"), dict) or not h.get("changes"):
                problems.append("history[%d].changes 必须是非空对象" % i)
            if not isinstance(h.get("reason"), str) or not h.get("reason").strip():
                problems.append("history[%d].reason 必须是非空字符串" % i)
            refs = h.get("evidence_refs")
            if not isinstance(refs, list) or not refs \
                    or any(not isinstance(x, str) or not x.strip() for x in refs):
                problems.append("history[%d].evidence_refs 必须是非空字符串列表" % i)
            if not _is_hex64(h.get("approver")):
                problems.append("history[%d].approver 必须是 64 位小写 hex" % i)
            if not _is_int(h.get("adjusted_at")) or h.get("adjusted_at") <= 0:
                problems.append("history[%d].adjusted_at 必须是正整数" % i)
    return problems


def adjust_plan(plan: dict, changes: dict, *, reason: str,
                evidence_refs: list, approver: str,
                adjusted_at: int | None = None) -> dict:
    """带证据版本化调权：返回深拷贝的新版本计划，不原地修改旧计划。"""
    problems = validate_plan(plan)
    if problems:
        raise SplitError("旧计划不合法：" + "；".join(problems))
    if not isinstance(changes, dict) or not changes:
        raise SplitError("changes 必须是非空对象：{role: new_share_bp}")
    role_names = {r["role"] for r in plan["roles"]}
    for role, bp in changes.items():
        if role not in ROLES or role not in role_names:
            raise SplitError("只能调整已有角色：%r" % (role,))
        _check_share_bp(bp, "changes.%s" % role)
    if not isinstance(reason, str) or not reason.strip():
        raise SplitError("reason 必须是非空字符串（无理由不许调权）")
    if not isinstance(evidence_refs, list) or not evidence_refs:
        raise SplitError("evidence_refs 必须是非空列表（无证据不许调权）")
    for ref in evidence_refs:
        if not isinstance(ref, str) or not ref.strip():
            raise SplitError("evidence_refs 每条必须是非空字符串")
    if not _is_hex64(approver):
        raise SplitError("approver 必须是 64 位小写 hex")
    ts = int(time.time()) if adjusted_at is None else adjusted_at
    if not _is_int(ts) or ts <= 0:
        raise SplitError("adjusted_at 必须是正整数")

    new_plan = copy.deepcopy(plan)
    for row in new_plan["roles"]:
        if row["role"] in changes:
            row["share_bp"] = changes[row["role"]]
    if sum(r["share_bp"] for r in new_plan["roles"]) != TOTAL_BP:
        raise SplitError("调整后 share_bp 总和必须仍等于 %d" % TOTAL_BP)

    new_version = int(plan["version"]) + 1
    entry = {
        "version": new_version,
        "changes": copy.deepcopy(changes),
        "reason": reason,
        "evidence_refs": list(evidence_refs),
        "approver": approver,
        "adjusted_at": ts,
    }
    new_plan["version"] = new_version
    new_plan["history"] = copy.deepcopy(plan["history"]) + [entry]
    problems = validate_plan(new_plan)
    if problems:
        raise SplitError("调整后计划不合法：" + "；".join(problems))
    return new_plan


def compute_allocation(plan: dict, base_amount_minor: int) -> dict:
    """按最大余数法（Hamilton）试算分配；不执行任何转账。"""
    if isinstance(base_amount_minor, bool) or not isinstance(base_amount_minor, int):
        raise SplitError("base_amount_minor 必须是非负整数（拒绝 bool/float/字符串）")
    if base_amount_minor < 0:
        raise SplitError("base_amount_minor 不能为负")
    problems = validate_plan(plan)
    if problems:
        raise SplitError("分润计划不合法：" + "；".join(problems))

    by_role = {r["role"]: r for r in plan["roles"]}
    amounts: dict[str, int] = {}
    remainders: list[tuple[int, int, str]] = []
    allocated = 0
    for idx, role in enumerate(ROLES):
        bp = by_role[role]["share_bp"]
        q, rem = divmod(base_amount_minor * bp, TOTAL_BP)
        amounts[role] = q
        allocated += q
        remainders.append((-rem, idx, role))
    leftover = base_amount_minor - allocated
    remainders.sort()
    for i in range(leftover):
        role = remainders[i][2]
        amounts[role] += 1

    lines = []
    for role in ROLES:
        row = by_role[role]
        lines.append({
            "role": role,
            "agent_pubkey": row["agent_pubkey"],
            "opc_pubkey": row["opc_pubkey"],
            "share_bp": row["share_bp"],
            "amount_minor": amounts[role],
        })
    return {
        "deal_id": plan["deal_id"],
        "version": plan["version"],
        "base_amount_minor": base_amount_minor,
        "lines": lines,
        "total_minor": sum(x["amount_minor"] for x in lines),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m governance.splits",
        description="分润角色绑定：校验计划 / 试算分配（不碰真实资金）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="校验分润计划 JSON")
    v.add_argument("--file", required=True)
    v.add_argument("--json", action="store_true", dest="as_json")
    c = sub.add_parser("calc", help="按计划试算分配")
    c.add_argument("--file", required=True)
    c.add_argument("--base-minor", required=True, type=int)
    c.add_argument("--json", action="store_true", dest="as_json")
    return parser


def _load_plan_file(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main(argv=None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        plan = _load_plan_file(args.file)
    except (OSError, ValueError) as exc:
        sys.stderr.write("读取计划文件失败：%s\n" % exc)
        return 2

    if args.cmd == "validate":
        problems = validate_plan(plan)
        if args.as_json:
            sys.stdout.write(json.dumps(
                {"ok": not problems, "problems": problems}, ensure_ascii=False) + "\n")
        else:
            if problems:
                sys.stdout.write("INVALID\n" + "\n".join("- " + p for p in problems) + "\n")
            else:
                sys.stdout.write("OK %s v%s\n" % (plan.get("deal_id"), plan.get("version")))
        return 0 if not problems else 1

    if args.cmd == "calc":
        try:
            result = compute_allocation(plan, args.base_minor)
        except SplitError as exc:
            if args.as_json:
                sys.stdout.write(json.dumps(
                    {"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n")
            else:
                sys.stderr.write("错误：%s\n" % exc)
            return 1
        if args.as_json:
            sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        else:
            for line in result["lines"]:
                sys.stdout.write("%-12s %6d bp  %d\n" % (
                    line["role"], line["share_bp"], line["amount_minor"]))
            sys.stdout.write("total_minor=%d\n" % result["total_minor"])
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())