# -*- coding: utf-8 -*-
"""确定性辩论 agent 桩（T-0818）。

不调模型、不读网络：同一个 (role, round, seed) 永远产出同一条 claim，
方便「实录逐行可复现」与幂等重放的断言。
"""
from __future__ import annotations

import hashlib

KIND_BY_ROLE = {"proposer": "proposal", "challenger": "risk", "synthesizer": "synthesis"}


class StubAgent:
    def __init__(self, role: str, seed: str = "g2-debate"):
        if role not in KIND_BY_ROLE:
            raise ValueError("未知发言角色：%r" % (role,))
        self.role = role
        self.seed = seed

    def digest(self, rnd: int, salt: str = "") -> str:
        raw = "%s|%s|%d|%s" % (self.seed, self.role, rnd, salt)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def claim(self, rnd: int, seq: int = 1) -> dict:
        return {
            "id": "c-%d-%d" % (rnd, seq),
            "text": "%s 第 %d 轮主张 %s" % (self.role, rnd, self.digest(rnd)[:8]),
            "kind": KIND_BY_ROLE[self.role],
        }

    def speak(self, rnd: int, prior_claim_ids=(), seq: int = 1) -> dict:
        """一轮发言：一条新 claim + 引用上一轮最后一条（有的话）。"""
        return {
            "claims": [self.claim(rnd, seq)],
            "refs": [prior_claim_ids[-1]] if prior_claim_ids else [],
        }


def make_agents(seed: str = "g2-debate") -> dict:
    return {role: StubAgent(role, seed) for role in KIND_BY_ROLE}
