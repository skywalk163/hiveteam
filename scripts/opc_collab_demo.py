# -*- coding: utf-8 -*-
"""OPC-Agent 协作四件套端到端演示（T-0915）。

一条离线命令串起：
  1) governance.permissions  权限分层刹车（L1 放行 / L2 单人钥 / L3 双人钥）
  2) comms.collab            跨 OPC 签名协作频道（dispatch → delivery → change）
  3) comms.onboarding        只读协作起步（外部派单人工审批后才派给 Worker）
  4) governance.splits       分润角色绑定（四角色 + 证据化调权 + split.trigger 门禁）

约束：全程离线，只用 keys.generate_secret() 运行时临时钥，不写盘、不联网、
不碰真实资金，不输出任何私钥。仅返回门禁/台账判定结果。

用法：
    python scripts/opc_collab_demo.py            # 人读步骤表
    python scripts/opc_collab_demo.py --json     # 机器可读 JSON 摘要

退出码：0 成功；1 任一步骤断言失败；2 模块缺失或接口不一致。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BASE_AMOUNT_MINOR = 100000  # 1000.00 元（演示用整数分，不做真实转账）


def _load_modules():
    """导入四个前置模块；缺失或不一致时抛出 ImportError 信息。"""
    try:
        from comms import collab as C
        from comms import envelope as E
        from comms import keys
        from comms import onboarding as O
        from governance import permissions as P
        from governance import splits as S
    except Exception as exc:  # ImportError / SyntaxError / 依赖损坏
        raise ImportError(str(exc)) from exc

    required = {
        "P": (P, ("CONFIG_SCHEMA", "TIER_EXECUTE", "TIER_DRAFT", "TIER_DUAL",
                  "DEFAULT_OPERATIONS", "validate_config", "tier_for",
                  "action_digest_of", "build_approval", "decide")),
        "C": (C, ("GENESIS", "new_thread_id", "build_event", "CollabLedger",
                  "audit_events")),
        "O": (O, ("ReadOnlyGateway", "OnboardingError")),
        "S": (S, ("ROLES", "DEFAULT_TEMPLATE_BP", "SETTLEMENT_OP", "new_plan",
                  "validate_plan", "adjust_plan", "compute_allocation")),
        "E": (E, ("build_envelope", "parse_envelope")),
        "keys": (keys, ("generate_secret", "pubkey_from_secret")),
    }
    for _label, (mod, attrs) in required.items():
        for attr in attrs:
            if not hasattr(mod, attr):
                raise ImportError("模块接口不一致：%s 缺少 %s" % (mod.__name__, attr))
    if S.SETTLEMENT_OP != "split.trigger":
        raise ImportError("模块接口不一致：SETTLEMENT_OP=%r" % (S.SETTLEMENT_OP,))
    for op in ("workspace.write", "deliverable.send", "split.trigger"):
        if op not in P.DEFAULT_OPERATIONS:
            raise ImportError("模块接口不一致：DEFAULT_OPERATIONS 缺少 %s" % op)
    return P, C, O, S, E, keys


def _new_keys(keys):
    """运行时临时钥；返回值只在内存里使用，绝不进入输出。"""
    return {
        "opc_a_human": keys.generate_secret(),
        "opc_b_human": keys.generate_secret(),
        "a_acquisition": keys.generate_secret(),
        "b_delivery": keys.generate_secret(),
        "a_review": keys.generate_secret(),
        "b_reserve": keys.generate_secret(),
    }


def _pks(keys, sks):
    return {name: keys.pubkey_from_secret(sk) for name, sk in sks.items()}


def run_demo():
    """执行全链路；返回 (summary, exit_code)。模块问题以 ImportError 抛出。"""
    P, C, O, S, E, keys = _load_modules()

    sks = _new_keys(keys)
    pk = _pks(keys, sks)
    now = int(time.time())

    human_a_pk = pk["opc_a_human"]
    human_b_pk = pk["opc_b_human"]

    config = {
        "schema": P.CONFIG_SCHEMA,
        "human_pubkeys": [human_a_pk, human_b_pk],
        "operations": dict(P.DEFAULT_OPERATIONS),
        "approval_ttl": 3600,
    }

    state = {
        "ledger": {"thread": "", "complete": False, "event_ids": []},
        "split": {"base_amount_minor": 0, "lines": [], "version": 0},
        "gates": {"l1": False, "l2": False, "l3_one": False, "l3_two": False},
    }
    steps = []

    def record(name, fn):
        try:
            detail = fn()
            ok = bool(detail.get("ok", True)) if isinstance(detail, dict) else True
            text = detail.get("detail", "") if isinstance(detail, dict) else str(detail)
            steps.append({"name": name, "ok": ok, "detail": text})
            return ok
        except AssertionError as exc:
            steps.append({"name": name, "ok": False,
                          "detail": "assert failed: %s" % (exc,)})
            return False
        except Exception as exc:  # 单步失败不影响输出结构
            steps.append({"name": name, "ok": False,
                          "detail": "%s: %s" % (type(exc).__name__, exc)})
            return False

    # 1) 权限分层刹车 ------------------------------------------------------
    def step_permissions():
        problems = P.validate_config(config)
        assert problems == [], "config 不合法: %r" % (problems,)

        # L1：workspace.write 无需审批直接放行
        d_l1 = P.decide("workspace.write", config=config, now=now)
        assert d_l1.allowed is True and d_l1.tier == P.TIER_EXECUTE, d_l1
        state["gates"]["l1"] = d_l1.allowed

        # L2：deliverable.send 无审批拒；1 个人钥审批过
        deliver_digest = P.action_digest_of({
            "op": "deliverable.send",
            "to": human_b_pk,
            "artifact_digest": hashlib.sha256(b"opc-collab-demo-artifact-v1").hexdigest(),
        })
        d_l2_none = P.decide("deliverable.send",
                             action_digest=deliver_digest,
                             config=config, now=now)
        assert d_l2_none.allowed is False, "L2 无审批竟放行"
        approval_l2 = P.build_approval(
            op="deliverable.send", action_digest=deliver_digest,
            approver_secret=sks["opc_a_human"], issued_at=now, ttl=3600)
        d_l2_one = P.decide("deliverable.send",
                            action_digest=deliver_digest,
                            approvals=[approval_l2], config=config, now=now)
        assert d_l2_one.allowed is True, "L2 单人钥审批未放行"
        assert d_l2_one.required == 1
        state["gates"]["l2"] = d_l2_one.allowed

        return "workspace.write 自动放行；deliverable.send 无审批拒绝、1 人钥审批通过"

    ok = record("permissions", step_permissions)

    # 2) 跨 OPC 签名协作频道 ------------------------------------------------
    collab_events = []

    def step_collab():
        if not ok:
            raise AssertionError("permissions 步骤未通过，跳过")
        thread = C.new_thread_id()
        artifact_digest = hashlib.sha256(b"opc-collab-demo-artifact-v1").hexdigest()
        # 四类事件：A 派发 → B 交付（带 artifact_digest）→ A 请求变更 → B 确认变更
        e1 = C.build_event(
            sks["a_acquisition"], type="dispatch", thread=thread, seq=1,
            from_party=human_a_pk, to_party=human_b_pk, role="acquisition",
            task_ref="T-0915", prev=C.GENESIS, note="派发 OPC 联调任务",
            created_at=now)
        e2 = C.build_event(
            sks["b_delivery"], type="delivery", thread=thread, seq=2,
            from_party=human_b_pk, to_party=human_a_pk, role="delivery",
            task_ref="T-0915", prev=e1["id"], artifact_digest=artifact_digest,
            note="交付 v1 产物", created_at=now + 1)
        e3 = C.build_event(
            sks["a_acquisition"], type="change_request", thread=thread, seq=3,
            from_party=human_a_pk, to_party=human_b_pk, role="acquisition",
            task_ref="T-0915", prev=e2["id"], note="补充验收项与回执", created_at=now + 2)
        e4 = C.build_event(
            sks["b_delivery"], type="change_accept", thread=thread, seq=4,
            from_party=human_b_pk, to_party=human_a_pk, role="delivery",
            task_ref="T-0915", prev=e3["id"], note="确认变更并更新交付", created_at=now + 3)

        agents_by_party = {
            human_a_pk: [pk["a_acquisition"], pk["a_review"]],
            human_b_pk: [pk["b_delivery"], pk["b_reserve"]],
        }
        ledger = C.CollabLedger(agents_by_party=agents_by_party)
        for ev in (e1, e2, e3, e4):
            ledger.append(ev)
        exported = ledger.export(thread)
        assert ledger.is_complete(thread) is True, "协作链未完成"
        assert ledger.pending_change(thread) is None, "仍有未决变更"
        audit = C.audit_events(exported["events"], agents_by_party=agents_by_party)
        assert audit.get("ok") is True, "audit_events 未通过: %r" % (audit,)
        th = audit.get("threads", {}).get(thread, {})
        assert th.get("complete") is True and th.get("ok") is True, th

        collab_events.extend([e1, e2, e3, e4])
        event_ids = [e["id"] for e in collab_events]
        state["ledger"] = {
            "thread": thread,
            "complete": bool(exported["complete"]),
            "event_ids": event_ids,
        }
        return "thread=%s events=%d complete=True audit=ok" % (thread, len(event_ids))

    ok = record("collab_ledger", step_collab)

    # 3) 只读协作起步 ------------------------------------------------------
    def step_onboarding():
        if not collab_events:
            raise AssertionError("collab 步骤未通过，跳过")
        gw = O.ReadOnlyGateway(
            allowed_peers=[pk["a_acquisition"]],
            human_pubkeys=[human_b_pk],
            mode="read_only")
        delegate = E.build_envelope(
            secret=sks["a_acquisition"], envelope_type="delegate",
            to=[pk["b_delivery"]],
            body={"text": "只读协作演示派单", "task": "T-0915"},
            subject="OPC 只读联调", created_at=now + 4)
        rec = gw.submit_inbound(delegate)
        assert rec["status"] == "pending_human", rec
        assert gw.dispatched == [], "未审批就派单了"

        # read_only 下未审批不能派给 Worker
        try:
            gw.dispatch_to_worker(rec["record_id"])
            raise AssertionError("read_only 未审批竟派出")
        except O.OnboardingError as exc:
            assert exc.code == O.ERR_NOT_APPROVED, exc

        approval = gw.approve_intake(rec["record_id"],
                                     approver_secret=sks["opc_b_human"])
        assert approval["approver"] == human_b_pk
        dispatched = gw.dispatch_to_worker(rec["record_id"])
        assert dispatched["basis"] == "human_approval", dispatched
        assert len(gw.dispatched) == 1

        # 只读方向允许单向输出结果（不执行外部指令）
        result_evt = gw.export_output(
            secret=sks["b_delivery"], to_peer=pk["a_acquisition"],
            thread=rec["thread"], reply_to=delegate["id"],
            body={"status": "ok", "text": "只读输出回执"})
        env = E.parse_envelope(result_evt)
        assert env.type == "result", env.type
        assert len(gw.outbound) == 1
        assert len(gw.dispatched) == 1
        return "record=%s basis=human_approval outbound=1" % (rec["record_id"],)

    ok = record("readonly_onboarding", step_onboarding)

    # 4) 分润角色绑定 ------------------------------------------------------
    split_plan_v2 = None
    split_alloc_v2 = None

    def step_splits():
        nonlocal split_plan_v2, split_alloc_v2
        bindings = {
            "acquisition": {"agent_pubkey": pk["a_acquisition"], "opc_pubkey": human_a_pk},
            "delivery": {"agent_pubkey": pk["b_delivery"], "opc_pubkey": human_b_pk},
            "review": {"agent_pubkey": pk["a_review"], "opc_pubkey": human_a_pk},
            "reserve": {"agent_pubkey": pk["b_reserve"], "opc_pubkey": human_b_pk},
        }
        plan_v1 = S.new_plan("deal-opc-demo-001", bindings, created_at=now)
        assert S.validate_plan(plan_v1) == [], S.validate_plan(plan_v1)
        shares_v1 = {r["role"]: r["share_bp"] for r in plan_v1["roles"]}
        assert shares_v1 == dict(S.DEFAULT_TEMPLATE_BP), shares_v1
        assert (shares_v1["acquisition"], shares_v1["delivery"],
                shares_v1["review"], shares_v1["reserve"]) == (2000, 5500, 1500, 1000)

        alloc_v1 = S.compute_allocation(plan_v1, BASE_AMOUNT_MINOR)
        assert alloc_v1["total_minor"] == BASE_AMOUNT_MINOR, alloc_v1["total_minor"]
        assert sum(l["amount_minor"] for l in alloc_v1["lines"]) == BASE_AMOUNT_MINOR

        # 带证据调权：delivery 55% → 60%，review 15% → 10%，生成 v2，旧版不变
        evidence = ["collab-event:" + e["id"] for e in collab_events[:2]]
        plan_v2 = S.adjust_plan(
            plan_v1, {"delivery": 6000, "review": 1000},
            reason="交付质量高，按签名协作记录调权",
            evidence_refs=evidence,
            approver=human_a_pk,
            adjusted_at=now + 10)
        assert plan_v2["version"] == 2
        assert len(plan_v2["history"]) == 1
        assert plan_v2["history"][0]["evidence_refs"] == evidence
        # 旧版 v1 未被原地修改
        assert plan_v1["version"] == 1 and plan_v1["history"] == []
        shares_v1_after = {r["role"]: r["share_bp"] for r in plan_v1["roles"]}
        assert shares_v1_after == shares_v1, "旧版计划被改动"
        assert S.validate_plan(plan_v1) == [] and S.validate_plan(plan_v2) == []

        alloc_v2 = S.compute_allocation(plan_v2, BASE_AMOUNT_MINOR)
        assert alloc_v2["total_minor"] == BASE_AMOUNT_MINOR
        assert sum(l["amount_minor"] for l in alloc_v2["lines"]) == BASE_AMOUNT_MINOR
        assert alloc_v2["version"] == 2

        split_plan_v2 = plan_v2
        split_alloc_v2 = alloc_v2
        state["split"] = {
            "base_amount_minor": BASE_AMOUNT_MINOR,
            "lines": alloc_v2["lines"],
            "version": plan_v2["version"],
        }
        return "v1=%s -> v2 delivery=6000 review=1000 total=%d" % (
            "20/55/15/10", alloc_v2["total_minor"])

    ok = record("splits", step_splits)

    # 5) split.trigger L3 双签门禁（仅判定，不触碰资金） --------------------
    def step_split_gate():
        if split_plan_v2 is None or split_alloc_v2 is None:
            raise AssertionError("splits 步骤未通过，跳过")
        action_digest = P.action_digest_of({
            "op": S.SETTLEMENT_OP,
            "deal_id": split_plan_v2["deal_id"],
            "version": split_plan_v2["version"],
            "base_amount_minor": BASE_AMOUNT_MINOR,
            "lines": split_alloc_v2["lines"],
        })
        ap_a = P.build_approval(
            op=S.SETTLEMENT_OP, action_digest=action_digest,
            approver_secret=sks["opc_a_human"], issued_at=now + 20, ttl=3600)
        ap_b = P.build_approval(
            op=S.SETTLEMENT_OP, action_digest=action_digest,
            approver_secret=sks["opc_b_human"], issued_at=now + 20, ttl=3600)
        gate_now = now + 30

        d_none = P.decide(S.SETTLEMENT_OP, action_digest=action_digest,
                          config=config, now=gate_now)
        d_one = P.decide(S.SETTLEMENT_OP, action_digest=action_digest,
                         approvals=[ap_a], config=config, now=gate_now)
        assert d_none.allowed is False and d_one.allowed is False, "L3 单签竟放行"
        d_two = P.decide(S.SETTLEMENT_OP, action_digest=action_digest,
                         approvals=[ap_a, ap_b], config=config, now=gate_now)
        assert d_two.allowed is True and d_two.required == 2, d_two
        assert len(d_two.valid_approvers) == 2

        # 同一人重复签只算 1 个有效审批，仍拒绝
        d_dup = P.decide(S.SETTLEMENT_OP, action_digest=action_digest,
                         approvals=[ap_a, ap_a], config=config, now=gate_now)
        assert d_dup.allowed is False, "同一人重复签被当成双签"

        state["gates"]["l3_one"] = d_one.allowed
        state["gates"]["l3_two"] = d_two.allowed
        return "split.trigger 0/1 签拒绝，双人异钥双签通过（仅门禁判定，不执行资金）"

    ok = record("split_trigger_gate", step_split_gate)

    all_ok = bool(steps) and all(s["ok"] for s in steps)
    summary = {
        "ok": all_ok,
        "steps": steps,
        "ledger": state["ledger"],
        "split": state["split"],
        "gates": state["gates"],
    }
    return summary, (0 if all_ok else 1)


def _print_human(summary):
    print("OPC-Agent 协作四件套演示（离线 / 临时钥 / 不碰真实资金）")
    print("%-4s %-20s %s" % ("状态", "步骤", "说明"))
    print("%-4s %-20s %s" % ("----", "--------------------", "------------------------------------------"))
    for item in summary["steps"]:
        print("%-4s %-20s %s" % ("OK" if item["ok"] else "FAIL",
                                 item["name"], item["detail"]))
    ledger = summary["ledger"]
    print("")
    print("协作频道: thread=%s complete=%s events=%d"
          % (ledger["thread"], ledger["complete"], len(ledger["event_ids"])))
    split = summary["split"]
    print("分润计划: version=%s base=%d minor lines=%d"
          % (split["version"], split["base_amount_minor"], len(split["lines"])))
    gates = summary["gates"]
    print("门禁结果: L1=%s L2=%s L3单签=%s L3双签=%s"
          % (gates["l1"], gates["l2"], gates["l3_one"], gates["l3_two"]))
    print("总结论: %s" % ("PASS" if summary["ok"] else "FAIL"))
    return 0 if summary["ok"] else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="OPC-Agent 协作四件套离线演示")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON 摘要")
    args = parser.parse_args(argv)

    try:
        summary, code = run_demo()
    except ImportError as exc:
        print("模块缺失或接口不一致：%s" % (exc,), file=sys.stderr)
        if args.json:
            print(json.dumps({"ok": False, "error": "module_missing_or_inconsistent",
                              "detail": str(exc)}, ensure_ascii=False))
        return 2

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=False))
    else:
        _print_human(summary)
    return code


if __name__ == "__main__":
    sys.exit(main())