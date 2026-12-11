#!/usr/bin/env python3
"""ECS 部署验收：只读、纯标准库。

判据（缺一条即 FAIL）：
  1. nip11        https://<d>/ + Accept: application/nostr+json → 200，能解出 name/version
  2. dashboard    https://<d>/ + Accept: text/html           → 200，HTML 里有看板标识
                  （注意：不带 Accept 时同一路径返回 NIP-11 JSON —— 内容协商，实测见文档）
  3. api-summary  https://<d>/api/summary                    → 200 且是 JSON，含 generated_at
  4. freshness    summary.generated_at 距今 < --max-age-hours（默认 24h）
                  ← 这才是「部署后数据层活着」的真判据
附加（只 WARN，不判失败）：
  stream          /api/stream 是否 200 + text/event-stream
  leaderboard     /api/leaderboard.json 是否 200
  proposals       /api/proposals 是否 200

用法：
  python scripts/ecs_accept.py --domain hiveteam.quye.com
  python scripts/ecs_accept.py --domain hiveteam.quye.com --json --max-age-hours 12
退出码：0 全过；1 有 FAIL；2 网络不可达。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

UA = "hiveteam-ecs-accept/1"


def _open(url: str, accept: str | None = None, timeout: float = 15.0):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    if accept:
        req.add_header("Accept", accept)
    return urllib.request.urlopen(req, timeout=timeout)


def _text(url: str, accept: str | None = None, limit: int = 400_000) -> tuple[int, str]:
    with _open(url, accept) as r:
        return r.status, r.read(limit).decode("utf-8", "replace")


def _age_hours(iso: str, now: float | None = None) -> float | None:
    if not iso:
        return None
    s = iso.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return ((now or time.time()) - dt.timestamp()) / 3600.0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", required=True)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--max-age-hours", type=float, default=24.0)
    args = ap.parse_args(argv)

    base = f"https://{args.domain}"
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, fatal: bool = True) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "fatal": fatal})

    # 1. NIP-11
    try:
        st, body = _text(base + "/", accept="application/nostr+json")
        info = json.loads(body)
        add("nip11", st == 200 and bool(info.get("name")), f"status={st} name={info.get('name')} version={info.get('version')}")
    except Exception as e:  # noqa: BLE001
        add("nip11", False, f"{type(e).__name__}: {e}")

    # 2. 看板页（必须带 Accept: text/html，否则拿到的是 NIP-11）
    try:
        st, html = _text(base + "/", accept="text/html,application/xhtml+xml")
        hit = bool("蜂巢任务看板" in html or "系统在干什么" in html or "dashboard.html" in html)
        add("dashboard", st == 200 and hit, f"status={st} title_hit={hit} bytes={len(html)}")
    except Exception as e:  # noqa: BLE001
        add("dashboard", False, f"{type(e).__name__}: {e}")

    # 3. /api/summary
    summary = None
    try:
        st, body = _text(base + "/api/summary")
        summary = json.loads(body)
        keys = sorted(summary.keys()) if isinstance(summary, dict) else []
        add("api-summary", st == 200 and isinstance(summary, dict), f"status={st} keys={len(keys)} generated_at={summary.get('generated_at') if isinstance(summary, dict) else None}")
    except urllib.error.HTTPError as e:
        add("api-summary", False, f"HTTP {e.code}")
    except Exception as e:  # noqa: BLE001
        add("api-summary", False, f"{type(e).__name__}: {e}")

    # 4. 新鲜度
    age = _age_hours(str(summary.get("generated_at"))) if isinstance(summary, dict) else None
    if age is None:
        add("freshness", False, "拿不到 generated_at，无法判定数据是否新鲜")
    else:
        add("freshness", age <= args.max_age_hours, f"generated_at 距今 {age:.1f}h（阈值 {args.max_age_hours}h）")

    # 附加项：只 WARN
    for name, path, want in (
        ("stream", "/api/stream", "text/event-stream"),
        ("leaderboard", "/api/leaderboard.json", "json"),
        ("proposals", "/api/proposals", "json"),
    ):
        try:
            with _open(base + path) as r:
                st = r.status
                ctype = r.headers.get("Content-Type", "")
                r.read(2048)
            good = st == 200 and (want in ctype or (want == "json" and "json" in ctype))
            add(name, good, f"status={st} ctype={ctype or '-'}", fatal=False)
        except urllib.error.HTTPError as e:
            add(name, False, f"HTTP {e.code}", fatal=False)
        except Exception as e:  # noqa: BLE001
            add(name, False, f"{type(e).__name__}: {e}", fatal=False)

    fails = [c for c in checks if not c["ok"] and c["fatal"]]
    if args.json:
        print(json.dumps({"domain": args.domain, "ok": not fails, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        print(f"ECS 验收：{args.domain}")
        for c in checks:
            tag = "PASS" if c["ok"] else ("FAIL" if c["fatal"] else "WARN")
            print(f"{tag:4}  {c['name']:12} {c['detail']}")
        print("== PASS ==" if not fails else "== FAIL ==")
    return 0 if not fails else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except urllib.error.URLError as e:
        print(f"网络不可达：{e}", file=sys.stderr)
        sys.exit(2)
