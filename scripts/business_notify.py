# -*- coding: utf-8 -*-
"""T-1427 业务周报订阅与通知 outbox（纯标准库）。

  * 订阅台账：HIVE_BUSINESS_SUBSCRIPTIONS 或 ~/.hive/business_subscriptions.json
    schema: hiveteam.business-subscriptions/v1
  * outbox：HIVE_BUSINESS_OUTBOX 或 ~/.hive/business_outbox.jsonl（每行一条通知草案）
  * CLI：
      subscribe --series <组> --channel dry-run|webhook [--target URL] [--label "…"] [--json]
      list [--json]
      run --week YYYY-Www [--series <组>] [--hive-dir DIR] [--dry-run] [--json]

  * run 的周报正文复用 business_view.render_report_markdown / build_business_view，
    不另造口径；outbox 只存业务投影/正文与投递所需字段，不写密钥/token。
  * 同一 (subscription_id, series, week) 只入队一次（重复 run 记 duplicate）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import business_snapshot as _snapshot  # noqa: E402
import business_view as _business_view  # noqa: E402

SUBSCRIPTIONS_SCHEMA = "hiveteam.business-subscriptions/v1"
OUTBOX_SCHEMA = "hiveteam.business-outbox/v1"
RUN_SCHEMA = "hiveteam.business-notify-run/v1"
SUBSCRIPTIONS_ENV = "HIVE_BUSINESS_SUBSCRIPTIONS"
OUTBOX_ENV = "HIVE_BUSINESS_OUTBOX"
DEFAULT_SUBSCRIPTIONS_PATH = Path.home() / ".hive" / "business_subscriptions.json"
DEFAULT_OUTBOX_PATH = Path.home() / ".hive" / "business_outbox.jsonl"
SERIES_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
WEEK_RE = re.compile(r"^\d{4}-W(0[1-9]|[1-4]\d|5[0-3])$")
CHANNELS = ("dry-run", "webhook")


class NotifyError(ValueError):
    """带稳定错误码的通知配置/运行错误。"""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def resolve_subscriptions_path(path=None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get(SUBSCRIPTIONS_ENV, "").strip()
    if env:
        return Path(env)
    return DEFAULT_SUBSCRIPTIONS_PATH


def resolve_outbox_path(path=None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get(OUTBOX_ENV, "").strip()
    if env:
        return Path(env)
    return DEFAULT_OUTBOX_PATH


def validate_series(series) -> str:
    name = str(series or "").strip()
    if not SERIES_RE.fullmatch(name):
        raise NotifyError("bad_series", "series 需为小写字母/数字/连字符，1-32 位")
    return name


def validate_week(week) -> str:
    w = str(week or "").strip()
    if not WEEK_RE.fullmatch(w):
        raise NotifyError("bad_week", "week 需为 YYYY-Www（如 2026-W52）")
    return w


def _is_http_url(url: str) -> bool:
    if not url or any(ch.isspace() for ch in url):
        return False
    try:
        p = urlparse(url)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname)


def validate_subscription(series, channel, target="", label="") -> dict:
    s = validate_series(series)
    ch = str(channel or "").strip().lower()
    if ch not in CHANNELS:
        raise NotifyError("bad_channel", "channel 只支持 dry-run 或 webhook")
    tgt = str(target or "").strip()
    if ch == "webhook":
        if not tgt:
            raise NotifyError("target_required", "webhook 渠道必须提供 target URL")
        if not _is_http_url(tgt):
            raise NotifyError("bad_target", "target 必须是 http(s):// URL")
    elif tgt and any(ch2.isspace() for ch2 in tgt):
        raise NotifyError("bad_target", "target 不能含空白字符")
    return {
        "series": s,
        "channel": ch,
        "target": tgt,
        "label": str(label or "").strip(),
    }


def subscription_id(series, channel, target="", label="") -> str:
    raw = "|".join([str(series), str(channel), str(target or ""), str(label or "")])
    return "sub_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def load_subscriptions(path=None) -> dict:
    p = resolve_subscriptions_path(path)
    if not p.is_file():
        return {"schema": SUBSCRIPTIONS_SCHEMA, "subscriptions": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NotifyError("bad_subscriptions", str(exc))
    if not isinstance(data, dict) or not isinstance(data.get("subscriptions"), list):
        raise NotifyError("bad_subscriptions", "订阅台账格式不合法")
    subs = []
    for item in data.get("subscriptions") or []:
        if not isinstance(item, dict):
            continue
        if not item.get("id") or not item.get("series"):
            continue
        rec = dict(item)
        if "active" not in rec:
            rec["active"] = True
        subs.append(rec)
    return {"schema": SUBSCRIPTIONS_SCHEMA, "subscriptions": subs}


def save_subscriptions(data, path=None) -> Path:
    p = resolve_subscriptions_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def subscribe(series, channel, target="", label="", path=None) -> dict:
    cfg = validate_subscription(series, channel, target, label)
    data = load_subscriptions(path)
    sid = subscription_id(cfg["series"], cfg["channel"], cfg["target"], cfg["label"])
    for item in data["subscriptions"]:
        if item.get("id") == sid:
            if item.get("active") is not True:
                item["active"] = True
                save_subscriptions(data, path)
            return dict(item)
    rec = {
        "id": sid,
        "series": cfg["series"],
        "channel": cfg["channel"],
        "target": cfg["target"],
        "label": cfg["label"],
        "created_at": _now_iso(),
        "active": True,
    }
    data["subscriptions"].append(rec)
    save_subscriptions(data, path)
    return dict(rec)


def read_outbox(path=None) -> list:
    p = resolve_outbox_path(path)
    if not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def write_outbox(records, path=None) -> Path:
    p = resolve_outbox_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for rec in records or []:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, p)
    return p


def _load_cards(hive_dir) -> list:
    """从协调仓 tasks/ 读任务卡（含标题/业务结果等投影字段），供周报正文复用。"""
    base = Path(hive_dir) / "tasks"
    if not base.is_dir():
        return []
    cards = []
    seen = set()
    for p in sorted(base.rglob("*.md")):
        rel_parts = p.relative_to(base).parts
        if any(part == "archive" for part in rel_parts):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        meta = _snapshot._parse_frontmatter(text)
        if not meta:
            continue
        tid = str(meta.get("id") or p.stem).strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        series = str(meta.get("series") or "").strip()
        cards.append({
            "id": tid,
            "series": series,
            "title": str(meta.get("title") or tid).strip(),
            "state": str(meta.get("state") or "").strip().lower(),
            "priority": str(meta.get("priority") or "").strip(),
            "owner": str(meta.get("owner") or "").strip(),
            "result_agent": str(meta.get("owner") or "").strip(),
            "updated_at": str(meta.get("updated_at") or meta.get("created") or "").strip(),
            "finished_at": str(meta.get("finished_at") or "").strip(),
            "paths": [],
            "needs": [],
            "verify": [],
            "discovery_status": str(meta.get("discovery_status") or "").strip(),
            "business_outcome": str(meta.get("business_outcome") or "").strip(),
            "demo_ref": str(meta.get("demo_ref") or "").strip(),
            "blocked_reason": str(meta.get("blocked_reason") or "").strip(),
        })
    return cards


def build_weekly_markdown(series, week, hive_dir=None) -> str:
    """生成某组某周的周报 Markdown（复用 business_view 的视图与 report 模板）。"""
    coord = Path(hive_dir) if hive_dir else Path.cwd()
    cards = _load_cards(coord)
    view = _business_view.build_business_view(cards, str(coord), None, series=series)
    return _business_view.render_report_markdown(view, today=week)


def _outbox_id(sub_id: str, series: str, week: str) -> str:
    raw = f"{sub_id}|{series}|{week}".encode("utf-8")
    return "ob_" + hashlib.sha1(raw).hexdigest()[:12]


def run_week(week, series=None, hive_dir=None, dry_run=False, subs_path=None,
             outbox_path=None) -> dict:
    """为活跃订阅生成周报草案写入 outbox；同 (subscription_id, series, week) 去重。"""
    wk = validate_week(week)
    series_filter = validate_series(series) if series else None
    data = load_subscriptions(subs_path)
    existing = read_outbox(outbox_path)
    existing_keys = {
        (str(r.get("subscription_id") or ""), str(r.get("series") or ""), str(r.get("week") or ""))
        for r in existing
    }
    results = []
    new_entries = []
    markdown_cache = {}
    for sub in data.get("subscriptions") or []:
        if sub.get("active") is not True:
            results.append({
                "subscription_id": sub.get("id"), "series": sub.get("series"),
                "channel": sub.get("channel"), "week": wk, "status": "inactive",
            })
            continue
        sub_series = str(sub.get("series") or "")
        if series_filter and sub_series != series_filter:
            continue
        key = (str(sub.get("id") or ""), sub_series, wk)
        if key in existing_keys:
            results.append({
                "subscription_id": key[0], "series": sub_series,
                "channel": sub.get("channel"), "week": wk, "status": "duplicate",
            })
            continue
        if sub_series not in markdown_cache:
            markdown_cache[sub_series] = build_weekly_markdown(sub_series, wk, hive_dir)
        entry = {
            "id": _outbox_id(key[0], sub_series, wk),
            "subscription_id": key[0],
            "series": sub_series,
            "week": wk,
            "channel": str(sub.get("channel") or ""),
            "target": str(sub.get("target") or ""),
            "created_at": _now_iso(),
            "markdown": markdown_cache[sub_series],
            "status": "draft",
            "attempts": 0,
        }
        new_entries.append(entry)
        existing_keys.add(key)
        results.append({
            "subscription_id": key[0], "series": sub_series,
            "channel": sub.get("channel"), "week": wk,
            "status": "dry_run" if dry_run else "written",
            "outbox_id": entry["id"],
        })
    if not dry_run and new_entries:
        write_outbox(existing + new_entries, outbox_path)
    return {
        "schema": RUN_SCHEMA,
        "week": wk,
        "dry_run": bool(dry_run),
        "results": results,
        "written": len(new_entries) if not dry_run else 0,
        "duplicates": sum(1 for r in results if r["status"] == "duplicate"),
        "previews": new_entries if dry_run else [],
    }


def list_subscriptions(subs_path=None) -> dict:
    return load_subscriptions(subs_path)


def _emit(payload: dict, as_json: bool, human: str) -> None:
    print(json.dumps(payload, ensure_ascii=False) if as_json else human)


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="业务周报订阅与通知 outbox（T-1427）")
    sub = parser.add_subparsers(dest="cmd")

    p_sub = sub.add_parser("subscribe", help="新增/幂等订阅")
    p_sub.add_argument("--series", required=True)
    p_sub.add_argument("--channel", required=True, help="dry-run | webhook")
    p_sub.add_argument("--target", default="")
    p_sub.add_argument("--label", default="")
    p_sub.add_argument("--subscriptions", default="", help="订阅台账路径（默认环境变量/家目录）")
    p_sub.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list", help="列出订阅")
    p_list.add_argument("--subscriptions", default="")
    p_list.add_argument("--json", action="store_true")

    p_run = sub.add_parser("run", help="按周生成通知草案写入 outbox")
    p_run.add_argument("--week", required=True)
    p_run.add_argument("--series", default="")
    p_run.add_argument("--hive-dir", default="", help="协调仓目录（缺省当前目录）")
    p_run.add_argument("--dry-run", action="store_true", help="只计算打印，不写 outbox")
    p_run.add_argument("--subscriptions", default="")
    p_run.add_argument("--outbox", default="")
    p_run.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "subscribe":
            rec = subscribe(args.series, args.channel, args.target, args.label,
                            path=args.subscriptions or None)
            _emit(rec, args.json, f"subscribed: {rec['id']} series={rec['series']} channel={rec['channel']}")
            return 0
        if args.cmd == "list":
            data = list_subscriptions(args.subscriptions or None)
            if args.json:
                print(json.dumps(data, ensure_ascii=False))
            else:
                for s in data["subscriptions"]:
                    print(f"{s['id']}  {s['series']}  {s['channel']}  active={s.get('active', True)}")
                if not data["subscriptions"]:
                    print("暂无订阅")
            return 0
        if args.cmd == "run":
            out = run_week(args.week, series=args.series or None,
                           hive_dir=args.hive_dir or None, dry_run=bool(args.dry_run),
                           subs_path=args.subscriptions or None,
                           outbox_path=args.outbox or None)
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(f"week={out['week']} written={out['written']} duplicates={out['duplicates']}")
                for r in out["results"]:
                    print(f"{r.get('subscription_id')} {r.get('series')} {r.get('week')} {r.get('status')}")
            return 0
        parser.print_help()
        return 2
    except NotifyError as exc:
        print(json.dumps({"error": exc.code, "detail": exc.detail}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(_main())
