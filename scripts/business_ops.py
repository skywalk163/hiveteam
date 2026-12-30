# -*- coding: utf-8 -*-
"""T-1559：业务运营总览（只读、纯函数、业务口径）。

build_business_ops(cards, series) 汇总单组运营指标：
  * 卡总数 / done / blocked / verify 卡完成数；
  * demo 覆盖数（按 demo_ref 形状合法口径）；
  * 健康状态（复用 business_view.check_business_health）；
  * 近 24h 审计失败数（按 HIVE_BUSINESS_SHARE_AUDIT 的 ok=false 记录）；
  * 活跃分享令牌数（未吊销、未过期、属于本组）；
  * 订阅数（复用 business_view.list_business_subscriptions，target 脱敏）。

输出 schema：hiveteam.business-ops/v1。不写文件、不接 POST、不暴露内部路径或 token。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from typing import Any

import business_view as bv

OPS_SCHEMA = "hiveteam.business-ops/v1"
AUDIT_WINDOW_HOURS = 24


def _now_dt(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    ts = bv._parse_iso_ts(str(now))
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(float(ts), tz=timezone.utc)
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc)


def _iso(dt) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _is_verify_card(card: dict) -> bool:
    role = str(card.get("series_role") or "").strip().lower()
    title = str(card.get("title") or "").lower()
    return role == "verify" or "verify" in title or "核验" in title


def _active_shares(series, now_dt, ledger_path=None, revoked_path=None) -> int:
    try:
        import business_share as bs
        rows = bs.list_shares(ledger_path)
        revoked = bs.load_revoked(revoked_path)
    except Exception:  # noqa: BLE001 - 台账缺失/坏文件按空处理，不 500
        return 0
    now_ts = now_dt.timestamp()
    count = 0
    for row in rows:
        if not isinstance(row, dict) or str(row.get("series") or "") != series:
            continue
        jti = str(row.get("jti") or "")
        if jti and isinstance(revoked, dict) and jti in revoked:
            continue
        revoked_at = row.get("revoked_at")
        if revoked_at not in (None, ""):
            continue
        exp = row.get("exp")
        try:
            if exp is not None and float(exp) <= now_ts:
                continue
        except (TypeError, ValueError):
            continue
        count += 1
    return count


def build_business_ops(cards, series, hive_dir=None, status_map=None, now=None,
                       audit_path=None, ledger_path=None, revoked_path=None,
                       subs_path=None, health_ledger_path=None) -> dict:
    """汇总单组运营总览；所有数据源缺失时按空/零返回，不抛异常。"""
    name = str(series or "").strip()
    now_dt = _now_dt(now)
    scoped = [c for c in (cards or [])
              if isinstance(c, dict) and str(c.get("series") or "").strip() == name]

    total = len(scoped)
    done = sum(1 for c in scoped if str(c.get("state") or "").lower() == "done")
    blocked = sum(1 for c in scoped if bv._is_blocked(c))
    verify_cards = [c for c in scoped if _is_verify_card(c)]
    verify_total = len(verify_cards)
    verify_done = sum(1 for c in verify_cards
                      if str(c.get("state") or "").lower() == "done")
    demo_covered = sum(1 for c in scoped
                       if bv.classify_demo_ref(c.get("demo_ref")).get("shape_ok"))

    health = bv.check_business_health(name, hive_dir=hive_dir, now=now_dt,
                                      ledger_path=health_ledger_path)
    health_failed = [str(ch.get("name") or "") for ch in (health.get("checks") or [])
                     if isinstance(ch, dict) and not ch.get("ok")]

    since = _iso(now_dt - timedelta(hours=AUDIT_WINDOW_HOURS))
    until = _iso(now_dt)
    try:
        failed_24h = len(bv._audit_filtered_records(
            series=name, ok=False, audit_path=audit_path,
            from_time=since, to_time=until))
    except Exception:  # noqa: BLE001 - 审计台账坏行已跳过，这里兜底异常格式
        failed_24h = 0

    active_tokens = _active_shares(name, now_dt, ledger_path=ledger_path,
                                   revoked_path=revoked_path)
    subscriptions = bv.list_business_subscriptions(name, subs_path=subs_path)

    return {
        "schema": OPS_SCHEMA,
        "series": name,
        "generated_at": _iso(now_dt),
        "cards": {
            "total": total,
            "done": done,
            "blocked": blocked,
            "verify_total": verify_total,
            "verify_done": verify_done,
        },
        "demo": {
            "covered": demo_covered,
            "total": total,
            "ratio": round(demo_covered / total, 4) if total else 0.0,
        },
        "health": {
            "status": health.get("status", "warn"),
            "failed": health_failed,
        },
        "audit": {
            "failed_24h": failed_24h,
            "window_hours": AUDIT_WINDOW_HOURS,
        },
        "share": {
            "active_tokens": active_tokens,
        },
        "subscriptions": {
            "total": len(subscriptions.get("subscriptions") or []),
        },
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="业务运营总览（只读 JSON）")
    parser.add_argument("series", help="业务组名")
    parser.add_argument("--status-json", default="", help="状态快照 JSON 路径")
    parser.add_argument("--hive-dir", default="", help="协调仓路径")
    args = parser.parse_args(argv)

    cards = []
    if args.status_json and Path(args.status_json).is_file():
        try:
            data = json.loads(Path(args.status_json).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cards = list((data.get("tasks") or data.get("cards") or []))
            elif isinstance(data, list):
                cards = data
        except (OSError, ValueError):
            cards = []
    payload = build_business_ops(cards, args.series, hive_dir=args.hive_dir or None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
