#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""演示期 agent 写入配额（G6 演示护栏）。

为什么要有它：2 核 3.87G 的赛事云同时跑六个容器，只要有一个 agent 写循环跑飞，
Caddy/API 就会被拖死，评委那边看到的是「打不开」。所以先在写入口前面放一道闸。

默认策略（与 docs/Agent互通-拓扑与密钥.md §4 一致）
    * 同一个 agent 两次写入至少隔 120 秒；
    * 前 10 次允许按这个节奏连发；
    * 第 10 次之后进入 30 分钟冷却，冷却结束再从 0 数；
    * 全站每个自然日 500 次封顶（防多个 agent 合谋）。

设计上的四条硬线
1. **拒绝也是结果**：返回结构化 decision，调用方据此出 429 + `Retry-After`，
   不在这里直接写 HTTP。
2. **状态落盘**：容器重启不把已用额度清零，否则「重启即刷新」就是绕过口子。
3. **坏档不炸**：状态文件损坏时备份原文件、按空档继续（宁可放宽一次，也不让整站 500）。
4. **不认识 agent 就不记账**：调用方必须先验签拿到 agent 名，匿名请求在这里没有桶。

CLI
    python scripts/agent_quota.py status --agent a1
    python scripts/agent_quota.py reset  --agent a1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

DAY_FMT = "%Y-%m-%d"


@dataclass(frozen=True)
class Policy:
    min_interval: int = 120          # 两次写入最小间隔（秒）
    burst: int = 10                  # 一轮允许的连发次数
    cooldown: int = 1800             # 连发用完后冷却（秒）
    daily_cap: int = 500             # 全站每自然日上限（0 表示不限）

    def __post_init__(self):
        for name in ("min_interval", "burst", "cooldown", "daily_cap"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} 必须是非负整数，收到 {value!r}")
        if self.min_interval < 1:
            raise ValueError("min_interval 至少 1 秒，否则闸门等于没装")


@dataclass
class Decision:
    ok: bool
    reason: str = "ok"               # ok / interval / cooldown / daily
    retry_after: int = 0             # 秒；ok 时为 0
    next_at: str = ""                # ISO8601（UTC），给人看的时间点
    burst_left: int = 0              # 本轮还能连发几次
    day_left: int = -1               # 今日全站剩余额度；-1 表示不限

    def as_dict(self) -> dict:
        return asdict(self)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Quota:
    """文件型配额。进程内加锁 + 原子替换写，够单容器用；多副本要换 redis。"""

    def __init__(self, store: Path | str, policy: Policy | None = None, clock=time.time):
        self.store = Path(store)
        self.policy = policy or Policy()
        self.clock = clock
        self._lock = threading.Lock()

    # -- 状态读写 ---------------------------------------------------------
    def _load(self) -> dict:
        try:
            data = json.loads(self.store.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"v": 1, "agents": {}, "day": "", "day_used": 0}
        except Exception:  # noqa: BLE001 - 坏档不当场炸
            try:
                self.store.replace(self.store.with_suffix(self.store.suffix + ".corrupt"))
            except OSError:
                pass
            return {"v": 1, "agents": {}, "day": "", "day_used": 0}
        if not isinstance(data, dict) or not isinstance(data.get("agents"), dict):
            return {"v": 1, "agents": {}, "day": "", "day_used": 0}
        data.setdefault("v", 1)
        data.setdefault("day", "")
        data.setdefault("day_used", 0)
        return data

    def _save(self, data: dict) -> None:
        self.store.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.store.parent), prefix=".quota-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.store)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # -- 判定 -------------------------------------------------------------
    def peek(self, agent: str, now: float | None = None) -> Decision:
        """只看不动，用于 doctor / 预检。"""
        with self._lock:
            return self._judge(self._load(), agent, now, consume=False)

    def take(self, agent: str, now: float | None = None) -> Decision:
        """占一次额度；通过就记账并落盘。"""
        agent = (agent or "").strip()
        if not agent:
            raise ValueError("agent 不能为空：匿名请求没有配额桶，先验签再来")
        with self._lock:
            data = self._load()
            decision = self._judge(data, agent, now, consume=True)
            if decision.ok:
                self._save(data)
            return decision

    def _judge(self, data: dict, agent: str, now: float | None, *, consume: bool) -> Decision:
        policy = self.policy
        ts = float(self.clock() if now is None else now)
        today = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime(DAY_FMT)

        if data.get("day") != today:
            if consume:
                data["day"] = today
                data["day_used"] = 0
            day_used = 0
        else:
            day_used = int(data.get("day_used") or 0)

        day_left = -1 if policy.daily_cap <= 0 else max(0, policy.daily_cap - day_used)
        if policy.daily_cap > 0 and day_used >= policy.daily_cap:
            return Decision(False, "daily", 0, "", 0, 0)

        rec = data["agents"].get(agent) or {}
        last = float(rec.get("last") or 0)
        burst_used = int(rec.get("burst_used") or 0)
        cool_until = float(rec.get("cool_until") or 0)
        burst_left = max(0, policy.burst - burst_used)

        if ts < cool_until:
            return Decision(False, "cooldown", int(cool_until - ts) + 1, _iso(cool_until),
                            burst_left, day_left)

        if last and ts - last < policy.min_interval:
            wait = policy.min_interval - (ts - last)
            return Decision(False, "interval", int(wait) + 1, _iso(ts + wait),
                            burst_left, day_left)

        if not consume:
            return Decision(True, "ok", 0, _iso(ts), burst_left, day_left)

        burst_used += 1
        cool = cool_until
        if burst_used >= policy.burst:
            cool = ts + policy.cooldown
            burst_used = 0
        data["agents"][agent] = {"last": ts, "burst_used": burst_used, "cool_until": cool}
        data["day"] = today
        data["day_used"] = day_used + 1
        return Decision(True, "ok", 0, _iso(ts), max(0, policy.burst - burst_used),
                        -1 if policy.daily_cap <= 0 else day_left - 1)

    def reset(self, agent: str) -> bool:
        with self._lock:
            data = self._load()
            existed = agent in data["agents"]
            data["agents"].pop(agent, None)
            self._save(data)
            return existed


def _policy_from_args(args) -> Policy:
    return Policy(min_interval=args.min_interval, burst=args.burst,
                  cooldown=args.cooldown, daily_cap=args.daily_cap)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="演示期 agent 写入配额")
    parser.add_argument("--store", default=os.path.expanduser("~/.hive/agent_quota.json"))
    parser.add_argument("--min-interval", type=int, default=Policy.min_interval)
    parser.add_argument("--burst", type=int, default=Policy.burst)
    parser.add_argument("--cooldown", type=int, default=Policy.cooldown)
    parser.add_argument("--daily-cap", type=int, default=Policy.daily_cap)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_peek = sub.add_parser("status", help="看某个 agent 现在还能不能写")
    p_peek.add_argument("--agent", required=True)
    p_take = sub.add_parser("take", help="占一次额度（试跑用，不要在生产里手动调）")
    p_take.add_argument("--agent", required=True)
    p_reset = sub.add_parser("reset", help="清掉某个 agent 的额度记录")
    p_reset.add_argument("--agent", required=True)
    args = parser.parse_args(argv)

    quota = Quota(args.store, _policy_from_args(args))
    if args.cmd == "reset":
        hit = quota.reset(args.agent)
        print(f"已清空 {args.agent}" if hit else f"{args.agent} 本来就没有记录")
        return 0

    decision = quota.peek(args.agent) if args.cmd == "status" else quota.take(args.agent)
    print(json.dumps(decision.as_dict(), ensure_ascii=False))
    return 0 if decision.ok else 3


if __name__ == "__main__":
    sys.exit(main())