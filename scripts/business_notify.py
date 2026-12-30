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
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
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
SEND_SCHEMA = "hiveteam.business-notify-send/v1"
SUBSCRIPTIONS_ENV = "HIVE_BUSINESS_SUBSCRIPTIONS"
OUTBOX_ENV = "HIVE_BUSINESS_OUTBOX"
DEFAULT_SUBSCRIPTIONS_PATH = Path.home() / ".hive" / "business_subscriptions.json"
DEFAULT_OUTBOX_PATH = Path.home() / ".hive" / "business_outbox.jsonl"
SERIES_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
WEEK_RE = re.compile(r"^\d{4}-W(0[1-9]|[1-4]\d|5[0-3])$")
CHANNELS = ("dry-run", "webhook")
PAYLOAD_FORMATS = ("raw", "feishu", "email")
FORMAT_CHOICES = ("feishu", "email")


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


def format_weekly(series, week, fmt, hive_dir=None) -> dict:
    """T-1458：把某组某周周报格式化成飞书卡片 / 邮件模板（纯函数，不写 outbox）。

    复用 build_weekly_markdown 同口径正文：
      * feishu → {"msg_type":"interactive","card":{"header":{"title":{"tag":"plain_text",
        "content":"FDE 周报 <组> <week>"}},"elements":[{"tag":"markdown","content":"<正文>"}]}}
      * email  → {"subject":"FDE 周报 <组> <week>","text":"<正文>"}
    非法 series/week/format 抛 NotifyError（CLI 非零退出）。
    """
    s = validate_series(series)
    wk = validate_week(week)
    f = str(fmt or "").strip().lower()
    if f not in FORMAT_CHOICES:
        raise NotifyError("bad_format", "format 只支持 feishu 或 email")
    body = build_weekly_markdown(s, wk, hive_dir)
    title = f"FDE 周报 {s} {wk}"
    if f == "feishu":
        return {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}},
                "elements": [{"tag": "markdown", "content": body}],
            },
        }
    return {"subject": title, "text": body}


def _format_send_payload(series, week, markdown, payload_format) -> dict:
    """T-1458：按 payload_format 组装 webhook 请求体（raw 保持 v0.3 三字段结构）。"""
    pf = str(payload_format or "raw").strip().lower()
    if pf == "raw":
        return {"series": series, "week": week, "markdown": markdown or ""}
    title = f"FDE 周报 {series} {week}"
    if pf == "feishu":
        return {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}},
                "elements": [{"tag": "markdown", "content": markdown or ""}],
            },
        }
    if pf == "email":
        return {"subject": title, "text": markdown or ""}
    raise NotifyError("bad_payload_format", "payload-format 只支持 raw / feishu / email")


def _outbox_id(sub_id: str, series: str, week: str) -> str:
    raw = f"{sub_id}|{series}|{week}".encode("utf-8")
    return "ob_" + hashlib.sha1(raw).hexdigest()[:12]


def run_week(week, series=None, hive_dir=None, dry_run=False, subs_path=None,
             outbox_path=None, force=False, reports_dir=None) -> dict:
    """为活跃订阅生成周报草案写入 outbox；同 (subscription_id, series, week) 去重。

    T-1459：生成周报时同时归档 Markdown 到 HIVE_BUSINESS_REPORTS_DIR（缺省
    ~/.hive/business_reports/<series>/<week>.md）；同内容 unchanged、不同内容默认
    conflict 不覆盖（force=True 才 overwritten）；dry_run 不写归档文件。
    每条结果带 archive: {"path","action","bytes"}。
    """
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
        archive = _business_view.write_report_archive(
            sub_series, wk, markdown_cache[sub_series],
            reports_dir=reports_dir, force=bool(force), dry_run=bool(dry_run))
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
            "archive": archive,
        }
        new_entries.append(entry)
        existing_keys.add(key)
        results.append({
            "subscription_id": key[0], "series": sub_series,
            "channel": sub.get("channel"), "week": wk,
            "status": "dry_run" if dry_run else "written",
            "outbox_id": entry["id"],
            "archive": archive,
        })
    if not dry_run and new_entries:
        write_outbox(existing + new_entries, outbox_path)
    # T-1508：执行周报时按已检查/指定 series 自动记健康台账
    health_series = []
    for r in results:
        sname = str(r.get("series") or "")
        if sname and r.get("status") != "inactive" and sname not in health_series:
            health_series.append(sname)
    if series_filter and series_filter not in health_series:
        health_series.append(series_filter)
    for sname in health_series:
        try:
            _business_view.record_health_ledger(sname, hive_dir=hive_dir)
        except Exception:  # noqa: BLE001 - 健康台账写失败不影响周报生成
            pass
    return {
        "schema": RUN_SCHEMA,
        "week": wk,
        "dry_run": bool(dry_run),
        "results": results,
        "written": len(new_entries) if not dry_run else 0,
        "duplicates": sum(1 for r in results if r["status"] == "duplicate"),
        "previews": new_entries if dry_run else [],
        "health_recorded": health_series,
    }


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """T-1428：只允许重定向到 http(s)://，拒绝跳往 file:// 等非 http(s) 目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            scheme = urlparse(newurl).scheme.lower()
        except Exception:  # noqa: BLE001
            scheme = ""
        if scheme not in ("http", "https"):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


SIGNATURE_ALG = "hmac-sha256"
SIGNATURE_HEADER = "X-Hive-Signature"


def load_sign_secret(secret_file) -> bytes:
    """T-1506：读取 webhook 签名密钥字节；不存在/目录/空文件 → NotifyError(bad_secret_file)。"""
    raw_path = str(secret_file or "").strip()
    if not raw_path:
        raise NotifyError("bad_secret_file", "--secret-file 不能为空")
    p = Path(raw_path)
    if not p.exists():
        raise NotifyError("bad_secret_file", "密钥文件不存在")
    if p.is_dir():
        raise NotifyError("bad_secret_file", "密钥路径是目录，不是文件")
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise NotifyError("bad_secret_file", f"密钥文件读取失败：{exc}") from exc
    if not data:
        raise NotifyError("bad_secret_file", "密钥文件为空")
    return data


def payload_bytes(payload) -> bytes:
    """发送与签名共用的请求体字节（ensure_ascii=False 的 JSON UTF-8 字节）。"""
    return json.dumps(payload if isinstance(payload, dict) else {},
                      ensure_ascii=False).encode("utf-8")


def sign_payload(secret_bytes: bytes, body: bytes) -> str:
    """HMAC-SHA256(secret_bytes, body_bytes) 的 hex 摘要。"""
    return hmac.new(secret_bytes, body, hashlib.sha256).hexdigest()


def verify_signature(secret_bytes: bytes, body: bytes, header_value: str) -> bool:
    """校验 X-Hive-Signature: sha256=<hex>（常量时间比较）。"""
    text = str(header_value or "").strip()
    if not text.startswith("sha256="):
        return False
    expected = "sha256=" + sign_payload(secret_bytes, body)
    return hmac.compare_digest(expected, text)


def send_webhook(url, payload, timeout=2.0, secret=None) -> dict:
    """T-1428：可插拔 webhook 发送适配器（独立函数，测试可 monkeypatch）。

    POST JSON payload 到 url（仅允许 http(s)://），超时 timeout 秒；
    任何失败捕获为结构化结果，不向外抛异常：
      {"ok": bool, "status": int|None, "error": "<短原因>"}
    """
    result = {"ok": False, "status": None, "error": ""}
    if not isinstance(url, str) or urlparse(url).scheme.lower() not in ("http", "https") \
            or not urlparse(url).hostname:
        result["error"] = "bad_url"
        return result
    try:
        body = payload_bytes(payload)
    except (TypeError, ValueError) as exc:
        result["error"] = f"bad_payload: {exc}"[:120]
        return result
    send_headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "hiveteam-business-notify/1.0",
    }
    if secret is not None:
        # T-1506：对实际发送的 body 字节做 HMAC-SHA256，请求头 sha256=<hex>
        send_headers[SIGNATURE_HEADER] = "sha256=" + sign_payload(bytes(secret), body)
    req = urllib.request.Request(url, data=body, method="POST", headers=send_headers)
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            try:
                resp.read()
            except Exception:  # noqa: BLE001
                pass
        status_int = int(status) if status is not None else None
        result["status"] = status_int
        if status_int is not None and 200 <= status_int < 300:
            result["ok"] = True
        else:
            result["error"] = f"HTTP {status_int}"
    except urllib.error.HTTPError as exc:
        code = getattr(exc, "code", None)
        result["status"] = int(code) if code is not None else None
        result["error"] = f"HTTP {code}"
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if "timed out" in str(reason).lower() or "timeout" in type(reason).__name__.lower():
            result["error"] = "timeout"
        else:
            result["error"] = f"network_error: {reason}"[:120]
    except Exception as exc:  # noqa: BLE001 - 发送适配器绝不抛异常
        if "timed out" in str(exc).lower() or "timeout" in type(exc).__name__.lower():
            result["error"] = "timeout"
        else:
            result["error"] = f"{type(exc).__name__}: {exc}"[:120]
    return result


def send_outbox(week=None, subscription=None, timeout=2.0, outbox_path=None,
                retries=0, backoff=0.2, payload_format="raw", secret_file=None) -> dict:
    """T-1428/T-1458：处理 outbox 中 channel=webhook 且尚未 sent_ok 的条目。

    channel=dry-run 的条目一律跳过并计入 skipped_dry_run，不发起任何请求；
    只把这些发送结果写回 outbox（原子重写），返回投递汇总（schema
    hiveteam.business-notify-send/v1）。通过模块级 send_webhook 发送，
    便于测试 monkeypatch。

    T-1458：
      * retries（默认 0）：首次失败后再重试的次数；总尝试 = 1 + retries。
        重试前等待 min(5, backoff * 2^(k-1)) 秒（k=1 即第一次重试，backoff<=0 不等待）。
        retries=0 且失败 → status="sent_fail"（与 v0.3 一致）；
        retries>0 且全部失败 → status="dead_letter"，attempts 累计总尝试次数，
        last_error 记最后一次简短原因；成功 → status="sent_ok"。
      * payload_format：raw（默认，v0.3 三字段）| feishu | email（用周报模板作为请求体）。
    """
    wk = validate_week(week) if week else None
    sub_filter = str(subscription or "").strip()
    try:
        timeout_val = float(timeout)
    except (TypeError, ValueError):
        raise NotifyError("bad_timeout", "timeout 必须是数字（秒）")
    try:
        retries_val = int(retries)
    except (TypeError, ValueError):
        raise NotifyError("bad_retries", "retries 必须是 >=0 的整数")
    if retries_val < 0:
        raise NotifyError("bad_retries", "retries 必须是 >=0 的整数")
    try:
        backoff_val = float(backoff)
    except (TypeError, ValueError):
        raise NotifyError("bad_backoff", "backoff 必须是 >=0 的数字（秒）")
    if backoff_val < 0:
        raise NotifyError("bad_backoff", "backoff 必须是 >=0 的数字（秒）")
    pf = str(payload_format or "raw").strip().lower()
    if pf not in PAYLOAD_FORMATS:
        raise NotifyError("bad_payload_format", "payload-format 只支持 raw / feishu / email")
    # T-1506：可选 --secret-file → 发送带 X-Hive-Signature（HMAC-SHA256）；密钥不落 outbox
    secret_bytes = load_sign_secret(secret_file) if secret_file else None
    records = read_outbox(outbox_path)
    attempted = 0
    sent_ok = 0
    sent_fail = 0
    dead_letter = 0
    skipped_dry_run = 0
    skipped_sent = 0
    results = []
    changed = False
    for rec in records:
        if not isinstance(rec, dict):
            continue
        channel = str(rec.get("channel") or "")
        if channel == "dry-run":
            if secret_bytes is not None:
                # 不发请求，但按同一口径记录签名供核对（不写 secret 本身）
                try:
                    dry_payload = _format_send_payload(
                        rec.get("series"), rec.get("week"), rec.get("markdown", ""), pf)
                except NotifyError:
                    dry_payload = {"series": rec.get("series"), "week": rec.get("week"),
                                   "markdown": rec.get("markdown", "")}
                rec["signature_alg"] = SIGNATURE_ALG
                rec["signature"] = sign_payload(secret_bytes, payload_bytes(dry_payload))
                changed = True
            skipped_dry_run += 1
            continue
        if channel != "webhook":
            continue
        if wk and str(rec.get("week") or "") != wk:
            continue
        if sub_filter and sub_filter not in (str(rec.get("subscription_id") or ""),
                                            str(rec.get("id") or "")):
            continue
        if rec.get("status") in ("sent_ok", "dead_letter"):
            skipped_sent += 1
            results.append({
                "id": rec.get("id"), "subscription_id": rec.get("subscription_id"),
                "series": rec.get("series"), "week": rec.get("week"),
                "status": "skipped_sent", "attempts": rec.get("attempts", 0),
                "error": "",
            })
            continue
        attempted += 1
        target = str(rec.get("target") or "")
        try:
            payload = _format_send_payload(
                rec.get("series"), rec.get("week"), rec.get("markdown", ""), pf)
        except NotifyError:
            payload = {"series": rec.get("series"), "week": rec.get("week"),
                       "markdown": rec.get("markdown", "")}
        max_attempts = 1 + retries_val
        last_err = ""
        res = None
        if secret_bytes is not None:
            rec["signature_alg"] = SIGNATURE_ALG
            rec["signature"] = sign_payload(secret_bytes, payload_bytes(payload))
        for attempt_i in range(max_attempts):
            try:
                if secret_bytes is None:
                    res = send_webhook(target, payload, timeout_val)
                else:
                    res = send_webhook(target, payload, timeout_val, secret=secret_bytes)
            except Exception as exc:  # noqa: BLE001 - monkeypatch 抛错也按失败落 outbox
                res = {"ok": False, "status": None,
                       "error": f"{type(exc).__name__}: {exc}"[:120]}
            if not isinstance(res, dict):
                res = {"ok": False, "status": None, "error": "bad_sender_result"}
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            if res.get("ok") is True:
                break
            last_err = str(res.get("error") or "send_failed")[:120]
            if attempt_i < max_attempts - 1 and backoff_val > 0:
                delay = min(5.0, backoff_val * (2 ** attempt_i))
                if delay > 0:
                    time.sleep(delay)
        if res.get("ok") is True:
            rec["status"] = "sent_ok"
            rec["sent_at"] = _now_iso()
            rec.pop("last_error", None)
            sent_ok += 1
            results.append({
                "id": rec.get("id"), "subscription_id": rec.get("subscription_id"),
                "series": rec.get("series"), "week": rec.get("week"),
                "status": "sent_ok", "attempts": rec["attempts"], "error": "",
            })
        else:
            rec["last_error"] = last_err
            if retries_val > 0:
                rec["status"] = "dead_letter"
                dead_letter += 1
                final_status = "dead_letter"
            else:
                rec["status"] = "sent_fail"
                sent_fail += 1
                final_status = "sent_fail"
            results.append({
                "id": rec.get("id"), "subscription_id": rec.get("subscription_id"),
                "series": rec.get("series"), "week": rec.get("week"),
                "status": final_status, "attempts": rec["attempts"], "error": last_err,
            })
        changed = True
    if changed:
        write_outbox(records, outbox_path)
    out = {
        "schema": SEND_SCHEMA,
        "week": wk,
        "timeout": timeout_val,
        "retries": retries_val,
        "backoff": backoff_val,
        "payload_format": pf,
        "attempted": attempted,
        "sent_ok": sent_ok,
        "sent_fail": sent_fail,
        "dead_letter": dead_letter,
        "skipped_dry_run": skipped_dry_run,
        "skipped_sent": skipped_sent,
        "results": results,
    }
    if secret_bytes is not None:
        out["signed"] = True
        out["signature_alg"] = SIGNATURE_ALG
    return out


DEAD_LETTER_SCHEMA = "hiveteam.business-dead-letter/v1"
DEAD_LETTER_RETRY_SCHEMA = "hiveteam.business-dead-letter-retry/v1"


def list_dead_letters(outbox_path=None) -> dict:
    """T-1567：只读列出 outbox 中 status=dead_letter 的条目（不回传签名/密钥）。"""
    items = []
    for rec in read_outbox(outbox_path):
        if not isinstance(rec, dict) or str(rec.get("status") or "") != "dead_letter":
            continue
        items.append({
            "id": rec.get("id"),
            "subscription_id": rec.get("subscription_id"),
            "series": rec.get("series"),
            "week": rec.get("week"),
            "attempts": int(rec.get("attempts") or 0),
            "last_error": str(rec.get("last_error") or ""),
        })
    return {"schema": DEAD_LETTER_SCHEMA, "total": len(items), "items": items}


def retry_dead_letters(outbox_path=None, record_id=None, max_attempts=1,
                       dry_run=True, timeout=2.0, secret_file=None) -> dict:
    """T-1567：仅重投 dead_letter 条目；成功标 delivered(sent_ok)，失败保留并累计 attempts。"""
    try:
        cap = int(max_attempts)
    except (TypeError, ValueError):
        raise NotifyError("bad_max_attempts", "max-attempts 必须是 >=1 的整数")
    if cap < 1:
        raise NotifyError("bad_max_attempts", "max-attempts 必须是 >=1 的整数")
    try:
        timeout_val = float(timeout)
    except (TypeError, ValueError):
        raise NotifyError("bad_timeout", "timeout 必须是数字（秒）")
    rid = str(record_id or "").strip()
    secret_bytes = load_sign_secret(secret_file) if secret_file else None
    records = read_outbox(outbox_path)
    results = []
    changed = False
    delivered = 0
    still_dead = 0
    for rec in records:
        if not isinstance(rec, dict) or str(rec.get("status") or "") != "dead_letter":
            continue
        if rid and rid not in (str(rec.get("id") or ""), str(rec.get("subscription_id") or "")):
            continue
        attempts_before = int(rec.get("attempts") or 0)
        if dry_run:
            results.append({
                "id": rec.get("id"), "series": rec.get("series"), "week": rec.get("week"),
                "status": "would_retry", "attempts": attempts_before, "error": "",
            })
            continue
        payload = _format_send_payload(
            rec.get("series"), rec.get("week"), rec.get("markdown", ""), "raw")
        last_err = ""
        ok = False
        for _ in range(cap):
            try:
                if secret_bytes is None:
                    res = send_webhook(str(rec.get("target") or ""), payload, timeout_val)
                else:
                    res = send_webhook(str(rec.get("target") or ""), payload, timeout_val,
                                       secret=secret_bytes)
            except Exception as exc:  # noqa: BLE001 - stub 抛错按失败处理
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:120]}
            if not isinstance(res, dict):
                res = {"ok": False, "error": "bad_sender_result"}
            rec["attempts"] = int(rec.get("attempts") or 0) + 1
            if res.get("ok") is True:
                ok = True
                break
            last_err = str(res.get("error") or "send_failed")[:120]
        if ok:
            rec["status"] = "sent_ok"
            rec["sent_at"] = _now_iso()
            rec.pop("last_error", None)
            delivered += 1
            status = "delivered"
        else:
            rec["status"] = "dead_letter"
            rec["last_error"] = last_err
            still_dead += 1
            status = "dead_letter"
        changed = True
        results.append({
            "id": rec.get("id"), "series": rec.get("series"), "week": rec.get("week"),
            "status": status, "attempts": rec["attempts"], "error": last_err,
        })
    if changed:
        write_outbox(records, outbox_path)
    return {
        "schema": DEAD_LETTER_RETRY_SCHEMA,
        "dry_run": bool(dry_run),
        "id": rid or None,
        "max_attempts": cap,
        "attempted": len(results),
        "delivered": delivered,
        "still_dead": still_dead,
        "results": results,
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
    p_run.add_argument("--force", action="store_true", help="周报归档内容冲突时覆盖")
    p_run.add_argument("--reports-dir", default="", help="周报归档目录（默认环境变量/家目录）")
    p_run.add_argument("--subscriptions", default="")
    p_run.add_argument("--outbox", default="")
    p_run.add_argument("--json", action="store_true")

    p_format = sub.add_parser("format", help="生成飞书/邮件周报模板（不写 outbox）")
    p_format.add_argument("--series", required=True)
    p_format.add_argument("--week", required=True)
    p_format.add_argument("--format", required=True, help="feishu | email")
    p_format.add_argument("--hive-dir", default="", help="协调仓目录（缺省当前目录）")
    p_format.add_argument("--json", action="store_true")

    p_dl = sub.add_parser("dead-letter", help="死信列表与定向重投（T-1567）")
    dl_sub = p_dl.add_subparsers(dest="dl_cmd")
    p_dl_list = dl_sub.add_parser("list", help="列出 dead_letter 条目")
    p_dl_list.add_argument("--outbox", default="")
    p_dl_list.add_argument("--json", action="store_true")
    p_dl_retry = dl_sub.add_parser("retry", help="定向重投 dead_letter 条目")
    p_dl_retry.add_argument("--outbox", required=True, help="outbox JSONL 路径")
    p_dl_retry.add_argument("--id", default="", help="只重投指定 id / subscription_id")
    p_dl_retry.add_argument("--max-attempts", type=int, default=1,
                            help="单条最大尝试次数（默认 1）")
    p_dl_retry.add_argument("--apply", action="store_true",
                            help="真正重投；缺省 dry-run 不写 outbox")
    p_dl_retry.add_argument("--timeout", type=float, default=2.0)
    p_dl_retry.add_argument("--secret-file", default="")
    p_dl_retry.add_argument("--json", action="store_true")

    p_send = sub.add_parser("send", help="webhook 发送桩（默认仅显式 send 才发请求）")
    p_send.add_argument("--week", default="")
    p_send.add_argument("--subscription", default="")
    p_send.add_argument("--timeout", type=float, default=2.0)
    p_send.add_argument("--retries", type=int, default=0, help="首次失败后的重试次数（默认 0）")
    p_send.add_argument("--backoff", type=float, default=0.2, help="指数退避基数秒（默认 0.2，上限 5s）")
    p_send.add_argument("--payload-format", default="raw", help="raw | feishu | email（默认 raw）")
    p_send.add_argument("--outbox", default="")
    p_send.add_argument("--secret-file", default="",
                        help="T-1506：webhook HMAC-SHA256 签名密钥文件路径（不落 outbox）")
    p_send.add_argument("--json", action="store_true")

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
        if args.cmd == "format":
            payload = format_weekly(args.series, args.week, args.format,
                                    hive_dir=args.hive_dir or None)
            if args.json:
                print(json.dumps(payload, ensure_ascii=False))
            elif args.format.strip().lower() == "email":
                print(payload["subject"])
                print(payload["text"])
            else:
                print(payload["card"]["header"]["title"]["content"])
                print(payload["card"]["elements"][0]["content"])
            return 0
        if args.cmd == "dead-letter":
            if args.dl_cmd == "list":
                data = list_dead_letters(args.outbox or None)
                if args.json:
                    print(json.dumps(data, ensure_ascii=False))
                else:
                    for it in data["items"]:
                        print(f"{it['id']}  {it['series']}  {it['week']}  "
                              f"attempts={it['attempts']}  {it['last_error']}")
                    if not data["items"]:
                        print("暂无死信")
                return 0
            if args.dl_cmd == "retry":
                out = retry_dead_letters(
                    outbox_path=args.outbox, record_id=args.id or None,
                    max_attempts=args.max_attempts,
                    dry_run=not args.apply, timeout=args.timeout,
                    secret_file=args.secret_file or None)
                if args.json:
                    print(json.dumps(out, ensure_ascii=False))
                else:
                    print(f"dry_run={out['dry_run']} attempted={out['attempted']} "
                          f"delivered={out['delivered']} still_dead={out['still_dead']}")
                    for r in out["results"]:
                        print(f"{r.get('id')} {r.get('status')} attempts={r.get('attempts')}")
                return 0 if out["dry_run"] or out["still_dead"] == 0 else 1
            parser.print_help()
            return 2
        if args.cmd == "send":
            out = send_outbox(week=args.week or None,
                              subscription=args.subscription or None,
                              timeout=args.timeout,
                              outbox_path=args.outbox or None,
                              retries=args.retries,
                              backoff=args.backoff,
                              payload_format=args.payload_format,
                              secret_file=args.secret_file or None)
            if args.json:
                print(json.dumps(out, ensure_ascii=False))
            else:
                print(f"week={out['week']} attempted={out['attempted']} "
                      f"sent_ok={out['sent_ok']} sent_fail={out['sent_fail']} "
                      f"dead_letter={out['dead_letter']} "
                      f"skipped_dry_run={out['skipped_dry_run']}")
                for r in out["results"]:
                    print(f"{r.get('id')} {r.get('series')} {r.get('week')} {r.get('status')}")
            return 1 if (out["sent_fail"] > 0 or out["dead_letter"] > 0) else 0
        if args.cmd == "run":
            out = run_week(args.week, series=args.series or None,
                           hive_dir=args.hive_dir or None, dry_run=bool(args.dry_run),
                           subs_path=args.subscriptions or None,
                           outbox_path=args.outbox or None,
                           force=bool(getattr(args, "force", False)),
                           reports_dir=args.reports_dir or None)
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
