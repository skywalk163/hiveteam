# -*- coding: utf-8 -*-
"""governance.policy —— 治理策略（席位数、门限、每类操作的门槛）。

策略是**公开可审计**的：`governance/policy.json` 进 git，任何人都能核「谁有资格签」。
策略里**没有私钥**，只有席位公钥与预轮换承诺哈希。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

POLICY_SCHEMA = "hiveteam.governance-policy/v1"

# 只有这五类要门限；其余单人（与设计稿 §2.2 对齐）。
OPS = (
    "member.add",
    "member.remove",
    "auto_land.global",
    "relay.config",
    "policy.change",
    "seat.recover",
)

# 高危操作的默认门槛：加/移成员 2 签，改 relay 配置与改策略 3 签。
# 理由：改配置/改策略能一次性废掉整套治理，必须比日常门槛更高。
DEFAULT_OPS = {
    "member.add": {"threshold": 2},
    "member.remove": {"threshold": 2},
    "auto_land.global": {"threshold": 2},
    "relay.config": {"threshold": 3},
    "policy.change": {"threshold": 3},
    "seat.recover": {"threshold": 2},
}

DEFAULT_POLICY = {
    "schema": POLICY_SCHEMA,
    "epoch": 1,
    "threshold": 2,
    "seats": [
        {"id": "seat-1", "label": "人钥", "pubkey": "", "commit": ""},
        {"id": "seat-2", "label": "离线备份", "pubkey": "", "commit": ""},
        {"id": "seat-3", "label": "受托方", "pubkey": "", "commit": ""},
    ],
    "ops": DEFAULT_OPS,
    "freeze_ttl": 86400,
    "missing_ttl": 14 * 86400,
}


def default_dir(root=None) -> Path:
    """治理目录：显式环境变量 > 仓库根下的 governance/。"""
    env = os.environ.get("HIVE_GOVERNANCE_DIR")
    if env:
        return Path(env).expanduser()
    base = Path(root) if root else Path(__file__).resolve().parents[1]
    return base / "governance"


class Policy:
    """薄包装：保持 JSON 原样可 diff，同时给出常用视图。"""

    def __init__(self, data: dict):
        self.data = data or {}

    # -- 常用视图 ---------------------------------------------------------
    @property
    def epoch(self) -> int:
        try:
            return int(self.data.get("epoch") or 1)
        except (TypeError, ValueError):
            return 1

    @property
    def n(self) -> int:
        return len(self.seats())

    @property
    def t(self) -> int:
        try:
            return int(self.data.get("threshold") or 2)
        except (TypeError, ValueError):
            return 2

    @property
    def freeze_ttl(self) -> int:
        return int(self.data.get("freeze_ttl") or 86400)

    @property
    def missing_ttl(self) -> int:
        return int(self.data.get("missing_ttl") or 14 * 86400)

    def seats(self) -> list[dict]:
        seats = self.data.get("seats") or []
        return [s for s in seats if isinstance(s, dict)]

    def configured_seats(self) -> list[dict]:
        """只算「真的配了公钥」的席位——空壳席位不能凑数。"""
        out = []
        for s in self.seats():
            pk = str(s.get("pubkey") or "").strip().lower()
            if len(pk) == 64 and all(c in "0123456789abcdef" for c in pk):
                out.append(s)
        return out

    def seat(self, seat_id: str) -> dict | None:
        for s in self.seats():
            if str(s.get("id")) == str(seat_id):
                return s
        return None

    def seat_by_pubkey(self, pubkey: str) -> dict | None:
        pk = (pubkey or "").strip().lower()
        for s in self.seats():
            if str(s.get("pubkey") or "").strip().lower() == pk:
                return s
        return None

    def threshold_for(self, op: str) -> int:
        return threshold_for(self, op)

    def to_json(self) -> str:
        return json.dumps(self.data, ensure_ascii=False, indent=2) + "\n"


def threshold_for(policy: Policy, op: str) -> int:
    """某类操作要几签：ops 里显式写 > 全局 T，且不超过已配置席位数。"""
    ops = policy.data.get("ops") or {}
    row = ops.get(op) or {}
    try:
        want = int(row.get("threshold") or policy.t)
    except (TypeError, ValueError):
        want = policy.t
    seats = len(policy.configured_seats())
    if seats:
        want = min(want, seats)
    return max(1, want)


def load_policy(path=None, *, root=None) -> Policy:
    """读策略；不存在时返回默认（未配置）策略，而不是抛错。

    未配置是**合法状态**（bootstrap），由调用方决定是「告警放行」还是「拒绝」。
    """
    path = Path(path) if path else (default_dir(root) / "policy.json")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return Policy(json.loads(json.dumps(DEFAULT_POLICY)))
    try:
        data = json.loads(text)
    except ValueError:
        return Policy(json.loads(json.dumps(DEFAULT_POLICY)))
    return Policy(data)


def save_policy(policy: Policy, path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(policy.to_json(), encoding="utf-8")
    return path


def validate(policy: Policy) -> list[str]:
    """结构校验。返回问题列表；空列表 = 可用。"""
    problems: list[str] = []
    if policy.data.get("schema") != POLICY_SCHEMA:
        problems.append("schema 必须是 " + POLICY_SCHEMA)
    seats = policy.seats()
    if not seats:
        problems.append("seats 为空：至少要有一个席位")
    ids = [str(s.get("id") or "") for s in seats]
    if len(set(ids)) != len(ids) or any(not i for i in ids):
        problems.append("席位 id 必须非空且唯一")
    pks = [str(s.get("pubkey") or "").strip().lower() for s in seats]
    filled = [p for p in pks if p]
    if len(set(filled)) != len(filled):
        problems.append("席位公钥不能重复")
    for p in filled:
        if len(p) != 64 or any(c not in "0123456789abcdef" for c in p):
            problems.append("席位公钥必须是 64 位 hex：" + p[:8])
    configured = len(policy.configured_seats())
    if configured and policy.t > configured:
        problems.append("全局门限 T=%d 大于已配置席位数 %d" % (policy.t, configured))
    if policy.t < 1:
        problems.append("全局门限 T 至少为 1")
    ops = policy.data.get("ops")
    if not isinstance(ops, dict) or not ops:
        problems.append("ops 不能为空")
    else:
        for op, row in ops.items():
            if op not in OPS:
                problems.append("未知操作：%s（只允许 %s）" % (op, "/".join(OPS)))
                continue
            try:
                th = int((row or {}).get("threshold"))
            except (TypeError, ValueError):
                problems.append("操作 %s 缺 threshold" % op)
                continue
            if th < 1:
                problems.append("操作 %s 的 threshold 至少为 1" % op)
            if th > policy.n:
                problems.append("操作 %s 的门槛 %d 超过席位数 %d" % (op, th, policy.n))
            # 改策略/改配置必须比日常更严，否则等于给自己开后门
            if op in ("policy.change", "relay.config") and th < policy.t:
                problems.append("操作 %s 的门槛不能低于全局 T=%d" % (op, policy.t))
    if policy.freeze_ttl <= 0:
        problems.append("freeze_ttl 必须为正")
    return problems
