# -*- coding: utf-8 -*-
"""governance.guarantees —— 担保台账与担保链权重（只连坐、不加分）。

规则（设计稿 §3.3）：
  * 担保关系是**单向、显式、可撤销**的：`guarantor → guaranteed`；
  * 权重按跳数衰减：直接 0.5，二跳 0.25，二跳封顶（再远不连坐）；
  * 连坐只作用在**担保人自己的硬声誉**上，且不超过其硬分正值的 30%
    （封顶在 `bridge.reputation.AgentReputation.guarantee_applied` 里算）；
  * 被担保者作恶（revert / reject）时，担保人被扣
    `weight × (reverted×15 + rejected×5)`；
  * 撤销担保是高危操作，必须带治理凭证号（`receipt_id`）才记账；
    没有凭证的撤销行被忽略——不给「一句话甩锅」留口子。

存储是 append-only JSONL：撤销不删行，只追加 `guarantee.revoke`，
任何时刻的可视关系 = 未撤销的 add 行。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from bridge.reputation import SCORE_PER_REJECT, SCORE_PER_REVERT

DIRECT_WEIGHT = 0.5
MAX_HOP = 2
LEDGER_NAME = "guarantees.jsonl"


def weight_for_hop(hop: int) -> float:
    if hop <= 0 or hop > MAX_HOP:
        return 0.0
    return DIRECT_WEIGHT ** hop


class GuaranteeLedger:
    def __init__(self, rows=None):
        self.rows: list[dict] = []
        self._edges: dict[tuple[str, str], dict] = {}
        for row in rows or ():
            self.add_row(row)

    # -- 输入 -------------------------------------------------------------
    def add_row(self, row: dict) -> bool:
        if not isinstance(row, dict):
            return False
        rtype = str(row.get("type") or "").strip()
        g, a = str(row.get("guarantor") or "").strip(), str(row.get("guaranteed") or "").strip()
        if not g or not a or g == a:
            return False
        if rtype == "guarantee.add":
            key = (g, a)
            if key in self._edges:      # 幂等：同一条担保只记一次
                return False
            edge = {"guarantor": g, "guaranteed": a,
                    "at": row.get("at"), "note": str(row.get("note") or "")}
            self._edges[key] = edge
            self.rows.append({**row, "type": rtype})
            return True
        if rtype == "guarantee.revoke":
            receipt = str(row.get("receipt_id") or "").strip()
            if not receipt:
                return False             # 没凭证不算撤销
            hit = self._edges.pop((g, a), None)
            if hit is None:
                return False
            self.rows.append({**row, "type": rtype})
            return True
        return False

    def add(self, guarantor: str, guaranteed: str, *, note: str = "", at=None) -> dict:
        row = {"type": "guarantee.add", "guarantor": guarantor, "guaranteed": guaranteed,
               "at": int(at if at is not None else time.time()), "note": note}
        if not self.add_row(row):
            raise ValueError("担保无效（自保/重复/空值）")
        return row

    def revoke(self, guarantor: str, guaranteed: str, *, receipt_id: str, at=None) -> dict:
        row = {"type": "guarantee.revoke", "guarantor": guarantor, "guaranteed": guaranteed,
               "at": int(at if at is not None else time.time()), "receipt_id": receipt_id}
        if not self.add_row(row):
            raise ValueError("撤销无效（缺凭证或该担保不存在）")
        return row

    # -- 读 ---------------------------------------------------------------
    def edges(self) -> list[dict]:
        return list(self._edges.values())

    def guarantors_of(self, agent: str) -> list[str]:
        return [g for (g, a) in self._edges if a == agent]

    def guaranteed_by(self, agent: str) -> list[str]:
        return [a for (g, a) in self._edges if g == agent]

    def hops_from(self, agent: str) -> dict[str, int]:
        """`agent` 到下游被担保者的最短跳数（1=直接，2=二跳，超过不算）。"""
        dist = {agent: 0}
        frontier = [agent]
        while frontier:
            nxt = []
            for node in frontier:
                for child in self.guaranteed_by(node):
                    if child in dist:
                        continue
                    dist[child] = dist[node] + 1
                    if dist[child] < MAX_HOP:
                        nxt.append(child)
            frontier = nxt
        dist.pop(agent, None)
        return dist


def load_ledger(path) -> GuaranteeLedger:
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return GuaranteeLedger()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return GuaranteeLedger(rows)


def append_row(path, row: dict) -> Path:
    """append-only 追加；不做原子替换（台账本身就是流水）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return path


def badness(rep) -> float:
    """被担保者的作恶量（与硬声誉同一套单价，避免两套口径）。"""
    return rep.reverted * SCORE_PER_REVERT + rep.rejected * SCORE_PER_REJECT


def penalties(ledger: GuaranteeLedger, book) -> dict[str, float]:
    """算每个担保人应记的连坐动量（键为 agent 名）。"""
    out: dict[str, float] = {}
    for agent in book.agents():
        hop = ledger.hops_from(agent)
        if not hop:
            continue
        total = 0.0
        for downstream, h in hop.items():
            if downstream not in book.agents():
                continue
            w = weight_for_hop(h)
            if w:
                total += w * badness(book.get(downstream))
        if total:
            out[agent] = round(total, 2)
    return out


def apply_to_book(ledger: GuaranteeLedger, book) -> dict[str, float]:
    """把连坐动量写进 book（只降不升，封顶在 reputation 里）。返回 {agent: 动量}。"""
    out = penalties(ledger, book)
    for agent, amount in out.items():
        book.get(agent).apply_guarantee(amount)
    return out
