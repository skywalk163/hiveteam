#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收件箱对账器（T-0907）：把「有人报过」变成「卡真的动了」。

收件箱只证明事件到过，不证明卡状态变了。这个脚本把事件按一张**写死的规则表**翻译成
状态迁移，默认 dry-run，`--apply` 才落盘；落盘也只改工作区，不替人提交。

六条规则（改之前先看卡面，别顺手扩）：
    claim    ready  → assigned      owner=agent
    start    assigned（owner 匹配）  不改状态，只记一条
    submit   assigned → submitted   owner 匹配，且必须带 evidence
    block    assigned|submitted → blocked
    unblock  blocked → assigned（有 owner）/ ready（无 owner）
    note     只追加留言，不动状态
其余情况一律进 `conflicts`，**不改卡**：宁可不做，也别写出一张「合法但错误」的卡。

`submitted → done` 永远不在这里做：验收要人。

CLI
    python scripts/agent_reconcile.py --inbox inbox.jsonl --hive-dir ../hive --dry-run
    python scripts/agent_reconcile.py --inbox inbox.jsonl --hive-dir ../hive --apply
    python scripts/agent_reconcile.py --from-url https://hiveteam.quye.com/api/agent/inbox --hive-dir ../hive
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ALLOWED = ("claim", "start", "submit", "block", "unblock", "note")
ACTIVE = ("assigned", "submitted")


class ReconcileError(ValueError):
    pass


# --------------------------------------------------------------------------- #
# 纯函数：只看卡片快照与事件，产出计划（不碰文件、不碰 git）
# --------------------------------------------------------------------------- #
def plan(events, cards: dict, applied: set | None = None) -> dict:
    """events 按 seq 升序；cards 是 {tid: {"state","owner"}}。返回 {apply, skip, conflicts}。"""
    applied = applied or set()
    done: set[str] = set()
    # 同一批事件是按序号顺序生效的：claim 之后紧接着的 start 必须看到 assigned，
    # 否则一批里第二条起全会误判 state_conflict。所以计划期间用本地副本往前走。
    local = {tid: dict(v) for tid, v in cards.items()}
    result = {"apply": [], "skip": [], "conflicts": []}
    for ev in sorted(events, key=lambda e: int(e.get("seq") or 0)):
        eid = str(ev.get("event_id") or "")
        tid = str(ev.get("tid") or "")
        action = str(ev.get("action") or "")
        agent = str(ev.get("agent") or "")

        def conflict(reason):
            result["conflicts"].append({"event_id": eid, "tid": tid, "action": action,
                                        "reason": reason, "next": _next_hint(reason)})

        if eid in applied:
            result["skip"].append({"event_id": eid, "tid": tid, "reason": "already_applied"})
            continue
        if eid in done:
            conflict("duplicate_conflicting")
            continue
        if action not in ALLOWED:
            conflict("unsupported_action")
            continue
        card = local.get(tid)
        if card is None:
            conflict("unknown_tid")
            continue

        state = str(card.get("state") or "")
        owner = str(card.get("owner") or "")
        move = None

        if action == "claim":
            if state != "ready":
                conflict("state_conflict")
            else:
                move = ("assigned", agent)
        elif action == "start":
            if state != "assigned" or owner != agent:
                conflict("owner_mismatch" if state == "assigned" else "state_conflict")
            else:
                move = (state, owner)          # 状态不变，只记一笔
        elif action == "submit":
            if state != "assigned":
                conflict("state_conflict")
            elif owner != agent:
                conflict("owner_mismatch")
            elif not str(ev.get("evidence") or "").strip():
                conflict("missing_evidence")
            else:
                move = ("submitted", owner)
        elif action == "block":
            if state not in ACTIVE:
                conflict("state_conflict")
            else:
                move = ("blocked", owner)
        elif action == "unblock":
            if state != "blocked":
                conflict("state_conflict")
            else:
                move = ("assigned", owner) if owner else ("ready", "")
        else:  # note
            move = (state, owner)

        if move is None:
            continue
        to_state, to_owner = move
        if eid in done:
            conflict("duplicate_conflicting")
            continue
        done.add(eid)
        local[tid] = {"state": to_state, "owner": to_owner}
        result["apply"].append({
            "event_id": eid, "seq": int(ev.get("seq") or 0), "tid": tid, "action": action,
            "agent": agent, "from": state, "to": to_state,
            "owner_from": owner, "owner_to": to_owner,
            "note": str(ev.get("note") or ""), "evidence": str(ev.get("evidence") or ""),
        })
    return result


def _next_hint(reason: str) -> str:
    return {
        "unknown_tid": "卡号不存在：先确认对账器连的是哪个协调仓",
        "state_conflict": "当前状态不允许这一步：人工看一眼卡面，别硬改",
        "owner_mismatch": "不是这张卡的主人：让持有者上报，或先 unassign",
        "missing_evidence": "让 agent 重报一条带 evidence 的 submit",
        "unsupported_action": "事件类型不在白名单：检查写入口版本",
        "duplicate_conflicting": "同一 event_id 出现互相矛盾的两条：人工裁决",
    }.get(reason, "人工看一眼")


# --------------------------------------------------------------------------- #
# 读写
# --------------------------------------------------------------------------- #
def load_inbox(path) -> list[dict]:
    p = Path(path)
    if p.is_dir():
        p = p / "inbox.jsonl"
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def load_from_url(url: str, timeout: float = 20.0, token: str = "") -> list[dict]:
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token.strip()}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if payload.get("redacted") is True:
        # 公开面是脱敏视图：没有 event_id / agent，折不了卡。别硬猜，直说。
        raise ReconcileError(
            "inbox 返回的是脱敏视图（没带令牌？）：对账需要原始事件，"
            "请加 --token hv_...（或设 HIVE_TOKEN）")
    return list(payload.get("events") or [])


def load_applied(path: Path) -> set[str]:
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.add(str(json.loads(line)["event_id"]))
        except Exception:  # noqa: BLE001 - 坏行跳过，不阻断对账
            continue
    return out


def mark_applied(path: Path, items) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps({"event_id": item["event_id"], "tid": item["tid"],
                                 "to": item["to"], "at": int(time.time())},
                                ensure_ascii=False, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# 与 hive.py 的桥：只做「读卡 / 改卡」，不提交
# --------------------------------------------------------------------------- #
def load_hive_module(hive_dir: Path):
    path = Path(hive_dir) / "hive.py"
    if not path.exists():
        raise ReconcileError(f"找不到 {path}：--hive-dir 要指向协调仓")
    spec = importlib.util.spec_from_file_location("hive_for_reconcile", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hive_for_reconcile"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class HiveRepo:
    """薄封装：只暴露对账需要的三个动作。"""

    def __init__(self, hive_dir):
        self.mod = load_hive_module(Path(hive_dir))
        self.h = self.mod.Hive(Path(hive_dir))

    def snapshot(self) -> dict:
        return {tid: {"state": str(c.get("state") or ""), "owner": str(c.get("owner") or "")}
                for tid, c in self.h.cards().items()}

    def apply_item(self, item: dict) -> None:
        card = self.h.card(item["tid"])
        if card is None:
            raise ReconcileError(f"卡不见了：{item['tid']}")
        card["state"] = item["to"]
        if item["owner_to"] != item["owner_from"]:
            card["owner"] = item["owner_to"] or None
        body = str(card.get("_body") or "")
        line = (f"\n- [对账 {time.strftime('%Y-%m-%dT%H:%M:%S%z')}] "
                f"{item['agent']} 报 {item['action']}：{item['from']} → {item['to']}")
        if item.get("evidence"):
            line += f"；证据 {item['evidence']}"
        if item.get("note"):
            line += f"；备注 {item['note']}"
        self.h.save_card(card, body.rstrip() + "\n" + line + "\n")


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def run(*, inbox_path="", from_url="", hive_dir="", apply=False, limit=0, token="") -> dict:
    if from_url:
        events = load_from_url(from_url, token=token)
    elif inbox_path:
        events = load_inbox(inbox_path)
    else:
        raise ReconcileError("要么给 --inbox，要么给 --from-url")
    if limit:
        events = events[: int(limit)]
    repo = HiveRepo(hive_dir)
    applied_path = Path(hive_dir) / ".hive" / "agent-applied.jsonl"
    applied = load_applied(applied_path)
    result = plan(events, repo.snapshot(), applied)
    result["applied"] = 0
    if apply and result["apply"]:
        for item in result["apply"]:
            repo.apply_item(item)
        mark_applied(applied_path, result["apply"])
        result["applied"] = len(result["apply"])
    return result


def render(result: dict) -> str:
    lines = [f"计划：{len(result['apply'])} 改卡 / {len(result['skip'])} 跳过 / "
             f"{len(result['conflicts'])} 冲突（已落 {result.get('applied', 0)}）"]
    for item in result["apply"]:
        lines.append(f"  + {item['tid']} {item['action']}: {item['from']} → {item['to']}"
                     f"（{item['agent']}，event {item['event_id'][:8]}）")
    for item in result["skip"]:
        lines.append(f"  = {item['tid']} 跳过：{item['reason']}（{item['event_id'][:8]}）")
    for item in result["conflicts"]:
        lines.append(f"  ! {item['tid']} {item['action']} 冲突：{item['reason']}"
                     f"（{item['event_id'][:8]}）→ {item['next']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="收件箱对账器：事件 → 卡状态（默认 dry-run）")
    parser.add_argument("--inbox", default="", help="inbox.jsonl 或它的目录")
    parser.add_argument("--from-url", default="", help="改成从 /api/agent/inbox 拉")
    parser.add_argument("--token", default=os.environ.get("HIVE_TOKEN", ""),
                        help="hv_ 令牌：不带给脱敏视图折不了卡（默认取 $HIVE_TOKEN）")
    parser.add_argument("--hive-dir", required=True, help="协调仓路径")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 条（排障用）")
    parser.add_argument("--apply", action="store_true", help="真的改卡（默认只演）")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = run(inbox_path=args.inbox, from_url=args.from_url, hive_dir=args.hive_dir,
                     apply=args.apply, limit=args.limit, token=args.token)
    except ReconcileError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render(result))
    return 0 if not result["conflicts"] else 3


if __name__ == "__main__":
    sys.exit(main())