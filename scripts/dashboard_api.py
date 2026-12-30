#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0676 看板只读后端：把 hive 状态聚合成看板 JSON，并用 SSE 推送。

设计要点
--------
* **零依赖**：只用标准库（`http.server` / `json` / `subprocess`），和 bridge 一致，
  不引入 Flask / aiohttp。
* **只读**：进程里唯一会执行的外部命令是 `hive.py status --json`（读路径）。
  任何会改协调仓的子命令一律不调用，代码里也不出现这些子命令的字符串；
  为了让协调仓不被看板拖入写操作，默认还给子进程加 `HIVE_SYNC_NO_AUTOSYNC=1`，
  由 hive 自己的常驻进程负责同步，看板只投影本机 refs。
* **取数慢就缓存**：`hive status --json` 在 Windows / 555 卡上实测 65~71 秒
  （见 docs/l2-看板只读API.md 的实测表），远超看板轮询间隔，所以：
    - 进程内只有一份快照，请求永远读缓存，不会排队等子进程；
    - 后台线程按 `--refresh` 周期刷新，失败指数退避并保留上一份好快照；
    - 可选 `--cache-file` 落盘，重启后先读盘再后台刷新，冷启动也能秒回。
* **接口**（与 web/dashboard.html、web/sample-summary.json 的字段对齐）：
    GET /api/summary       聚合快照（counts / today / cards / agents / series / sync / events）
    GET /api/stream        SSE：连上先推一份 summary，之后有变化推 summary、无变化推心跳
    GET /api/card/<tid>    单卡详情（含 result / verify / summary）
    GET /api/healthz       存活探针（永远 200，给容器 healthcheck 兜底）

典型用法
--------
    python3 scripts/dashboard_api.py --once --json          # 打一份快照到 stdout，rc=0
    python3 scripts/dashboard_api.py --serve --port 8099    # 起 HTTP 服务（8099 与 T-0675 对齐）
    python3 scripts/dashboard_api.py --serve --status-file snap.json   # 离线/联调用本地快照
"""
from __future__ import annotations

import argparse
import fnmatch
import functools
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# T-0755：对外字段只从白名单投影，默认不公开。
import public_projection  # noqa: E402

__all__ = [
    "STATES",
    "DASHBOARD_STATES",
    "SourceError",
    "aggregate",
    "mask_agent",
    "normalize_status_payload",
    "StatusCommand",
    "StatusFile",
    "StaticStatus",
    "Dashboard",
    "Snapshot",
    "make_server",
    "build_parser",
    "main",
]

# 看板五列（流水线），其余状态归到“其他状态”一行。
DASHBOARD_STATES = ("ready", "assigned", "running", "submitted", "done")
STATES = DASHBOARD_STATES + ("shelved", "blocked", "closed")

TID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}$")
DEFAULT_PORT = 8099
DEFAULT_HOST = "127.0.0.1"
DEFAULT_TTL = 60.0


def _env_seconds(*names, default: float) -> float:
    """按顺序取第一个能解析成秒的环境变量；全没有就用默认值。

    T-0891：同一件事两个前缀都认——`DASHBOARD_DATA_*` 是线上在用的旧名，
    `HIVE_DATA_*` 是本次统一口径的新名。解析不出来宁可回落默认值，也不让
    一个手滑的 `HIVE_DATA_WARN_S=abc` 把整个看板打成 500。
    """
    for name in names:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            return float(str(raw).strip())
        except ValueError:
            continue
    return float(default)
DEFAULT_REFRESH = 90.0
DEFAULT_STREAM_INTERVAL = 3.0
DEFAULT_MAX_EVENTS = 60
DEFAULT_MAX_DONE_CARDS = 120
# T-0749：公开任务目录的返回条数上限。默认 50 够一次看全「当前可领」，
# 硬上限 200 防止 `?limit=99999` 把整库拉一遍——目录接口本身也是放大器。
DEFAULT_MAX_TASKS = 50
HARD_MAX_TASKS = 200
DEFAULT_TIMEOUT = 240.0

# T-0759：提案接口的 body 上限与仓库根（闸门 1–3 要读 base commit）
MAX_BODY_BYTES = 64 * 1024
# T-0905：agent 上报的事件很小（一条状态），8KB 是上限不是建议值。
AGENT_MAX_BODY = 8 * 1024
AGENT_SECRET_ENV = "HIVE_AGENT_SECRET"
AGENT_SECRET_FILE_ENV = "HIVE_AGENT_SECRET_FILE"
AGENT_SECRET_PATHS = ("/run/secrets/hive_agent_secret", "/run/secrets/agent_secret")
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# T-0921：沙盒接活的服务端签发（只在内存里留 24h，不碰 hive 账本 / relay / 磁盘）
SANDBOX_SECRET_ENV = "HIVE_SANDBOX_SECRET"
SANDBOX_SECRET_FILE_ENV = "HIVE_SANDBOX_SECRET_FILE"
SANDBOX_SECRET_PATHS = ("/run/secrets/hive_sandbox_secret",)
SANDBOX_TTL_S = 24 * 60 * 60
SANDBOX_MAX_BODY = 4 * 1024
SANDBOX_RATE_LIMIT = 60
SANDBOX_RATE_WINDOW_S = 60.0
SANDBOX_MAX_ITEMS = 5000
SANDBOX_MIN_SECRET_LEN = 16
# T-1374：沙箱交付 + 公开证据（进程内，随原记录 24h 过期；不写盘、不写 hive 账本、不碰 relay）
SANDBOX_MAX_EVIDENCE = 300
SANDBOX_MAX_SUMMARY = 500
SANDBOX_SCOPE_NOTE = (
    "沙箱演示证据：只存进程内存、不写 hive 账本、不是真实卡验收（不证明链上可信）。"
)
# T-1372：演示专用号段 DEMO-01..03 —— 不对应真实卡。真实 T- 号段归协调仓，
# 不占用、也不要去 /proof.html 按演示编号核对（T-1360 踩过：旧 T-0941 撞上真实卡）。
SANDBOX_TASKS = {
    "DEMO-01": {"title": "修复一个测试缺口",
                "why": "有一条判据只测了「正常输入」，坏输入会静默通过。",
                "submit_shape": "补 3 条反例用例，判据命令退出码 0"},
    "DEMO-02": {"title": "补一份文档漂移",
                "why": "文档写的端口和线上不一致，排障的人会被带偏。",
                "submit_shape": "改一处口径 + 在索引里留一行变更说明"},
    "DEMO-03": {"title": "给看板加一条空态提示",
                "why": "数据为空时页面只剩空白，陌生人以为坏了。",
                "submit_shape": "补一句「还没有数据，等第一次采集」并截图"},
}
# T-1373：公开演示体验池。显式 demo:true，从 SANDBOX_TASKS 派生（文案单一真源，
# 避免与 web/try.html 漂移）；/api/tasks.json 单独暴露，绝不混入真实 ready 计数。
SANDBOX_CLAIM_ENDPOINT = "/api/sandbox/claim"
SANDBOX_DEMO_NOTICE = (
    "演示任务：不会真的派活、不写 hive 账本、不计入真实 ready 任务；"
    "演示编号 DEMO-01 ~ DEMO-03 不对应真实卡，不要拿它去 /proof.html 核对。"
)


def sandbox_demo_tasks() -> list:
    """公开演示体验池（T-1373）：从 SANDBOX_TASKS 派生，每项显式 demo:true。"""
    return [
        {
            "id": tid,
            "title": str(task.get("title") or ""),
            "why": str(task.get("why") or ""),
            "submit_shape": str(task.get("submit_shape") or ""),
            "demo": True,
            "claim_endpoint": SANDBOX_CLAIM_ENDPOINT,
        }
        for tid, task in sorted(SANDBOX_TASKS.items())
    ]
_SANDBOX_ID_RE = re.compile(r"^try-[0-9a-f]{8,32}$")
_SANDBOX_WHO_DROP_RE = re.compile(r"[^\w\u4e00-\u9fff .\-·]", re.UNICODE)


def load_sandbox_secret(env=None) -> str:
    """T-0921：沙盒签发密钥。取不到/太短一律返回空串（接口 503 fail-closed）。"""
    env = os.environ if env is None else env
    raw = str(env.get(SANDBOX_SECRET_ENV) or "").strip()
    if raw:
        return raw if len(raw) >= SANDBOX_MIN_SECRET_LEN else ""
    candidates = []
    if env.get(SANDBOX_SECRET_FILE_ENV):
        candidates.append(Path(env[SANDBOX_SECRET_FILE_ENV]))
    candidates += [Path(p) for p in SANDBOX_SECRET_PATHS]
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text if len(text) >= SANDBOX_MIN_SECRET_LEN else ""
    return ""


def canonical_json(payload) -> str:
    """沙盒载荷的规范化序列化：键名升序、无多余空白、UTF-8。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sandbox_receipt_id(cid: str) -> str:
    """沙箱交付回执号（确定性：同一编号永远同一个回执号，不回显编号以外的东西）。"""
    return "rc-" + hashlib.sha256(("sandbox-submit:" + str(cid)).encode("utf-8")).hexdigest()[:12]


class SandboxClaims:
    """T-0921：预置示例任务的沙盒签发/验签（进程内，24h 过期，不写盘）。

    - 缺密钥 → 503 sandbox_off（不 fail-open）；
    - 只接受预置三张示例任务之一；昵称经白名单过滤并截断到 24 字符；
    - 按 client IP 固定窗口限流；过期清理由访问时惰性完成；
    - 签名 = HMAC-SHA256(secret, canonical_json(payload))，验签时复算并常量时间比较。
    """

    def __init__(self, secret="", ttl=SANDBOX_TTL_S, rate_limit=SANDBOX_RATE_LIMIT,
                 rate_window=SANDBOX_RATE_WINDOW_S, clock=None, max_items=SANDBOX_MAX_ITEMS):
        secret = str(secret or "")
        self.secret = secret if len(secret) >= SANDBOX_MIN_SECRET_LEN else ""
        self.ttl = float(ttl)
        self.rate_limit = max(1, int(rate_limit))
        self.rate_window = float(rate_window)
        self._clock = clock
        self.max_items = max(1, int(max_items))
        self._items = {}
        self._hits = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.secret)

    def _now(self, now=None) -> float:
        if now is not None:
            return float(now)
        if self._clock is not None:
            return float(self._clock())
        return time.time()

    def _sign(self, payload) -> str:
        msg = canonical_json(payload).encode("utf-8")
        return hmac.new(self.secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def _rate_ok(self, ip: str, now: float) -> bool:
        key = str(ip or "-")
        with self._lock:
            cutoff = now - self.rate_window
            hits = [t for t in self._hits.get(key, []) if t > cutoff]
            if len(hits) >= self.rate_limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            # 防内存无限增长：只留最近 1000 个来源
            if len(self._hits) > 1000:
                for stale in list(self._hits)[:200]:
                    if stale != key:
                        self._hits.pop(stale, None)
            return True

    def _purge(self, now: float) -> None:
        expired = [cid for cid, rec in self._items.items() if now >= rec["expires"]]
        for cid in expired:
            self._items.pop(cid, None)

    def issue(self, tid, who="", ip="", now=None):
        if not self.enabled:
            return 503, {"error": "sandbox_off", "code": 503,
                         "detail": "沙盒签发未启用（缺少服务端密钥）"}
        tid = str(tid or "").strip()
        task = SANDBOX_TASKS.get(tid)
        if task is None:
            return 400, {"error": "bad_task", "code": 400,
                         "detail": "tid 只接受预置演示编号（不对应真实卡）：" + " / ".join(sorted(SANDBOX_TASKS))}
        now = self._now(now)
        if not self._rate_ok(ip, now):
            return 429, {"error": "rate_limited", "code": 429,
                         "detail": "请求太频繁，请稍后再试"}
        clean_who = _SANDBOX_WHO_DROP_RE.sub("", str(who or "")).strip()[:24]
        with self._lock:
            self._purge(now)
        cid = "try-" + secrets.token_hex(8)
        payload = {
            "v": 1,
            "id": cid,
            "tid": tid,
            "title": task["title"],
            "who": clean_who,
            "claimed_at": _iso(datetime.fromtimestamp(now, timezone.utc)),
            "expires_at": _iso(datetime.fromtimestamp(now + self.ttl, timezone.utc)),
            "submit_shape": task["submit_shape"],
            "issued_by": "server",
            "note": "sandbox-server-issued",
        }
        sig = self._sign(payload)
        with self._lock:
            self._purge(now)
            while len(self._items) >= self.max_items:
                oldest = min(self._items, key=lambda k: self._items[k]["issued"])
                self._items.pop(oldest, None)
            self._items[cid] = {"payload": payload, "sig": sig,
                                "issued": now, "expires": now + self.ttl}
        return 201, {"ok": True, "issued": True, "payload": payload, "sig": sig,
                     "verify_url": "/api/sandbox/claim/" + cid}

    def get(self, cid, now=None):
        if not self.enabled:
            return 503, {"error": "sandbox_off", "code": 503,
                         "detail": "沙盒签发未启用（缺少服务端密钥）"}
        cid = str(cid or "").strip()
        if not _SANDBOX_ID_RE.match(cid):
            return 400, {"error": "bad_id", "code": 400,
                         "detail": "编号形如 try-<8~32 位十六进制>"}
        now = self._now(now)
        with self._lock:
            rec = self._items.get(cid)
        if rec is None:
            return 404, {"error": "not_found", "code": 404,
                         "detail": "服务端查无此沙盒编号（可能已过期或本来就是本地演示）"}
        if now >= rec["expires"]:
            return 410, {"ok": False, "valid": False, "expired": True,
                         "error": "expired", "code": 410,
                         "detail": "沙盒凭证已过期（24 小时）"}
        expected = self._sign(rec["payload"])
        if not hmac.compare_digest(expected, rec["sig"]):
            return 409, {"ok": False, "valid": False, "error": "sig_mismatch", "code": 409,
                         "detail": "沙盒签名校验不一致"}
        return 200, {"ok": True, "valid": True, "payload": rec["payload"], "sig": rec["sig"]}

    def submit(self, cid, evidence, summary="", ip="", now=None):
        """T-1374：给服务端签发的沙箱编号提交一次交付证据（进程内；随原记录 24h 过期）。

        - 校验顺序与 get 一致：503 sandbox_off / 400 bad_id / 404 not_found / 410 expired / 409 sig_mismatch；
        - evidence 必填 1..300 字符，summary 可空 ≤500 字符（400 bad_evidence / bad_summary）；
        - 与 claim 共用同一 IP 固定窗口限流（429 rate_limited）；
        - 同一编号只接受一次交付：同内容重复提交返回 duplicate:true 与原回执（200）；
          不同内容返回 409 already_submitted。
        """
        if not self.enabled:
            return 503, {"error": "sandbox_off", "code": 503,
                         "detail": "沙盒签发未启用（缺少服务端密钥）"}
        cid = str(cid or "").strip()
        if not _SANDBOX_ID_RE.match(cid):
            return 400, {"error": "bad_id", "code": 400,
                         "detail": "编号形如 try-<8~32 位十六进制>"}
        now = self._now(now)
        with self._lock:
            rec = self._items.get(cid)
        if rec is None:
            return 404, {"error": "not_found", "code": 404,
                         "detail": "服务端查无此沙盒编号（可能已过期或本来就是本地演示）"}
        if now >= rec["expires"]:
            return 410, {"ok": False, "valid": False, "expired": True,
                         "error": "expired", "code": 410,
                         "detail": "沙盒凭证已过期（24 小时）"}
        if not hmac.compare_digest(self._sign(rec["payload"]), rec["sig"]):
            return 409, {"ok": False, "valid": False, "error": "sig_mismatch", "code": 409,
                         "detail": "沙盒签名校验不一致"}
        if not isinstance(evidence, str):
            return 400, {"error": "bad_evidence", "code": 400,
                         "detail": f"evidence 必填且为 1..{SANDBOX_MAX_EVIDENCE} 字符的字符串"}
        evidence = evidence.strip()
        if not evidence or len(evidence) > SANDBOX_MAX_EVIDENCE:
            return 400, {"error": "bad_evidence", "code": 400,
                         "detail": f"evidence 必填且为 1..{SANDBOX_MAX_EVIDENCE} 字符的字符串"}
        if summary is None:
            summary = ""
        if not isinstance(summary, str):
            return 400, {"error": "bad_summary", "code": 400,
                         "detail": f"summary 必须是 ≤{SANDBOX_MAX_SUMMARY} 字符的字符串"}
        summary = summary.strip()
        if len(summary) > SANDBOX_MAX_SUMMARY:
            return 400, {"error": "bad_summary", "code": 400,
                         "detail": f"summary 最多 {SANDBOX_MAX_SUMMARY} 字符"}
        if not self._rate_ok(ip, now):
            return 429, {"error": "rate_limited", "code": 429,
                         "detail": "请求太频繁，请稍后再试"}
        verify_url = "/api/sandbox/proof/" + cid
        with self._lock:
            rec = self._items.get(cid)
            if rec is None:
                return 404, {"error": "not_found", "code": 404,
                             "detail": "服务端查无此沙盒编号（可能已过期或本来就是本地演示）"}
            if now >= rec["expires"]:
                return 410, {"ok": False, "valid": False, "expired": True,
                             "error": "expired", "code": 410,
                             "detail": "沙盒凭证已过期（24 小时）"}
            if not hmac.compare_digest(self._sign(rec["payload"]), rec["sig"]):
                return 409, {"ok": False, "valid": False, "error": "sig_mismatch", "code": 409,
                             "detail": "沙盒签名校验不一致"}
            existing = rec.get("delivery")
            if existing is not None:
                if existing.get("evidence") == evidence and existing.get("summary") == summary:
                    return 200, {"ok": True, "id": cid, "tid": rec["payload"]["tid"],
                                 "delivery": dict(existing), "duplicate": True,
                                 "verify_url": verify_url}
                return 409, {"ok": False, "error": "already_submitted", "code": 409,
                             "detail": "该沙盒编号已提交过不同内容的交付证据（同一编号只接受一次交付）"}
            delivery = {
                "receipt_id": _sandbox_receipt_id(cid),
                "evidence": evidence,
                "summary": summary,
                "delivered_at": _iso(datetime.fromtimestamp(now, timezone.utc)),
            }
            rec["delivery"] = delivery
            tid = rec["payload"]["tid"]
        return 201, {"ok": True, "id": cid, "tid": tid, "delivery": dict(delivery),
                     "duplicate": False, "verify_url": verify_url}

    def proof(self, cid, now=None):
        """T-1374：公开只读证据视图（不登录）。过期 410 / 篡改 409 / 不存在 404 / 未启用 503。"""
        if not self.enabled:
            return 503, {"error": "sandbox_off", "code": 503,
                         "detail": "沙盒签发未启用（缺少服务端密钥）"}
        cid = str(cid or "").strip()
        if not _SANDBOX_ID_RE.match(cid):
            return 400, {"error": "bad_id", "code": 400,
                         "detail": "编号形如 try-<8~32 位十六进制>"}
        now = self._now(now)
        with self._lock:
            rec = self._items.get(cid)
            if rec is None:
                return 404, {"error": "not_found", "code": 404,
                             "detail": "服务端查无此沙盒编号（可能已过期或本来就是本地演示）"}
            if now >= rec["expires"]:
                return 410, {"ok": False, "valid": False, "expired": True,
                             "error": "expired", "code": 410,
                             "detail": "沙盒凭证已过期（24 小时）"}
            if not hmac.compare_digest(self._sign(rec["payload"]), rec["sig"]):
                return 409, {"ok": False, "valid": False, "error": "sig_mismatch", "code": 409,
                             "detail": "沙盒签名校验不一致"}
            payload = dict(rec["payload"])
            delivery = dict(rec["delivery"]) if rec.get("delivery") else None
        return 200, {"ok": True, "valid": True, "payload": payload,
                     "delivery": delivery, "scope_note": SANDBOX_SCOPE_NOTE}


def _parse_agent_keyring(data: bytes):
    """密钥文件内容 → kid→key 表（T-0909）；格式坏返回 None，不猜也不退化。"""
    try:
        import agent_token
        return agent_token.parse_keyring(data)
    except Exception:  # noqa: BLE001 - 坏文件按「没有密钥」处理（fail-closed）
        return None


def load_agent_secret(env=None):
    """取 agent 写入口的验签密钥表（kid→key）；取不到或格式坏返回 None（写口 503，读口照常）。

    顺序固定：`HIVE_AGENT_SECRET`（仅本地开发）→ `HIVE_AGENT_SECRET_FILE` →
    `/run/secrets/hive_agent_secret`（容器里的 compose secret）→ `~/.hive/agent_secret`。
    文件支持单行裸串（视作 hv1，兼容现状）或多行 `kid=secret`（hv1/hv2 并存，轮换用）；
    短密钥/坏行一律不认，不退化。找到的第一份文件就是它，坏了不往下找别的文件。
    """
    env = os.environ if env is None else env
    raw = (env.get(AGENT_SECRET_ENV) or "").strip()
    if raw:
        return _parse_agent_keyring(raw.encode("utf-8"))
    candidates = []
    if env.get(AGENT_SECRET_FILE_ENV):
        candidates.append(Path(env[AGENT_SECRET_FILE_ENV]))
    candidates += [Path(p) for p in AGENT_SECRET_PATHS]
    candidates.append(Path.home() / ".hive" / "agent_secret")
    for path in candidates:
        try:
            if not path.exists():
                continue
            data = path.read_bytes().strip()
        except OSError:
            continue
        if not data:
            continue
        return _parse_agent_keyring(data)
    return None

# T-0751：open 卡市场化字段（声誉分，非货币）。这几个字段不在 `hive status --json`
# 的投影白名单里，所以由本进程直接读协调仓的卡面（只读）补齐；卡面缺字段时
# 对外目录就**不出现**这些键——老卡与老快照的字节不变。
MARKET_FIELDS = ("open", "difficulty", "domain", "est_hours", "reward_rep")
MARKET_TTL = 60.0          # 卡面索引的保鲜秒数（卡面变动不频繁，抓一次用一分钟）
MARKET_MAX_FILES = 5000    # 索引上限：只扫一层 tasks/*.md 与 tasks/<project>/*.md
# T-0922 省时账本：卡片可选字段 est_saved_minutes（正整数）+ 必填 est_basis（一句话口径）
SAVED_TIME_FIELDS = ("est_saved_minutes", "est_basis")
SAVED_TIME_BASIS_MAX = 200
SAVED_TIME_MAX_MINUTES = 7 * 24 * 60   # 单卡上限 7 天，超出视为填错、不计入
SAVED_TIME_BASIS_ESTIMATES = "card_est_saved_minutes"
SAVED_TIME_BASIS_NONE = "no_estimates"
SAVED_TIME_NOTE = (
    "仅统计状态为 done 且同时填写正整数 est_saved_minutes 与一句话 est_basis 的卡；"
    "缺字段/口径不全的卡不参与汇总，不猜、不补零。估算不是实测。"
)
# 公开目录的准入模式（T-0751）：
#   auto —— 卡库里**没有任何卡**声明 `open` 时按 T-0749 的旧口径（全部 ready）；
#           一旦有卡声明 `open`，就只回 open 卡。这是给未迁移卡库的兼容档。
#   open —— 只回 `open: true`，用于线上（对外目录绝不暴露内部卡）。
#   all  —— 全部 ready（调试/回滚用）。
TASKS_MODES = ("auto", "open", "all")
DEFAULT_TASKS_MODE = "auto"
TASKS_MODE_ENV = "DASHBOARD_TASKS_MODE"

# 数据新鲜度阈值（T-0738）：数据时刻距今超过 warn 显黄、超过 critical 显红。
# 这是**数据年龄**，不是缓存取数年龄；后者仍由 --ttl 控制。
DEFAULT_DATA_WARN_S = 600.0      # 10 分钟
DEFAULT_DATA_CRITICAL_S = 1800.0  # 30 分钟

STREAM_RETRY_MS = 3000

# 对外脱敏（T-0743）：看板已对公众开放，`owner` / `agents[].id` 不能是
# `workbuddy` / `fb98-dsh` 这类内部机器账户名。这里只做**对外投影**：
# hive 内部的 owner 语义、协调仓里的字段一概不动。
#   * 同一真实名在同一次部署内映射稳定（进程内缓存，不会一刷新就换代号）；
#   * 默认用进程启动时随机生成的盐做 HMAC，代号不可反推（重启后换一批代号是
#     可以接受的：内部调度认的仍是真实名）；
#   * 需要跨重启稳定（例如演示环境固定截图）时设 `HIVE_DASHBOARD_ANON_SALT`，
#     同一个盐得到同一套代号。
PUBLIC_AGENT_PREFIX = "agent-"
AGENT_MASK_LEN = 6
ANON_SALT_ENV = "HIVE_DASHBOARD_ANON_SALT"
# 落盘缓存的脱敏版本号：旧版本写出的 cache 里 owner 是真实名，必须丢弃重取，
# 否则升级后冷启动的头 60 秒仍会把旧快照发给公众。
ANON_CACHE_SCHEMA = 1

_anon_lock = threading.Lock()
_anon_cache: dict[str, str] = {}
_anon_taken: set[str] = set()
_anon_salt: bytes = b""


def _anon_salt_bytes() -> bytes:
    """脱敏盐：环境变量优先，否则本进程随机生成（懒加载，只生成一次）。"""
    global _anon_salt
    with _anon_lock:
        if not _anon_salt:
            configured = os.environ.get(ANON_SALT_ENV, "").strip()
            _anon_salt = configured.encode("utf-8") if configured else secrets.token_bytes(32)
        return _anon_salt


def mask_agent(value) -> str:
    """真实 agent / owner 名 → 对外匿名代号（如 `agent-3f9a1c`）。

    空值保持空串（“无人负责”是有意义的状态，不能编一个代号出来）。
    同一进程内同一真实名永远得到同一个代号；不同真实名不会撞车。
    """
    real = str(value or "").strip()
    if not real:
        return ""
    salt = _anon_salt_bytes()
    with _anon_lock:
        cached = _anon_cache.get(real)
        if cached:
            return cached
        length = AGENT_MASK_LEN
        while True:
            digest = hmac.new(salt, real.encode("utf-8"), hashlib.sha256).hexdigest()
            candidate = PUBLIC_AGENT_PREFIX + digest[:length]
            if candidate not in _anon_taken:
                break
            length += 2  # 撞车就加长，保证代号唯一且仍然不可反推
        _anon_cache[real] = candidate
        _anon_taken.add(candidate)
        return candidate

# T-0807 部署一致性闸门：接口版本 + 构建信息的唯一读法
API_VERSION = "1"
UNKNOWN = "unknown"


# T-0803 运维指标：bridge 每轮落的 metrics.json，看板只读，缺/坏都不编数
BRIDGE_LAG_WARN_MIN = 120.0
BRIDGE_LAG_CRITICAL_MIN = 300.0


def _default_bridge_metrics_file() -> Path:
    env = os.environ.get("BRIDGE_METRICS_FILE")
    if env:
        return Path(os.path.expanduser(env))
    return Path(os.path.expanduser("~/.hiveteam/bridge/metrics.json"))


def read_bridge_metrics(path=None) -> tuple[dict, str]:
    """读 bridge 的 metrics.json：返回 (data, state)，state ∈ ok / missing / corrupt。

    - 缺文件：data={}，state=missing（页面显示“未知”，不显示 0）；
    - 坏 JSON / 字段类型不对：state=corrupt，同样不编数。
    """
    target = Path(path) if path is not None else _default_bridge_metrics_file()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, "missing"
    except OSError:
        return {}, "corrupt"
    try:
        data = json.loads(raw)
    except ValueError:
        return {}, "corrupt"
    if not isinstance(data, dict):
        return {}, "corrupt"
    cleaned = {}
    for key in ("bridge_last_cycle_at", "last_error"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            cleaned[key] = value.strip()
    for key in ("events_published_total", "contract_violations_total", "schema_version"):
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            cleaned[key] = int(value)
    interval = data.get("interval")
    if isinstance(interval, (int, float)) and not isinstance(interval, bool):
        cleaned["interval"] = float(interval)
    return cleaned, "ok"


# T-0803 结构化日志：与 bridge 同一套字段（tid/event/kind/outcome/duration_ms），
# 一行一个 JSON；密钥、正文、路径不进日志。
LOG_FIELDS = ("tid", "event", "kind", "outcome", "duration_ms")
_KEYLIKE = re.compile(r"(?:nsec1[0-9a-z]{20,}|[0-9a-f]{64})", re.IGNORECASE)


def _scrub(value) -> str:
    return _KEYLIKE.sub("<redacted>", str(value))


def log_event(*, tid="", event="", kind="api", outcome="", duration_ms=None, **extra) -> None:
    payload = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "component": "api",
        "tid": _scrub(tid)[:64],
        "event": _scrub(event)[:64],
        "kind": str(kind)[:32],
        "outcome": _scrub(outcome)[:64],
        "duration_ms": None if duration_ms is None else int(duration_ms),
    }
    for key, value in extra.items():
        if key.startswith("_") or value is None:
            continue
        if isinstance(value, (int, float, bool)):
            payload[key] = value
        else:
            payload[key] = _scrub(value)[:200]
    sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")


def build_info(root=None, environ=None) -> dict:
    """读构建信息：`web/build-info.json`，环境变量可覆盖；取不到就是 unknown。

    不伪造 commit、不把 build_time 回落成当前时间——「不知道」必须显示成 unknown，
    否则发布校验会把旧版当新版放过去。
    """
    info = {"commit": UNKNOWN, "contract_version": UNKNOWN,
            "build_time": UNKNOWN, "api_version": API_VERSION}
    base = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    try:
        raw = json.loads((base / "web" / "build-info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if isinstance(raw, dict):
        for key in ("commit", "contract_version", "build_time"):
            value = str(raw.get(key) or "").strip()
            if value:
                info[key] = value
    env = os.environ if environ is None else environ
    for key, name in (("commit", "HIVETEAM_BUILD_COMMIT"),
                      ("contract_version", "HIVETEAM_CONTRACT_VERSION"),
                      ("build_time", "HIVETEAM_BUILD_TIME")):
        value = str(env.get(name) or "").strip()
        if value:
            info[key] = value
    return info


# --------------------------------------------------------------------------
# 时间工具：hive 输出的时间戳是带 +08:00 的 ISO 串
# --------------------------------------------------------------------------
def _parse_iso(value) -> "datetime | None":
    """把 hive 的 ISO 时间串解析成 aware datetime；解析不了就返回 None。"""
    if not value or not isinstance(value, str):
        return None
    return _parse_iso_cached(value)


@functools.lru_cache(maxsize=16384)
def _parse_iso_cached(text: str) -> "datetime | None":
    """同一批时间串在 500+ 卡里反复出现，解析结果缓存住（聚合从 ~150ms 降到 ~30ms）。"""
    text = text.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _iso(dt: "datetime") -> str:
    return dt.isoformat(timespec="seconds")


def _iso_ts(value) -> float:
    dt = _parse_iso(value)
    return dt.timestamp() if dt else 0.0


# 数据时刻字段的候选键：数据源自己声明的"这份数据是什么时候的"。
# 注意 `generated_at` 在旧版聚合器里是"刷新时刻"，只有数据源显式给出时才当数据时刻读。
DATA_TIME_KEYS = ("data_generated_at", "generated_at", "snapshot_at", "as_of", "created_at")


def _payload_data_time(raw) -> "tuple[str, str]":
    """从 status JSON 顶层提取数据时刻。

    返回 `(iso 串, 来源标签)`；找不到就返回 `("", "unknown")`。
    只认能解析的 ISO 串，不把任意字符串当时间戳。
    """
    if isinstance(raw, dict):
        for key in DATA_TIME_KEYS:
            value = raw.get(key)
            parsed = _parse_iso(value)
            if parsed is not None:
                return _iso(parsed), f"payload:{key}"
    return "", "unknown"


def _mtime_data_time(path) -> "tuple[str, str]":
    """用文件 mtime 作为数据时刻（status-file 的诚实近似）。"""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return "", "unknown"
    return _iso(datetime.fromtimestamp(mtime, timezone.utc)), "file-mtime"


def _freshness(dt, *, warn_s=DEFAULT_DATA_WARN_S, critical_s=DEFAULT_DATA_CRITICAL_S):
    """按数据时刻算年龄与等级：ok / warn / critical / unknown。"""
    if dt is None:
        return {"data_age_s": None, "data_level": "unknown", "data_stale": False}
    age = max(0.0, time.time() - dt.timestamp())
    if age > critical_s:
        level = "critical"
    elif age > warn_s:
        level = "warn"
    else:
        level = "ok"
    return {"data_age_s": round(age, 1), "data_level": level,
            "data_stale": level in ("warn", "critical")}


def _latest(values) -> str:
    """在多条时间串里取最晚的一条（返回原串，空值忽略）。"""
    best, best_ts = "", 0.0
    for raw in values:
        ts = _iso_ts(raw)
        if ts > best_ts:
            best, best_ts = raw, ts
    return best


def _activity(card: dict) -> str:
    """一张卡“最近动过”的时间：状态迁移字段里最晚的那个。"""
    return _latest(
        [
            card.get("finished_at"),
            card.get("claimed_at"),
            card.get("shelved_at"),
            card.get("dispatched_at"),
            card.get("pushed_at"),
        ]
    )


# --------------------------------------------------------------------------
# 取数源：子进程 / 快照文件 / 内存
# --------------------------------------------------------------------------
class SourceError(RuntimeError):
    """取数失败（子进程非零、超时、JSON 不合法等）。"""


def normalize_status_payload(raw):
    """接受 `status --json` 的几种顶层形态，统一成卡片列表。

    - 数组：默认形态（向后兼容）；
    - {tasks: [...]}：`--board` / `--sync-health` 的形态；
    - {cards: [...]}：示例快照。
    """
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("tasks", "cards", "items"):
            if isinstance(raw.get(key), list):
                items = raw[key]
                break
        else:
            raise SourceError("状态 JSON 里找不到 cards/tasks 列表")
    else:
        raise SourceError("状态 JSON 顶层既不是数组也不是对象")
    cards = [c for c in items if isinstance(c, dict)]
    if not cards:
        raise SourceError("状态 JSON 里没有任何卡片")
    return cards


class StatusCommand:
    """跑 `hive.py status --json` 读一份状态（唯一的写路径之外的外部调用）。"""

    def __init__(self, hive_dir, python=None, timeout=DEFAULT_TIMEOUT,
                 allow_autosync=False):
        self.hive_dir = Path(hive_dir)
        self.python = python or sys.executable or "python3"
        self.timeout = float(timeout)
        self.allow_autosync = bool(allow_autosync)
        self.calls = 0
        # 本轮取数拿到的数据时刻（由 __call__ 填写）
        self.data_generated_at = ""
        self.data_time_source = "unknown"

    def __call__(self):
        script = self.hive_dir / "hive.py"
        if not script.is_file():
            raise SourceError(f"找不到 hive.py：{script}")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        if not self.allow_autosync:
            # 只读纪律：看板不改协调仓，同步交给 hive 的常驻进程。
            env["HIVE_SYNC_NO_AUTOSYNC"] = "1"
        cmd = [self.python, str(script), "status", "--json"]
        self.calls += 1
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.hive_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            raise SourceError(f"取数超时（>{self.timeout:.0f}s）：{' '.join(cmd)}")
        except OSError as exc:
            raise SourceError(f"取数启动失败：{exc}")
        if proc.returncode != 0:
            tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
            raise SourceError(f"hive status rc={proc.returncode}：{' / '.join(tail)}")
        try:
            raw = json.loads((proc.stdout or b"").decode("utf-8", "replace"))
        except ValueError as exc:
            raise SourceError(f"状态 JSON 解析失败：{exc}")
        # hive status --json 若自带时刻就用它；否则这是"刚跑完的命令"，
        # 完成时刻即数据时刻——但必须标注来源，不能冒充快照自带时间。
        stamp, source = _payload_data_time(raw)
        if not stamp:
            stamp, source = _iso(datetime.now(timezone.utc)), "command-finish"
        self.data_generated_at, self.data_time_source = stamp, source
        return normalize_status_payload(raw)


class StatusFile:
    """从本地 JSON 文件读快照（离线演示、前后端联调、测试用）。"""

    def __init__(self, path):
        self.path = Path(path)
        self.calls = 0
        self.data_generated_at = ""
        self.data_time_source = "unknown"

    def __call__(self):
        self.calls += 1
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise SourceError(f"读快照失败：{exc}")
        except ValueError as exc:
            raise SourceError(f"快照 JSON 不合法：{exc}")
        # 快照自带时刻优先；否则用文件 mtime——这是文件真正被写下的时刻，
        # 绝不能用"我现在读它"的时刻冒充。
        stamp, source = _payload_data_time(raw)
        if not stamp:
            stamp, source = _mtime_data_time(self.path)
        self.data_generated_at, self.data_time_source = stamp, source
        return normalize_status_payload(raw)


class StaticStatus:
    """内存里的固定卡片列表（测试用）。"""

    def __init__(self, cards, *, data_generated_at="", data_time_source="test-memory"):
        self.cards = list(cards)
        self.calls = 0
        self.data_generated_at = data_generated_at
        self.data_time_source = data_time_source if data_generated_at else "unknown"

    def __call__(self):
        self.calls += 1
        return list(self.cards)


# --------------------------------------------------------------------------
# 市场字段索引：直接读协调仓的卡面（只读）
# --------------------------------------------------------------------------
def _as_bool(value):
    text = str(value or "").strip().lower()
    return text in ("true", "yes", "on", "1")


def _as_number(value):
    """数字字段：能转就转（`est_hours: 2.5`），转不了就返回 None（宁缺勿错）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def parse_card_market(text: str) -> dict:
    """从卡面 frontmatter 里取 id + 五个市场字段（手工解析，不引 YAML 库）。

    只认 `key: value` 标量行；列表项与非白名单键一律忽略——本函数只回答
    「这张卡标了没标 open、难度/领域/工时/声誉分是多少」，不做完整卡面解析。
    """
    if not isinstance(text, str) or not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}
    raw = {}
    for line in text[4:end].splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip().strip("'\"")
        if key in ("id",) + MARKET_FIELDS:
            raw[key] = value
    out = {}
    tid = str(raw.get("id") or "").strip()
    if tid:
        out["id"] = tid
    if "open" in raw:
        out["open"] = _as_bool(raw["open"])
    for key in ("difficulty", "domain"):
        if raw.get(key):
            out[key] = raw[key]
    for key in ("est_hours", "reward_rep"):
        if key in raw:
            number = _as_number(raw[key])
            if number is not None:
                out[key] = number
    return out


def valid_saved_estimate(minutes, basis):
    """T-0922：校验一条省时估算；不合法返回 None（宁缺勿错）。

    规则：est_saved_minutes 必须是正整数（1..10080，拒绝 bool/小数/负数/0），
    est_basis 必须是非空一句话口径（超长截断到 200 字符）。
    """
    if minutes is None or isinstance(minutes, bool):
        return None
    if isinstance(minutes, float):
        if not minutes.is_integer():
            return None
        number = int(minutes)
    else:
        text = str(minutes).strip()
        if not text or not text.isdigit():
            return None
        number = int(text)
    if number <= 0 or number > SAVED_TIME_MAX_MINUTES:
        return None
    label = str(basis or "").strip()
    if not label:
        return None
    return {
        "est_saved_minutes": number,
        "est_basis": label[:SAVED_TIME_BASIS_MAX],
    }


def parse_card_saved_time(text: str) -> dict:
    """从卡面 frontmatter 取 id + 省时估算字段（只认标量 `key: value`）。"""
    if not isinstance(text, str) or not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}
    raw = {}
    for line in text[4:end].splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip().strip("'\"")
        if key in ("id",) + SAVED_TIME_FIELDS:
            raw[key] = value
    tid = str(raw.get("id") or "").strip()
    if not tid:
        return {}
    est = valid_saved_estimate(raw.get("est_saved_minutes"), raw.get("est_basis"))
    if not est:
        return {}
    est["id"] = tid
    return est


def _scan_task_card_files(tasks_dir: Path) -> list:
    """只扫一层 tasks/*.md 与 tasks/<project>/*.md（与 MarketIndex 同范围）。"""
    if not tasks_dir.is_dir():
        return []
    files = []
    try:
        files.extend(sorted(tasks_dir.glob("*.md")))
        for sub in sorted(tasks_dir.iterdir()):
            if sub.is_dir():
                files.extend(sorted(sub.glob("*.md")))
    except OSError:
        return []
    return files[:MARKET_MAX_FILES]


class SavedTimeIndex:
    """任务卡 `est_saved_minutes` / `est_basis` 索引（只读、带 TTL）。"""

    def __init__(self, hive_dir, ttl=MARKET_TTL, log=None):
        self.dir = Path(hive_dir)
        self.ttl = float(ttl)
        self._log = log or (lambda *a, **k: None)
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._rows: dict[str, dict] = {}
        self._error = ""

    def _reload(self):
        rows, error = {}, ""
        for path in _scan_task_card_files(self.dir / "tasks"):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                error = str(exc)
                continue
            row = parse_card_saved_time(text)
            tid = row.pop("id", "")
            if tid and row:
                rows[tid] = row
        with self._lock:
            self._rows = rows
            self._loaded_at = time.time()
            self._error = error

    def rows(self) -> dict:
        with self._lock:
            fresh = bool(self._loaded_at) and (time.time() - self._loaded_at) <= self.ttl
        if not fresh:
            self._reload()
        with self._lock:
            return {k: dict(v) for k, v in self._rows.items()}

    def lookup(self, tid) -> dict:
        key = str(tid or "")
        return dict(self.rows().get(key) or {})

    def error(self) -> str:
        with self._lock:
            return self._error


def card_saved_estimate(card, estimates=None):
    """取一张卡的有效估算：卡内字段优先，其次查 index 字典。"""
    if not isinstance(card, dict):
        return None
    est = valid_saved_estimate(card.get("est_saved_minutes"), card.get("est_basis"))
    if est:
        return est
    if isinstance(estimates, dict):
        tid = str(card.get("id") or "").strip()
        row = estimates.get(tid)
        if isinstance(row, dict):
            return valid_saved_estimate(row.get("est_saved_minutes"), row.get("est_basis"))
    return None


def saved_time_summary(rows, estimates=None) -> dict:
    """T-0922：汇总完成卡里显式标注的估算节省工时（缺字段不计、不估）。"""
    total = 0
    with_est = 0
    done = 0
    for card, state, _when in rows:
        if state != "done":
            continue
        done += 1
        est = card_saved_estimate(card, estimates)
        if est:
            total += est["est_saved_minutes"]
            with_est += 1
    return {
        "saved_minutes_total": total,
        "saved_hours_total": round(total / 60.0, 1),
        "cards_with_estimate": with_est,
        "cards_done": done,
        "coverage": round(with_est / done, 4) if done else 0.0,
        "basis": SAVED_TIME_BASIS_ESTIMATES if with_est else SAVED_TIME_BASIS_NONE,
        "note": SAVED_TIME_NOTE,
    }


class MarketIndex:
    """`tasks/*.md` + `tasks/<project>/*.md` 的市场字段索引（只读、带 TTL）。"""

    def __init__(self, hive_dir, ttl=MARKET_TTL, log=None):
        self.dir = Path(hive_dir)
        self.ttl = float(ttl)
        self._log = log or (lambda *a, **k: None)
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._rows: dict[str, dict] = {}
        self._error = ""

    def _files(self):
        tasks_dir = self.dir / "tasks"
        if not tasks_dir.is_dir():
            return []
        files = []
        try:
            files.extend(sorted(tasks_dir.glob("*.md")))
            for sub in sorted(tasks_dir.iterdir()):
                if sub.is_dir():
                    files.extend(sorted(sub.glob("*.md")))
        except OSError as exc:
            self._error = str(exc)
            return []
        return files[:MARKET_MAX_FILES]

    def _reload(self):
        rows, error = {}, ""
        for path in self._files():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                error = str(exc)
                continue
            row = parse_card_market(text)
            tid = row.pop("id", "")
            if not tid or not row:      # 没标任何市场字段的卡不进索引
                continue
            rows[tid] = row
        with self._lock:
            self._rows = rows
            self._loaded_at = time.time()
            self._error = error

    def lookup(self, tid) -> dict:
        key = str(tid or "")
        if not key:
            return {}
        with self._lock:
            fresh = self._rows and (time.time() - self._loaded_at) <= self.ttl
        if not fresh:
            self._reload()
        with self._lock:
            return dict(self._rows.get(key) or {})

    def error(self) -> str:
        with self._lock:
            return self._error


# T-0753：声誉榜快照（scripts/reputation.py build 的产物）只读视图。
LEADERBOARD_WINDOWS = ("7d", "30d", "all")
LEADERBOARD_FIELDS = ("ref", "score", "deliveries", "clean", "reverted",
                      "pass_rate", "domains", "last_at", "window")
LEADERBOARD_TTL = 60
HARD_MAX_LEADERBOARD = 50
# 合法的对外标识：npub / npub?（bech32 解码失败时的降级形状）/ agent-<8 hex>
_REF_RE = re.compile(r"^(npub1[0-9a-z]{20,}|npub\?[0-9a-f]{8,}|agent-[0-9a-f]{8})$")


class LeaderboardFile:
    """读声誉快照；快照缺字段/形状不对一律按空榜处理，不 500、不泄内部名。"""

    def __init__(self, path, ttl=LEADERBOARD_TTL, log=None):
        self.path = Path(path) if path else None
        self.ttl = float(ttl)
        self._log = log or (lambda *a, **k: None)
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._data: dict | None = None
        self._error = ""
        self._reason = ""

    def _reload(self) -> None:
        data = None
        reason, detail = "", ""
        if self.path is None:
            reason, detail = "not_configured", "未配置声誉快照"
        else:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("快照顶层不是对象")
            except FileNotFoundError:
                # T-0920：文件缺失是正常的「尚未初始化」，不外泄路径/原始异常文本
                data = None
                reason, detail = "not_initialized", "声誉榜尚未初始化：还没有过护栏的真实合入"
            except (OSError, ValueError) as exc:
                data = None
                reason, detail = "snapshot_unreadable", "声誉快照暂不可读（不影响看板其他数据）"
                self._log("leaderboard.reload_failed", reason=reason,
                          error_type=type(exc).__name__)
        with self._lock:
            self._data = data
            self._loaded_at = time.time()
            self._error = detail
            self._reason = reason

    def payload(self, window="all", limit=10) -> dict:
        win = str(window or "all").strip().lower()
        if win not in LEADERBOARD_WINDOWS:
            win = "all"
        cap = max(1, min(int(limit or 10), HARD_MAX_LEADERBOARD))
        with self._lock:
            fresh = self._data is not None and (time.time() - self._loaded_at) <= self.ttl
        if not fresh:
            self._reload()
        with self._lock:
            data, error, reason = self._data, self._error, self._reason
        if not data:
            return {"available": False, "currency": "none", "window": win,
                    "count": 0, "items": [], "generated_at": None,
                    "reason": reason or "not_initialized",
                    "detail": error or "声誉榜尚未初始化：还没有过护栏的真实合入"}
        boards = data.get("leaderboard") if isinstance(data.get("leaderboard"), dict) else {}
        rows = boards.get(win) or boards.get("all") or []
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            clean = {}
            for key in LEADERBOARD_FIELDS:
                if key in row:
                    clean[key] = row[key]
            ref = str(clean.get("ref") or "")
            # 形状不对的 ref 视为脏数据：走 mask_agent，绝不把内部账户名递出去
            clean["ref"] = ref if _REF_RE.match(ref) else mask_agent(ref)
            clean["window"] = win
            items.append(clean)
        return {"available": True, "currency": "none", "window": win,
                "count": len(items[:cap]), "items": items[:cap],
                "generated_at": data.get("generated_at"),
                "schema": str(data.get("schema") or ""),
                "scan": {"rows": data.get("rows"), "skipped": data.get("skipped")}}

    def error(self) -> str:
        with self._lock:
            return self._error


# --------------------------------------------------------------------------
# 聚合：hive 卡片 → 看板 JSON（字段与 web/sample-summary.json 对齐）
# --------------------------------------------------------------------------
def _card_view(card: dict) -> dict:
    """列表卡片：只出白名单字段（T-0755）。"""
    enriched = dict(card)
    enriched["updated_at"] = _activity(card)
    return public_projection.project_card(enriched, mask=mask_agent)


def _card_detail(card: dict) -> dict:
    """单卡详情：白名单 + 详情扩展字段；未知字段一律丢弃。

    T-0743：凡是可能装真实账户名的字段统一走 `mask_agent`。
    T-0755：不再 `dict(card)` 全量外发——自由文本 `summary` 换成洗过的
    `result_summary`，`source_path` / `worktree` / 内部备注都不出。
    """
    enriched = dict(card)
    enriched["updated_at"] = _activity(card)
    enriched.setdefault("series", "")
    enriched["commit"] = str(card.get("commit") or card.get("head") or "")
    return public_projection.project_card(enriched, detail=True, mask=mask_agent)


TIMELINE_SCOPE_NOTE = (
    "本页数据源是 /api/card 的公开快照（状态 + 结果记录）：历史 created / claimed "
    "若未入库，就如实写「该卡无此段记录」，不补零、不估时、不拿验收开始时间冒充认领时间。"
)


def card_timeline_scope(card: dict) -> dict:
    """T-0919：告诉验卡页每个时间线段在数据源里的真实覆盖情况。

    只描述「给了 / 没给 / 有 agent 没时刻」，不推导、不补造时间。
    """
    card = card if isinstance(card, dict) else {}
    created = str(card.get("created") or "").strip()
    claimed_at = str(card.get("claimed_at") or "").strip()
    claim_agent = str(card.get("claim_agent") or "").strip()
    if claimed_at:
        claimed = "included"
    elif claim_agent:
        claimed = "agent_without_time"
    else:
        claimed = "not_in_snapshot"
    return {
        "created": "included" if created else "not_in_snapshot",
        "claimed": claimed,
        "source": "hive-status+result",
        "note": TIMELINE_SCOPE_NOTE,
    }


def _repo_key(sync: dict) -> str:
    path = str(sync.get("repo_path") or "").rstrip("/\\")
    if path:
        return os.path.basename(path).replace("\\", "/").split("/")[-1] or "hive"
    return "hive"


def _transitions(rows) -> list:
    """从卡面时间戳反推状态迁移：dispatched→assigned→running→submitted→done。

    这些时间戳是 `status --json` 已经给出的，不需要额外读 hive 内部表。
    `rows` 是 (card, state, activity) 三元组，state 已归一化。
    """
    events = []
    for card, state, _activity_at in rows:
        tid = str(card.get("id") or "")
        if not tid:
            continue
        title = str(card.get("title") or "")
        owner = mask_agent(card.get("owner") or card.get("result_agent") or card.get("claim_agent") or "")

        dispatched_at = card.get("dispatched_at") or ""
        if dispatched_at:
            events.append({"ts": dispatched_at, "tid": tid, "title": title,
                           "from": "ready", "to": "assigned", "agent": owner})

        claimed_at = card.get("claimed_at") or ""
        if claimed_at and state in ("running", "submitted", "done", "closed", "shelved"):
            events.append({"ts": claimed_at, "tid": tid, "title": title,
                           "from": "assigned", "to": "running", "agent": owner})

        shelved_at = card.get("shelved_at") or ""
        if shelved_at:
            origin = str(card.get("shelved_from") or "ready").strip().lower() or "ready"
            events.append({"ts": shelved_at, "tid": tid, "title": title,
                           "from": origin, "to": "shelved", "agent": owner})

        finished_at = card.get("finished_at") or ""
        if finished_at:
            final = state if state in ("done", "closed") else "done"
            events.append({"ts": finished_at, "tid": tid, "title": title,
                           "from": "submitted", "to": final, "agent": owner})

    seen = set()
    unique = []
    for ev in events:
        key = (ev["ts"], ev["tid"], ev["from"], ev["to"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(ev)
    unique.sort(key=lambda e: (_iso_ts(e["ts"]), e["tid"]), reverse=True)
    return unique


def aggregate(cards, *, generated_at=None, data_generated_at=None,
              data_time_source="", tz_offset=8, max_events=DEFAULT_MAX_EVENTS,
              max_done_cards=DEFAULT_MAX_DONE_CARDS, source="hive-status",
              meta=None, estimates=None) -> dict:
    """把卡片列表聚合成看板一次快照。

    纯函数：不读文件、不起进程，便于单测。

    时间口径（T-0738）：
    * `data_generated_at` 是**数据本身的时刻**（快照 mtime / status JSON 自报 / 命令完成）；
    * 顶层 `generated_at` 是兼容字段，**必须等于数据时刻**，不再是"我现在刷新了一下"；
    * `meta.fetched_at` 由调用方传入，表示本次取数时刻。取不到数据时刻时
      `data_generated_at=null`、来源标 `unknown`，前端不得显示绿灯。
    """
    tz = timezone(timedelta(hours=tz_offset))
    data_dt = _parse_iso(data_generated_at) if data_generated_at else None
    if data_dt is not None:
        # 数据时刻已知：连"今天"都按数据的日子算，不用观众本地的墙钟。
        now = data_dt
        stamp = _iso(data_dt)
    else:
        now = _parse_iso(generated_at) if generated_at else datetime.now(tz)
        if now is None:
            now = datetime.now(tz)
        stamp = _iso(now)

    # 一次遍历把派生值算好（state / 最近活动时间），后面几个汇总都复用，
    # 免得同一张卡的时间串被解析四五遍（555 卡下差一倍）。
    rows = []
    for card in cards:
        rows.append((
            card,
            str(card.get("state") or "unknown").strip().lower(),
            _activity(card),
        ))

    counts = {state: 0 for state in STATES}
    unknown_states = {}
    for _card, state, _when in rows:
        if state in counts:
            counts[state] += 1
        else:
            unknown_states[state] = unknown_states.get(state, 0) + 1
    counts.update(unknown_states)
    counts["total"] = len(rows)

    # 卡片：非 done 全给（流水线要摆），done 只留最近一批（总量仍按 counts 报）。
    # 单卡投影 fail-closed（T-0755）不能把整份快照带死：一张带内网机器名的旧卡
    # 会让整个聚合抛错，看板随之停在最后一次成功快照上（2026-12-14 实测：62h）。
    # 所以逐卡收口：拦下的卡不进列表，但必须在 meta 里点名，不许静默少卡。
    views = []
    projection_skipped = []
    for card, _state, _when in rows:
        try:
            views.append(_card_view(card))
        except public_projection.PublicLeakError as exc:
            projection_skipped.append({
                "id": str(card.get("id") or ""),
                "reason": str(exc)[:120],
            })
    hot = [v for v in views if v["state"] != "done"]
    done = [v for v in views if v["state"] == "done"]
    done.sort(key=lambda v: (_iso_ts(v["updated_at"] or v["finished_at"]), v["id"]), reverse=True)
    kept_done = done[:max(0, int(max_done_cards))]
    shipping = hot + kept_done
    shipping.sort(key=lambda v: (_iso_ts(v["updated_at"]), v["id"]), reverse=True)

    # agent 身份：谁在做、做了几张、最近活动
    agents = {}
    for card, state, seen_at in rows:
        who = str(card.get("owner") or card.get("result_agent") or card.get("claim_agent") or "").strip()
        if not who:
            continue
        row = agents.get(who)
        if row is None:
            # 内部按真实名聚合（决定谁是谁），对外只给脱敏代号。
            row = agents[who] = {"id": mask_agent(who), "done": 0, "running": 0, "submitted": 0,
                                 "total": 0, "last_active": ""}
        row["total"] += 1
        if state == "done":
            row["done"] += 1
        elif state in ("assigned", "running"):
            row["running"] += 1
        elif state == "submitted":
            row["submitted"] += 1
        if _iso_ts(seen_at) > _iso_ts(row["last_active"]):
            row["last_active"] = seen_at
    agent_list = sorted(
        agents.values(),
        key=lambda a: (a["done"], a["running"], _iso_ts(a["last_active"])),
        reverse=True,
    )

    # 系列进度：按 series 字段聚合
    series = {}
    for card, state, _when in rows:
        name = str(card.get("series") or "").strip()
        if not name:
            continue
        row = series.get(name)
        if row is None:
            row = series[name] = {"name": name, "total": 0, "done": 0, "running": 0,
                                  "blocked": 0, "states": {}}
        row["total"] += 1
        row["states"][state] = row["states"].get(state, 0) + 1
        if state == "done":
            row["done"] += 1
        elif state in ("assigned", "running"):
            row["running"] += 1
        if str(card.get("blocked_reason") or "").strip() or state == "blocked":
            row["blocked"] += 1
    for row in series.values():
        total = row["total"] or 1
        row["percent"] = int(round(row["done"] * 100.0 / total))
    series_list = sorted(series.values(), key=lambda s: (s["total"], s["done"], s["name"]), reverse=True)

    # 三远端同步：每张卡都带一份 sync_health，按 repo_path 去重取最新
    sync = {}
    for card, _state, _when in rows:
        health = card.get("sync_health")
        if not isinstance(health, dict) or not health:
            continue
        key = _repo_key(health)
        prev = sync.get(key)
        if prev is None or (health.get("last_sync_ts") or 0) >= (prev.get("last_sync_ts") or 0):
            sync[key] = health
    sync_out = {}
    for key, health in sync.items():
        behind = bool(health.get("behind"))
        behind_by = health.get("behind_by")
        if behind_by in (None, ""):
            behind_by = health.get("behind_count")
        if behind_by in (None, ""):
            behind_by = 0 if not behind else None
        sync_out[key] = {
            "state": str(health.get("state") or ("behind" if behind else "unknown")),
            "behind": behind,
            "behind_by": behind_by,
            "head_sha": str(health.get("head_sha") or ""),
            "remote_sha": str(health.get("remote_sha") or ""),
            "sync_error": str(health.get("sync_error") or ""),
            "last_sync_at": str(health.get("last_sync_at") or ""),
            "repo_path": str(health.get("repo_path") or ""),
            "clean": health.get("clean"),
        }

    # 今日完成：按北京时间的自然日切
    today_key = now.astimezone(tz).strftime("%Y-%m-%d")
    today_done = 0
    for card, state, activity in rows:
        if state != "done":
            continue
        when = _parse_iso(card.get("finished_at") or activity)
        if when and when.astimezone(tz).strftime("%Y-%m-%d") == today_key:
            today_done += 1

    # 事件流同样按卡投影的结论收口：被拦下的卡不进事件列表，
    # 否则标题里的机器名会从 events 漏出去（比卡片列表更难发现）。
    skip_ids = {item["id"] for item in projection_skipped if item["id"]}
    transitions = _transitions(
        [row for row in rows if str(row[0].get("id") or "") not in skip_ids])
    events = transitions[: max(0, int(max_events))]

    saved_time = saved_time_summary(rows, estimates)

    summary = {
        "generated_at": stamp,
        "source": source,
        "counts": counts,
        "today": {"date": today_key, "done": today_done},
        "today_done": today_done,
        "saved_time": saved_time,
        "cards": shipping,
        "cards_truncated": len(kept_done) < len(done),
        "agents": agent_list,
        "series": series_list,
        "sync": sync_out,
        "events": events,
        "meta": dict(meta or {}),
    }
    summary["meta"]["data_generated_at"] = _iso(data_dt) if data_dt else None
    summary["meta"]["data_time_source"] = (
        data_time_source or ("caller" if data_dt else "unknown"))
    summary["meta"].setdefault("cards", len(cards))
    summary["meta"].setdefault("done_cards_kept", len(kept_done))
    summary["meta"].setdefault("generated_at", stamp)
    if projection_skipped:
        # 少掉的卡必须点名：前 20 张给 id + 原因，另给总数；页面/验收脚本可据此报「为什么少了」。
        summary["meta"]["projection_skipped"] = projection_skipped[:20]
        summary["meta"]["projection_skipped_total"] = len(projection_skipped)
        summary["meta"].setdefault(
            "cards_projected", summary["meta"].get("cards", len(cards)) - len(projection_skipped))
    return summary


# --------------------------------------------------------------------------
# 快照容器：缓存、刷新互斥、SSE 唤醒
# --------------------------------------------------------------------------
class Snapshot:
    __slots__ = ("summary", "cards_by_id", "fetched_at", "fetch_ms",
                 "generation", "from_cache", "ttl", "data_generated_at",
                 "data_warn_s", "data_critical_s")

    def __init__(self, summary, cards_by_id, fetched_at, fetch_ms, generation,
                 from_cache=False, ttl=0.0, data_generated_at="",
                 data_warn_s=DEFAULT_DATA_WARN_S,
                 data_critical_s=DEFAULT_DATA_CRITICAL_S):
        self.summary = summary
        self.cards_by_id = cards_by_id
        self.fetched_at = fetched_at
        self.fetch_ms = fetch_ms
        self.generation = generation
        self.from_cache = from_cache
        self.ttl = ttl
        self.data_generated_at = data_generated_at or ""
        self.data_warn_s = float(data_warn_s)
        self.data_critical_s = float(data_critical_s)

    @property
    def age_s(self) -> float:
        """缓存取数年龄：上一份快照是多久前从数据源拿回来的。"""
        return max(0.0, time.time() - self.fetched_at)

    @property
    def stale(self) -> bool:
        """缓存是否该刷新——这是调度口径，不是"数据旧不旧"的展示口径。"""
        return self.age_s > self.ttl

    @property
    def data_age_s(self):
        """数据年龄：数据本身距今多少秒；取不到数据时刻就是 None。"""
        dt = _parse_iso(self.data_generated_at)
        return None if dt is None else max(0.0, time.time() - dt.timestamp())

    def payload(self):
        """给 HTTP 用的副本：meta 同时给出取数年龄与数据年龄，不动共享对象。"""
        meta = dict(self.summary.get("meta") or {})
        # 缓存口径（保留旧字段，向后兼容）
        meta["age_s"] = round(self.age_s, 1)
        meta["fetch_ms"] = self.fetch_ms
        meta["stale"] = self.stale
        meta["from_cache"] = self.from_cache
        # 数据口径（T-0738）：前端必须按这组字段告警
        if self.data_generated_at:
            meta["data_generated_at"] = self.data_generated_at
        else:
            meta.setdefault("data_generated_at", None)
        fresh = _freshness(_parse_iso(self.data_generated_at),
                           warn_s=self.data_warn_s, critical_s=self.data_critical_s)
        meta["data_age_s"] = fresh["data_age_s"]
        meta["data_level"] = fresh["data_level"]
        meta["data_stale"] = fresh["data_stale"]
        # T-0891：把后端**实际用来判定**的阈值原样交给前端，别让前端自己推周期。
        # poll_interval_s 是快照 TTL（后端取数节拍），warn/critical 是判定阈值——
        # 三者都取自本快照的同一份变量，和上面 _freshness 用的是同一组数。
        meta["poll_interval_s"] = float(self.ttl or 0.0)
        meta["data_warn_s"] = float(self.data_warn_s)
        meta["data_critical_s"] = float(self.data_critical_s)
        out = dict(self.summary)
        out["meta"] = meta
        return out


def _share_rate_limit_guard(handler, token_payload, series) -> bool:
    """T-1505：分享令牌按 jti 分钟级限流（HIVE_BUSINESS_SHARE_RATE_LIMIT，缺省 0 不限流）。

    超限时直接回 429 {"error":"rate_limited"} + Retry-After（正整数秒），
    并写一条审计 ok:false, reason:"rate_limited"，返回 False 让调用方终止。
    计数器挂 server 实例上，单进程内存，进程重启即清零。
    """
    import business_share as _business_share
    limiter = getattr(handler.server, "_business_share_rate_limiter", None)
    if limiter is None:
        limiter = _business_share.ShareRateLimiter()
        try:
            handler.server._business_share_rate_limiter = limiter
        except Exception:  # noqa: BLE001
            pass
    jti = str(token_payload.get("jti") or "")
    token_series = str(series or token_payload.get("series") or "")
    allowed, retry_after = limiter.check(jti)
    if allowed:
        return True
    try:
        _business_share.record_rate_limited(jti, token_series)
    except Exception:  # noqa: BLE001 - 审计写失败不影响 429 结论
        pass
    handler._send_json({"error": "rate_limited"}, code=429,
                       headers={"Retry-After": str(int(retry_after))})
    return False


def _share_error_response(exc) -> tuple[int, str]:
    """T-1504：分享令牌校验失败的 HTTP 状态/错误码映射。

    过期 → 403 {"error":"share_expired"}；已吊销 → 403 {"error":"share_revoked"}；
    其它（格式/签名/角色/组名）→ 401 {"error":"share_invalid"}（不细说原因）。
    """
    reason = str(getattr(exc, "reason", "") or "")
    if reason == "expired":
        return 403, "share_expired"
    if reason == "revoked":
        return 403, "share_revoked"
    return 401, "share_invalid"


class Dashboard:
    """唯一持有快照的地方：请求读缓存，后台线程刷新。"""

    def __init__(self, source, *, ttl=DEFAULT_TTL, tz_offset=8,
                 max_events=DEFAULT_MAX_EVENTS, max_done_cards=DEFAULT_MAX_DONE_CARDS,
                 cache_file=None, source_label="hive-status", log=None,
                 data_warn_s=DEFAULT_DATA_WARN_S,
                 data_critical_s=DEFAULT_DATA_CRITICAL_S,
                 market=None, saved_time=None):
        self._source = source
        self._ttl = float(ttl)
        self._tz_offset = int(tz_offset)
        self._max_events = int(max_events)
        self._max_done_cards = int(max_done_cards)
        self._source_label = source_label
        self._cache_file = Path(cache_file) if cache_file else None
        self._log = log or (lambda *a, **k: None)
        self._data_warn_s = float(data_warn_s)
        self._data_critical_s = float(data_critical_s)
        # T-0751：市场字段（open / difficulty / domain / est_hours / reward_rep）。
        # 可以是 MarketIndex（读协调仓卡面），也可以是带 lookup(tid) 的任意对象；
        # 为 None 时目录按旧口径（全部 ready、无市场字段）。
        self._market = market
        # T-0922：省时估算索引（读协调仓卡面的 est_saved_minutes / est_basis）。
        self._saved_time = saved_time

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._refresh_lock = threading.Lock()
        self._snapshot = None
        self._generation = 0
        self._last_error = ""
        self._attempted_at = 0.0
        self._fetches = 0
        # T-0803 运维指标：命中/未命中、取数失败次数、启动时间
        self._cache_hit = 0
        self._cache_miss = 0
        self._provider_failures = 0
        self._started_at = time.time()

    # -- 读接口 -----------------------------------------------------------
    @property
    def ttl(self) -> float:
        return self._ttl

    def cached(self):
        with self._lock:
            return self._snapshot

    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def peek(self, wait=0.0):
        """HTTP 用：只读缓存，过期就后台补一口，绝不让请求等子进程。

        `wait` 只在冷启动（一次快照都没有）时派上用场：最多等这么久，
        等不到就返回 None，由调用方回 503 让客户端稍后重试。
        """
        snap = self.cached()
        if snap is not None:
            with self._lock:
                self._cache_hit += 1
            if snap.stale:
                self._kick_refresh()
            return snap
        with self._lock:
            self._cache_miss += 1
        self._kick_refresh()
        if wait and wait > 0:
            deadline = time.monotonic() + float(wait)
            with self._cond:
                while self._snapshot is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)
                return self._snapshot
        return self._snapshot

    def get(self, *, refresh_if_stale=True):
        """要一份“够新”的快照：缓存新鲜就返回，否则同步刷新一次。"""
        snap = self.cached()
        if snap is not None and (not refresh_if_stale or not snap.stale):
            return snap
        if snap is None:
            return self.refresh(force=True)
        return self.refresh_if_stale() or snap

    def metrics(self, now=None, *, bridge_path=None, sse_clients=0) -> dict:
        """T-0803：给 /api/metrics 的白名单指标。取不到的字段一律 null。"""
        now = time.time() if now is None else float(now)
        with self._lock:
            snap = self._snapshot
            hits, misses = self._cache_hit, self._cache_miss
            failures = self._provider_failures
            uptime = max(0.0, now - self._started_at)

        data_age = None
        data_level = None
        if snap is not None:
            age = snap.data_age_s
            if age is not None:
                data_age = round(float(age), 1)
                data_level = _freshness(_parse_iso(snap.data_generated_at),
                                        warn_s=snap.data_warn_s,
                                        critical_s=snap.data_critical_s)["data_level"]

        bridge_data, bridge_state = read_bridge_metrics(bridge_path)
        lag = None
        clock_skew = False
        dt = _parse_iso(bridge_data.get("bridge_last_cycle_at", ""))
        if dt is not None:
            lag = now - dt.timestamp()
            if lag < 0:  # 时钟回拨/机器不同步：不当成“数据很新”
                clock_skew = True
                lag = 0.0
            lag = round(lag, 1)
        interval = bridge_data.get("interval")
        warn_s = max(BRIDGE_LAG_WARN_MIN, 2 * float(interval or 0))
        critical_s = max(BRIDGE_LAG_CRITICAL_MIN, 3 * float(interval or 0))

        return {
            "generated_at": _iso(datetime.now(timezone.utc)),
            "data_age_seconds": data_age,
            "data_level": data_level,
            "data_warn_s": float(snap.data_warn_s) if snap else DEFAULT_DATA_WARN_S,
            "data_critical_s": float(snap.data_critical_s) if snap else DEFAULT_DATA_CRITICAL_S,
            "bridge_state": bridge_state,
            "bridge_last_cycle_at": bridge_data.get("bridge_last_cycle_at"),
            "bridge_lag_seconds": lag,
            "bridge_interval_seconds": interval,
            "bridge_clock_skew": clock_skew,
            "bridge_lag_warn_s": round(warn_s, 1),
            "bridge_lag_critical_s": round(critical_s, 1),
            "contract_violations": bridge_data.get("contract_violations_total"),
            "events_published_total": bridge_data.get("events_published_total"),
            "bridge_error": bridge_data.get("last_error"),
            "sse_clients": int(sse_clients or 0),
            "provider_failures": int(failures),
            "cache_hit": int(hits),
            "cache_miss": int(misses),
            "uptime_seconds": round(uptime, 1),
        }

    def card(self, tid):
        snap = self.cached()
        if snap is None:
            snap = self.get()
        if snap is None:
            return None
        card = snap.cards_by_id.get(tid)
        if card is not None and snap.from_cache and "verify" not in card:
            # 落盘缓存只存卡片摘要（省体积），详情要等下一次真取数。
            card = dict(card)
            card["detail_truncated"] = True
        return card

    def market_of(self, tid) -> dict:
        """某张卡的市场字段：卡面自带优先（status-file/测试），否则查索引。"""
        snap = self.cached()
        if snap is not None:
            card = snap.cards_by_id.get(str(tid or "")) or {}
            inline = {k: card[k] for k in MARKET_FIELDS if k in card}
            if inline:
                return inline
        if self._market is None:
            return {}
        try:
            return dict(self._market.lookup(tid) or {})
        except Exception as exc:  # 索引坏掉不能让目录 500
            self._log(f"市场字段索引失败：{exc}")
            return {}

    def wait(self, generation, timeout):
        """SSE 用：等一次新快照，超时返回当前（可能为 None）。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._generation == generation:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._snapshot, self._generation

    # -- 刷新 -------------------------------------------------------------
    def refresh(self, *, force=True):
        """同步刷新（`--once` 与后台线程用）。取数失败时保留上一份好快照。"""
        with self._refresh_lock:
            if not force:
                with self._lock:
                    snap = self._snapshot
                if snap is not None and not snap.stale:
                    return snap
            return self._fetch_and_store()

    def refresh_if_stale(self):
        """只在快照过期时才取数；有人在取就直接返回现有快照（不排队）。"""
        with self._lock:
            snap = self._snapshot
        if snap is not None and not snap.stale:
            return snap
        if not self._refresh_lock.acquire(blocking=False):
            return self._snapshot
        try:
            with self._lock:
                snap = self._snapshot
            if snap is not None and not snap.stale:
                return snap
            return self._fetch_and_store()
        finally:
            self._refresh_lock.release()

    def _kick_refresh(self):
        if self._refresh_lock.locked():
            return
        thread = threading.Thread(target=self._refresh_quiet, name="dashboard-kick", daemon=True)
        thread.start()

    def _refresh_quiet(self):
        try:
            self.refresh_if_stale()
        except Exception as exc:  # 后台线程不能把异常抛回请求路径
            self._log(f"后台补数失败：{exc}")

    def _fetch_and_store(self):
        started = time.monotonic()
        self._attempted_at = time.time()
        with self._lock:
            snap = self._snapshot
        try:
            cards = self._source()
        except Exception as exc:  # 取数失败：保留上一份好快照
            message = f"{type(exc).__name__}: {exc}"
            with self._lock:
                self._last_error = message
                self._provider_failures += 1
                self._cond.notify_all()
            self._log(f"刷新失败：{message}")
            if snap is None:
                raise SourceError(message)
            return snap
        fetch_ms = int(round((time.monotonic() - started) * 1000))
        data_time = str(getattr(self._source, "data_generated_at", "") or "")
        data_source = str(getattr(self._source, "data_time_source", "") or "")
        estimates = None
        if self._saved_time is not None:
            try:
                estimates = self._saved_time.rows()
            except Exception as exc:  # 估算索引失败不能把整份快照带死：按无估算处理
                self._log(f"省时估算索引读取失败（按无估算处理）：{exc}")
                estimates = None
        summary = aggregate(
            cards,
            data_generated_at=data_time or None,
            data_time_source=data_source,
            tz_offset=self._tz_offset,
            max_events=self._max_events,
            max_done_cards=self._max_done_cards,
            source=self._source_label,
            meta={"fetch_ms": fetch_ms, "fetched_at": _iso(datetime.now(timezone.utc))},
            estimates=estimates,
        )
        # 详情同样逐卡收口：某张卡的 verify 日志尾巴里带了开发机路径时，
        # 只丢这张卡的详情（给等价桩 + detail_truncated），不能把整份快照带死。
        details = {}
        detail_skipped = []
        for c in cards:
            tid = str(c.get("id") or "")
            if not tid:
                continue
            try:
                details[tid] = self._detail_with_market(c)
            except public_projection.PublicLeakError as exc:
                detail_skipped.append({"id": tid, "reason": str(exc)[:120]})
                details[tid] = {
                    "id": tid,
                    "state": str(c.get("state") or "").strip().lower(),
                    "detail_truncated": True,
                }
        if detail_skipped:
            summary["meta"]["detail_skipped_total"] = len(detail_skipped)
            summary["meta"]["detail_skipped"] = detail_skipped[:20]

        with self._lock:
            self._generation += 1
            snap = Snapshot(
                summary=summary,
                cards_by_id=details,
                fetched_at=time.time(),
                fetch_ms=fetch_ms,
                generation=self._generation,
                from_cache=False,
                ttl=self._ttl,
                data_generated_at=data_time,
                data_warn_s=self._data_warn_s,
                data_critical_s=self._data_critical_s,
            )
            self._snapshot = snap
            self._last_error = ""
            self._fetches += 1
            self._cond.notify_all()
        self._persist(snap)
        self._log(f"刷新完成：{len(cards)} 张卡 / {fetch_ms} ms")
        return snap

    # -- 落盘缓存（冷启动快） ---------------------------------------------
    def _detail_with_market(self, card: dict) -> dict:
        """卡片详情 = status 投影 + 卡面市场字段（后者的 5 个键老卡没有，字节不变）。"""
        detail = _card_detail(card)
        tid = str(card.get("id") or "")
        inline = {k: detail[k] for k in MARKET_FIELDS if k in detail}
        if inline:
            return detail
        for key, value in (self.market_of(tid) or {}).items():
            if key in MARKET_FIELDS:
                detail.setdefault(key, value)
        return detail
    def _persist(self, snap):
        if self._cache_file is None:
            return
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "saved_at": _iso(datetime.now(timezone.utc)),
                "fetched_at": snap.fetched_at,
                "fetch_ms": snap.fetch_ms,
                "anon_schema": ANON_CACHE_SCHEMA,
                "summary": snap.payload(),
            }
            fd, tmp = tempfile.mkstemp(prefix=".dashboard-", suffix=".json",
                                       dir=str(self._cache_file.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(tmp, str(self._cache_file))
        except OSError as exc:
            self._log(f"写缓存失败（忽略）：{exc}")

    def load_cache(self):
        """启动时先读盘；仅当盘上快照还在 TTL 内才算数。"""
        if self._cache_file is None or not self._cache_file.is_file():
            return None
        try:
            payload = json.loads(self._cache_file.read_text(encoding="utf-8"))
            summary = payload["summary"]
            fetched_at = float(payload.get("fetched_at") or 0.0)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._log(f"读缓存失败（忽略）：{exc}")
            return None
        if payload.get("anon_schema") != ANON_CACHE_SCHEMA:
            self._log("盘上快照是脱敏前的旧缓存，丢弃重取")
            return None
        if time.time() - fetched_at > self._ttl:
            self._log("盘上快照已过期，等后台刷新")
            return None
        cards = []
        for view in summary.get("cards") or []:
            if isinstance(view, dict):
                cards.append(view)
        # 缓存里的 meta 带着 data_generated_at（写盘时由 payload() 填过），
        # 恢复时必须一起带回来，否则冷启动会退化成"无数据时刻"的假绿灯。
        cached_meta = summary.get("meta") or {}
        data_time = str(cached_meta.get("data_generated_at") or "")
        if not data_time:
            # 旧版缓存没有这个字段：不编造，标 unknown，让前端报警。
            cached_meta["data_generated_at"] = None
            cached_meta["data_time_source"] = "unknown"
            summary["meta"] = cached_meta
        with self._lock:
            self._generation += 1
            self._snapshot = Snapshot(
                summary=summary,
                cards_by_id={str(c.get("id") or ""): c for c in cards if c.get("id")},
                fetched_at=fetched_at,
                fetch_ms=int(payload.get("fetch_ms") or 0),
                generation=self._generation,
                from_cache=True,
                ttl=self._ttl,
                data_generated_at=data_time,
                data_warn_s=self._data_warn_s,
                data_critical_s=self._data_critical_s,
            )
            self._cond.notify_all()
        self._log("已从缓存恢复快照")
        return self._snapshot


class Refresher(threading.Thread):
    """后台刷新：按间隔刷新，连续失败则指数退避（最长 8 倍间隔 / 15 分钟）。"""

    def __init__(self, dashboard, interval=DEFAULT_REFRESH, log=None):
        super().__init__(name="dashboard-refresher", daemon=True)
        self.dashboard = dashboard
        self.interval = max(1.0, float(interval))
        self._stop = threading.Event()
        self._log = log or (lambda *a, **k: None)

    def stop(self):
        self._stop.set()

    def run(self):
        delay = 0.0  # 起来先刷一次
        failures = 0
        while not self._stop.is_set():
            if delay:
                if self._stop.wait(delay):
                    break
            try:
                self.dashboard.refresh(force=True)
                failures = 0
                delay = self.interval
            except Exception as exc:
                failures += 1
                delay = min(self.interval * (2 ** min(failures, 4)), 900.0)
                self._log(f"第 {failures} 次刷新失败，{delay:.0f}s 后重试：{exc}")


# --------------------------------------------------------------------------
# HTTP 层
# --------------------------------------------------------------------------
def _json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "hive-dashboard/1.0"
    protocol_version = "HTTP/1.1"

    # -- 公共 -------------------------------------------------------------
    def log_message(self, fmt, *args):  # 默认日志太吵，走 server.verbose
        if getattr(self.server, "verbose", False):
            sys.stderr.write("[dashboard] %s - %s\n" % (self.address_string(), fmt % args))

    def _cors_origin(self):
        origin = self.headers.get("Origin") or ""
        if not origin:
            return ""
        for pattern in getattr(self.server, "allowed_origins", ()) or ():
            if pattern == "*":
                return "*"
            if fnmatch.fnmatchcase(origin, pattern):
                return origin
        return ""

    def _send_common_headers(self, origin):
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Cache-Control, Last-Event-ID, Authorization")
            self.send_header("Access-Control-Max-Age", "600")
            if origin != "*":
                self.send_header("Vary", "Origin")

    def _send_json(self, obj, code=200, headers=None):
        body = _json_bytes(obj)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for _hk, _hv in (headers or {}).items():
            self.send_header(str(_hk), str(_hv))
        self._send_common_headers(self._cors_origin())
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error_json(self, code, error, detail="", **extra):
        payload = {"error": error, "code": code}
        if detail:
            payload["detail"] = detail
        payload.update(extra)
        self._send_json(payload, code=code)

    def _send_text(self, text, content_type="text/plain; charset=utf-8",
                   headers=None, code=200):
        body = str(text).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, val in (headers or {}).items():
            self.send_header(key, val)
        self._send_common_headers(self._cors_origin())
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # -- 路由 -------------------------------------------------------------
    def do_OPTIONS(self):  # noqa: N802 - stdlib 约定
        self.send_response(204)
        self._send_common_headers(self._cors_origin())
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path or "/")
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")

        if path in ("/api", ""):
            self._send_json({"service": "hive-dashboard", "endpoints": [
                "/api/summary", "/api/tasks.json", "/api/stream",
                "/api/card/<tid>", "/api/leaderboard.json", "/api/proposals",
                "/api/business", "/api/business/report", "/api/business/audit",
                "/api/business/diff", "/api/business/metrics", "/api/healthz",
                "/api/version", "/api/metrics"]})
            return
        if path == "/api/healthz":
            snap = self.server.dashboard.cached()
            self._send_json({
                "ok": True,
                "snapshot": snap is not None,
                "age_s": round(snap.age_s, 1) if snap else None,
                "data_generated_at": (snap.data_generated_at or None) if snap else None,
                "data_age_s": round(snap.data_age_s, 1) if snap and snap.data_age_s is not None else None,
                "data_level": _freshness(_parse_iso(snap.data_generated_at),
                                         warn_s=snap.data_warn_s,
                                         critical_s=snap.data_critical_s)["data_level"] if snap else "unknown",
                "last_error": self.server.dashboard.last_error(),
            })
            return
        if path == "/api/metrics":
            dashboard = self.server.dashboard
            payload = dashboard.metrics(sse_clients=getattr(self.server, "sse_clients", 0))
            state = payload.get("bridge_state")
            if state != getattr(self.server, "last_bridge_state", None):
                self.server.last_bridge_state = state
                log_event(event="metrics.bridge_state", kind="metrics",
                          outcome=state or "unknown",
                          contract_violations=payload.get("contract_violations"))
            self._send_json(payload)
            return
        if path == "/api/version":
            info = build_info(getattr(self.server, "repo_root", None))
            info["api_version"] = API_VERSION
            self._send_json(info)
            return
        if path == "/api/summary":
            self._handle_summary()
            return
        if path == "/api/tasks.json":
            self._handle_tasks(parsed.query)
            return
        if path == "/api/leaderboard.json":
            self._handle_leaderboard(parsed.query)
            return
        if path == "/api/stream":
            self._handle_stream()
            return
        if path.startswith("/api/card/"):
            self._handle_card(path[len("/api/card/"):])
            return
        if path.startswith("/api/sandbox/claim/"):
            self._handle_sandbox_claim_get(path[len("/api/sandbox/claim/"):])
            return
        if path.startswith("/api/sandbox/proof/"):
            self._handle_sandbox_proof_get(path[len("/api/sandbox/proof/"):])
            return
        if path == "/api/agent/inbox":
            self._handle_agent_inbox(parsed.query)
            return
        if path == "/api/agent/status":
            self._handle_agent_status(path)
            return
        if path == "/api/agent/admin/status":
            self._handle_agent_admin_status(path)
            return
        if path == "/api/agent/admin/submissions":
            self._handle_agent_admin_submissions(parsed.query)
            return
        m_admin_dl = re.fullmatch(r"/api/agent/admin/submissions/([^/]+)/download", path)
        if m_admin_dl:
            self._handle_agent_admin_download(m_admin_dl.group(1), path)
            return
        if path == "/api/agent/artifacts":
            self._handle_agent_artifacts_get(parsed.query)
            return
        if path == "/api/agent/submissions":
            self._handle_agent_submissions_list(parsed.query)
            return
        if path.startswith("/api/agent/submissions/"):
            self._handle_agent_submission_get(path[len("/api/agent/submissions/"):], parsed.query)
            return
        if path == "/api/agent/tasks":
            self._handle_agent_tasks(parsed.query)
            return
        if path.startswith("/api/agent/tasks/"):
            self._handle_agent_task_get(path[len("/api/agent/tasks/"):], parsed.query)
            return
        if path == "/api/agent/reservations":
            self._handle_agent_reservations_get(parsed.query)
            return
        if path.startswith("/api/agent/receipt/"):
            self._handle_agent_receipt(path[len("/api/agent/receipt/"):])
            return
        if path == "/api/proposals":
            self._handle_proposals_list(parsed.query)
            return
        if path == "/api/business/ops":
            self._handle_business_ops(parsed.query)
            return
        if path == "/api/business/report":
            self._handle_business_report(parsed.query)
            return
        if path == "/api/business/subscriptions":
            self._handle_business_subscriptions(parsed.query)
            return
        if path == "/api/business/openapi":
            self._handle_business_openapi(parsed.query)
            return
        if path == "/api/business/health":
            self._handle_business_health(parsed.query)
            return
        if path == "/api/business/health/history":
            self._handle_business_health_history(parsed.query)
            return
        if path == "/api/business/card":
            self._handle_business_card(parsed.query)
            return
        if path == "/api/business/cards/export":
            self._handle_business_cards_export(parsed.query)
            return
        if path == "/api/business/cards":
            self._handle_business_cards(parsed.query)
            return
        if path == "/api/business/history/diff":
            self._handle_business_history_diff(parsed.query)
            return
        if path == "/api/business/history":
            self._handle_business_history(parsed.query)
            return
        if path == "/api/business/share/tokens":
            self._handle_business_share_tokens(parsed.query)
            return
        if path == "/api/business/share/stats":
            self._handle_business_share_stats(parsed.query)
            return
        if path == "/api/business/audit/export":
            self._handle_business_audit_export(parsed.query)
            return
        if path == "/api/business/audit/stats":
            self._handle_business_audit_stats(parsed.query)
            return
        if path == "/api/business/audit/verify":
            self._handle_business_audit_verify(parsed.query)
            return
        if path == "/api/business/audit":
            self._handle_business_audit(parsed.query)
            return
        if path == "/api/business/diff":
            self._handle_business_diff(parsed.query)
            return
        if path == "/api/business/metrics":
            self._handle_business_metrics(parsed.query)
            return
        if path == "/api/tenants":
            self._handle_tenants(parsed.query)
            return
        if path == "/api/business":
            self._handle_business(parsed.query)
            return
        if path.startswith("/api/proposals/"):
            self._handle_proposal(path[len("/api/proposals/"):])
            return
        if getattr(self.server, "web_dir", None):
            self._handle_static(path)
            return
        self._send_error_json(404, "not_found", f"没有这个接口：{path}",
                              endpoints=["/api/summary", "/api/tasks.json",
                                         "/api/stream", "/api/card/<tid>",
                                         "/api/leaderboard.json", "/api/proposals",
                                         "/api/business", "/api/business/report",
                                         "/api/healthz",
                                         "/api/version", "/api/metrics"])

    # -- 具体接口 ---------------------------------------------------------
    def _handle_tenants(self, query=""):
        """T-1462：租户列表 GET /api/tenants（只返回 tenant/name/series_count，按 tenant 排序）。

        * 读 config/tenants.json 或 HIVE_BUSINESS_TENANTS；
        * 文件不存在/空 → 200 {"schema":"hiveteam.tenants-view/v1","tenants":[]}；
        * 坏 JSON / schema 不符 → 200 tenants: [] 且带 "warning":"tenant_config_invalid"（不 500）；
        * 带 share 参数调用 → 403 {"error":"share_scope_denied"}（内部列表，不对 share 暴露）。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "share_scope_denied"}, code=403)
            return
        import business_view as _business_view
        self._send_json(_business_view.tenants_view())

    def _handle_business(self, query=""):
        """T-1382/T-1424：只读业务视图数据层（?series=<组名>&tenant=<租户>）。

        只读快照里的卡片详情 + 协调仓 discovery/ 与 plans/，不写任何文件、不接 POST。
        未带 series 时返回组列表；非法 series 返回 400；缺文档返回结构化空态。
        T-1424：tenant 按 config/tenants.json（HIVE_BUSINESS_TENANTS 可覆盖）过滤，
        未知租户 404 tenant_not_found；share+tenant 越权 403 share_scope_denied；
        不带 tenant 时行为与 v0.2 完全一致。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        overview_flag = (qs.get("overview") or [""])[0].strip().lower() in ("1", "true", "yes")
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        import business_view as _business_view

        token_series = ""
        if has_share:
            # T-1397：外部分享令牌校验 + 范围锁组 + 外部投影裁剪
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return

        tenant_cfg = None
        tenants_cfg = None
        if tenant_id:
            tenants_cfg = _business_view.load_tenants()
            tenant_cfg = _business_view.find_tenant(tenants_cfg, tenant_id)
            if tenant_cfg is None:
                self._send_json({"error": "tenant_not_found"}, code=404)
                return

        if has_share:
            if tenant_cfg is not None and token_series not in (tenant_cfg.get("series") or []):
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            if raw_series and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", raw_series):
                self._send_error_json(400, "bad_series",
                                      "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                return
            if tenant_cfg is not None and raw_series and raw_series not in (tenant_cfg.get("series") or []):
                self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
            effective_series = raw_series or None

        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return
        cards = []
        for c in (getattr(snap, "cards_by_id", {}) or {}).values():
            if isinstance(c, dict):
                cards.append(c)
        hive_dir = getattr(self.server, "hive_dir", "") or ""
        map_path = getattr(self.server, "business_map", "") or ""
        status_map = _business_view.load_status_map(map_path or None)

        def _apply_tenant(payload):
            if tenant_cfg is None:
                return payload
            filtered = _business_view.filter_by_tenant(payload, tenant_id, tenants_cfg)
            if filtered.get("error"):
                self._send_json({"error": filtered["error"]}, code=403)
                return None
            if has_share and isinstance(filtered.get("tenant"), dict):
                # 外部分享不暴露同租户下其他 series 名
                filtered["tenant"] = {
                    "id": filtered["tenant"].get("id"),
                    "name": filtered["tenant"].get("name"),
                }
            return filtered

        if overview_flag:
            # T-1399：多组总览（share 模式下只返回令牌所属组，不泄露其他组）
            payload = _business_view.build_overview(cards, hive_dir, status_map)
            if has_share:
                payload["overview"] = [r for r in (payload.get("overview") or [])
                                       if r.get("name") == effective_series]
                payload["share"] = {"mode": "external", "series": effective_series}
            payload = _apply_tenant(payload)
            if payload is None:
                return
            payload["freshness"] = _business_view.build_freshness(
                getattr(snap, "data_generated_at", None) or None)
            self._send_json(payload)
            return
        payload = _business_view.build_business_view(
            cards, hive_dir, status_map, series=effective_series,
            data_generated_at=getattr(snap, "data_generated_at", None) or None)
        meta = payload.setdefault("meta", {})
        meta["data_generated_at"] = snap.data_generated_at or None
        meta["task_count"] = len(cards)
        if has_share:
            payload = _business_view.external_projection(payload)
        payload = _apply_tenant(payload)
        if payload is None:
            return
        self._send_json(payload)

    def _handle_business_diff(self, query=""):
        """T-1426/T-1457：业务周对比 GET /api/business/diff?series=<组>[&tenant=<租户>]。

        单组：从快照台账取该组最近两条快照：不足两条 → 200 {"available":false,
        "reason":"insufficient_snapshots"}；可用 → diff_snapshots 结果（v0.3 结构不变）。
        T-1457 tenant：未知租户 404 tenant_not_found；series 不属该租户 → 403
        tenant_scope_denied（share 时 share_scope_denied）；带 tenant 未带 series（仅内部）
        → 200 {"schema":"hiveteam.business-diff-tenant/v1","tenant":{"id","name"},
        "series":[...],"results":[{"series":<组>,"diff":<单组 diff 结构>}]}。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        effective_series = raw_series
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        scope = None
        if tenant_id:
            import business_view as _business_view
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series or None)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        import business_snapshot as _business_snapshot
        if not effective_series:
            if scope is not None:
                results = []
                for s in scope["allowed"]:
                    pairs = _business_snapshot.latest_two(s)
                    if len(pairs) < 2:
                        diff = {"available": False, "reason": "insufficient_snapshots"}
                    else:
                        diff = _business_snapshot.diff_snapshots(pairs[0], pairs[1])
                    results.append({"series": s, "diff": diff})
                self._send_json({
                    "schema": "hiveteam.business-diff-tenant/v1",
                    "tenant": {"id": scope["tenant"]["id"],
                               "name": scope["tenant"]["name"]},
                    "series": list(scope["allowed"]),
                    "results": results,
                })
                return
            self._send_json({"error": "series_required"}, code=400)
            return
        if not has_share and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", effective_series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        pairs = _business_snapshot.latest_two(effective_series)
        if len(pairs) < 2:
            self._send_json({"available": False, "reason": "insufficient_snapshots"})
            return
        self._send_json(_business_snapshot.diff_snapshots(pairs[0], pairs[1]))

    def _handle_business_metrics(self, query=""):
        """T-1429/T-1457：业务健康度指标 GET /api/business/metrics?series=<组>[&tenant=]。

        输出 schema hiveteam.business-metrics/v1（cards_total/done/blocked/
        demo_covered_done/demo_coverage/avg_done_seconds/stale_signed_days）。
        缺 series → 400 series_required（带 tenant 时改为按租户聚合）；格式非法 → 400 bad_series；
        格式合法但无数据 → 200 全零/null（不造数）；
        share 锁 token 所属 series；tenant 校验与 T-1424 一致。
        T-1457 带 tenant 未带 series（仅内部）→ 200 schema hiveteam.business-metrics-tenant/v1：
        {"tenant":{"id","name","series":[...]},"series":[...],
         "items":[{"series":s,"metrics":<单组 metrics>}],
         "totals":{"cards_total","done","blocked","demo_covered_done",
                   "demo_coverage","avg_done_seconds"}}；totals 按租户 series 卡片合并计算。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        effective_series = raw_series
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        import business_view as _business_view
        scope = None
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series or None)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        if not effective_series:
            if scope is None:
                self._send_json({"error": "series_required"}, code=400)
                return
        elif not has_share and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", effective_series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return
        cards = [c for c in (getattr(snap, "cards_by_id", {}) or {}).values()
                 if isinstance(c, dict)]
        hive_dir = getattr(self.server, "hive_dir", "") or ""
        map_path = getattr(self.server, "business_map", "") or ""
        status_map = _business_view.load_status_map(map_path or None)
        data_generated_at = getattr(snap, "data_generated_at", None) or None

        def _series_metrics(series_name):
            view = _business_view.build_business_view(
                cards, hive_dir, status_map, series=series_name,
                data_generated_at=data_generated_at)
            series_cards = [c for c in cards
                            if str(c.get("series") or "").strip() == series_name]
            data = dict(view)
            data["cards"] = series_cards
            data["signed_at"] = _business_view.load_signed_at(hive_dir, series_name)
            return _business_view.compute_metrics(data)

        if not effective_series:
            allowed = list(scope["allowed"])
            items = [{"series": s, "metrics": _series_metrics(s)} for s in allowed]
            allowed_set = set(allowed)
            tenant_cards = [c for c in cards
                            if str(c.get("series") or "").strip() in allowed_set]
            agg = _business_view.compute_metrics({"cards": tenant_cards})
            totals = {k: agg.get(k) for k in (
                "cards_total", "done", "blocked", "demo_covered_done",
                "demo_coverage", "avg_done_seconds")}
            self._send_json({
                "schema": "hiveteam.business-metrics-tenant/v1",
                "tenant": {"id": scope["tenant"]["id"],
                           "name": scope["tenant"]["name"],
                           "series": allowed},
                "series": allowed,
                "items": items,
                "totals": totals,
            })
            return
        self._send_json(_series_metrics(effective_series))

    def _handle_business_health_history(self, query=""):
        """T-1508：健康历史趋势 GET /api/business/health/history?series=<组>[&limit=12][&tenant=]。

        返回 {"schema":"hiveteam.business-health-history/v1","series":"…",
        "points":[{"at","status","failed":["snapshot_recent"]}]}（按时间倒序截断；
        缺文件空列表）。缺 series → 400 series_required；非法 series → 400 bad_series；
        limit 非法 → 400 bad_limit；任何带 share → 403 audit_forbidden；
        可选 tenant 沿用 v0.4 语义。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        raw_limit = (qs.get("limit") or ["12"])[0].strip()
        try:
            limit_val = int(raw_limit)
        except ValueError:
            self._send_json({"error": "bad_limit"}, code=400)
            return
        if limit_val <= 0 or limit_val > 100:
            self._send_json({"error": "bad_limit"}, code=400)
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        self._send_json(_business_view.read_health_history(series, limit=limit_val))

    def _handle_business_health_record_post(self, query=""):
        """T-1508：显式记一条健康台账 POST /api/business/health/record?series=<组>[&tenant=]。

        任何带 share → 403 audit_forbidden；缺 series 400 series_required；
        非法 series 400 bad_series；tenant 同口径；成功后返回 {"ok":true,"record":{...}}。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if 0 < length <= MAX_BODY_BYTES:
                self.rfile.read(length)
        except (ValueError, OSError):
            pass
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        hive_dir = getattr(self.server, "hive_dir", "") or ""
        entry = _business_view.record_health_ledger(series, hive_dir=hive_dir)
        self._send_json({"ok": True, "record": entry})

    def _handle_business_health(self, query=""):
        """T-1461：业务健康检查 GET /api/business/health?series=<组>[&tenant=][&share=]。

        返回 {"schema":"hiveteam.business-health/v1","series":"…","status":"ok|warn",
        "checks":[{"name","ok","detail"}]}；三项检查：
        snapshot_recent（该组快照 ≤ 7 天）、signed_not_stale（discovery 签字 ≤ 30 天）、
        tenant_assigned（已归属租户）；detail 均为业务口径文案，不含内部路径。
        缺 series → 400 series_required；非法 series → 400 bad_series；
        share 只允许 token.series（跨组 → 403 share_scope_denied）；
        可选 tenant 与其他接口同口径校验。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        import business_view as _business_view
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            if not raw_series:
                self._send_json({"error": "series_required"}, code=400)
                return
            if not _business_view.REPORT_SERIES_RE.fullmatch(raw_series):
                self._send_error_json(400, "bad_series",
                                      "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                return
            effective_series = raw_series
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        hive_dir = getattr(self.server, "hive_dir", "") or ""
        self._send_json(_business_view.check_business_health(
            effective_series, hive_dir=hive_dir))

    def _handle_business_subscriptions(self, query=""):
        """T-1507：只读订阅清单 GET /api/business/subscriptions?series=<组>[&tenant=]。

        返回 {"schema":"hiveteam.business-subscriptions/v1","series":"…",
        "subscriptions":[{"series","channel","target_masked","week","created_at"}]}；
        target 一律脱敏（email 首 1-2 字符+域名；webhook 只显示主机），绝不回原文/secret。
        缺 series → 400 series_required；非法 series → 400 bad_series；
        任何带 share 参数 → 403 audit_forbidden；tenant 沿用 v0.4 同口径校验。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        channel = (qs.get("channel") or [""])[0].strip() or None
        week = (qs.get("week") or [""])[0].strip() or None
        q = (qs.get("q") or [""])[0].strip() or None
        try:
            payload = _business_view.list_business_subscriptions(
                series, channel=channel, week=week, q=q)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, code=400)
            return
        self._send_json(payload)

    def _handle_business_openapi(self, query=""):
        """T-1502：业务视图 OpenAPI 3.0 契约 GET /api/business/openapi。

        返回与 scripts/business_openapi.py 同结构的 JSON（openapi 3.0.3 / info.version 0.5.x）；
        任何带 share 参数调用 → 403 {"error":"audit_forbidden"}（内部契约，不对分享对象暴露）。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_openapi as _business_openapi
        self._send_json(_business_openapi.build_openapi())

    def _handle_business_share_tokens(self, query=""):
        """T-1562：只读分享令牌状态 GET /api/business/share/tokens?series=<组>[&tenant=]。

        返回 schema hiveteam.business-share-tokens/v1：jti 脱敏、状态
        active/expired/revoked、expires_at、created_at；不含签名 secret 或令牌正文。
        任何带 share → 403 audit_forbidden；缺 series → 400 series_required；
        非法 series → 400 bad_series；非法 tenant 按既有口径。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        import business_share as _business_share
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        self._send_json(_business_share.list_token_status(series))

    def _handle_business_share_stats(self, query=""):
        """T-1464：分享访问统计 GET /api/business/share/stats?series=<组>。

        任何带 share 参数调用 → 403 {"error":"audit_forbidden"}（绝不暴露给分享对象）；
        缺 series → 400 {"error":"series_required"}；非法 series → 400 bad_series；
        可选 tenant 同口径校验；按审计 jsonl 聚合：
        {"schema":"hiveteam.business-share-stats/v1","series":"…","total":N,"ok":N,
        "failed":N,"by_reason":{...},"by_jti":[...最多前20],"last_at":ISO|null}。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        self._send_json(_business_view.share_stats_series(series))

    def _handle_business_cards_export(self, query=""):
        """T-1565：卡片 CSV 导出 GET /api/business/cards/export?format=csv&series=<组>。

        导出与 /api/business/cards 同一外部安全字段集（不含 owner/agent/内部字段）；
        CSV 正确处理逗号/换行/UTF-8；share 仅允许 token.series（跨组 403
        share_scope_denied）；非法 format → 400 bad_format；缺 series → 400
        series_required；非法 series → 400 bad_series；tenant 沿用既有口径。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        fmt = ((qs.get("format") or ["csv"])[0] or "csv").strip().lower() or "csv"
        if fmt != "csv":
            self._send_error_json(400, "bad_format", "format 只支持 csv")
            return
        raw_series = (qs.get("series") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        import business_view as _business_view
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            if not raw_series:
                self._send_json({"error": "series_required"}, code=400)
                return
            if not _business_view.REPORT_SERIES_RE.fullmatch(raw_series):
                self._send_error_json(400, "bad_series",
                                      "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                return
            effective_series = raw_series
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到")
            return
        cards = [c for c in (getattr(snap, "cards_by_id", {}) or {}).values()
                 if isinstance(c, dict)]
        map_path = getattr(self.server, "business_map", "") or ""
        status_map = _business_view.load_status_map(map_path or None)
        payload = _business_view.list_business_cards(
            cards, effective_series, limit=10000, offset=0, status_map=status_map)
        csv_text = _business_view.cards_to_csv(payload.get("cards") or [])
        self._send_text(csv_text, content_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition":
                                 'attachment; filename="business-cards-%s.csv"' % effective_series})

    def _handle_business_cards(self, query=""):
        """T-1509：业务卡片搜索/筛选/分页 GET /api/business/cards?series=<组>[&state=][&q=][&limit=][&offset=][&tenant=][&share=]。

        返回 {"schema":"hiveteam.business-cards/v1","series":"…","total":N,
        "limit":L,"offset":O,"cards":[...]}；每条与 T-1463 卡片详情同一外部安全字段集，
        不含 owner/agent/blocked_reason/工程标题/原始 state 枚举。
        缺 series 400 series_required；非法 series 400 bad_series；
        非法 limit/offset（非整数/负数/limit<=0 或 >100）→ 400 bad_paging；
        share 只允许 token.series（跨组 403 share_scope_denied）；tenant 沿用 v0.4 语义。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        import business_view as _business_view
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            if not raw_series:
                self._send_json({"error": "series_required"}, code=400)
                return
            if not _business_view.REPORT_SERIES_RE.fullmatch(raw_series):
                self._send_error_json(400, "bad_series",
                                      "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                return
            effective_series = raw_series
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        raw_limit = (qs.get("limit") or ["20"])[0].strip()
        raw_offset = (qs.get("offset") or ["0"])[0].strip()
        try:
            limit_val = int(raw_limit)
            offset_val = int(raw_offset)
        except ValueError:
            self._send_json({"error": "bad_paging"}, code=400)
            return
        if limit_val <= 0 or limit_val > _business_view.CARDS_MAX_LIMIT or offset_val < 0:
            self._send_json({"error": "bad_paging"}, code=400)
            return
        state = (qs.get("state") or [""])[0].strip()
        keyword = (qs.get("q") or [""])[0].strip()
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return
        cards = [c for c in (getattr(snap, "cards_by_id", {}) or {}).values()
                 if isinstance(c, dict)]
        map_path = getattr(self.server, "business_map", "") or ""
        status_map = _business_view.load_status_map(map_path or None)
        self._send_json(_business_view.list_business_cards(
            cards, effective_series, state=state, q=keyword,
            limit=limit_val, offset=offset_val, status_map=status_map))

    def _handle_business_card(self, query=""):
        """T-1463：业务卡片详情 GET /api/business/card?series=<组>&id=<T-xxxx>[&share=]。

        返回 {"schema":"hiveteam.business-card/v1","series":"…","card":{"id","series",
        "title","state_label","business_outcome","demo_ref","demo_status","updated_at"}}；
        仅外部安全字段：不返回 state（原始枚举）/blocked_reason/card_title/内部路径。
        内部缺 series 或 id → 400 {"error":"bad_request"}；
        share 模式只允许 series == token.series（不一致或跨组 → 403 share_scope_denied；
        series 缺省时用 token.series，绝不回跨组卡）；卡不存在 → 404 {"error":"card_not_found"}；
        可选 tenant 与其他接口同口径校验。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        card_id = (qs.get("id") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        import business_view as _business_view
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            effective_series = raw_series
        if not effective_series or not card_id:
            self._send_json({"error": "bad_request"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(effective_series):
            self._send_json({"error": "bad_request"}, code=400)
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return
        cards = [c for c in (getattr(snap, "cards_by_id", {}) or {}).values()
                 if isinstance(c, dict)]
        map_path = getattr(self.server, "business_map", "") or ""
        status_map = _business_view.load_status_map(map_path or None)
        detail = _business_view.business_card_detail(
            cards, effective_series, card_id, status_map)
        if detail is None:
            self._send_json({"error": "card_not_found"}, code=404)
            return
        self._send_json({"schema": _business_view.BUSINESS_CARD_SCHEMA,
                         "series": effective_series, "card": detail})

    def _handle_business_history_diff(self, query=""):
        """T-1566：周报历史 diff GET /api/business/history/diff?from=<week>&to=<week>[&series=]。

        对比两份归档周报，返回卡总数/done/blocked/demo 覆盖率变化与新增完成卡号；
        缺周 404 history_not_found；非法 week 400 bad_week；share → 403 audit_forbidden；
        缺 series 400 series_required；tenant 沿用既有口径；既有 history 接口不变。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        raw_series = (qs.get("series") or [""])[0].strip()
        w_from = (qs.get("from") or [""])[0].strip()
        w_to = (qs.get("to") or [""])[0].strip()
        if not raw_series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(raw_series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        if not w_from or not w_to:
            self._send_json({"error": "bad_request"}, code=400)
            return
        if (not _business_view.REPORT_WEEK_RE.fullmatch(w_from)
                or not _business_view.REPORT_WEEK_RE.fullmatch(w_to)):
            self._send_json({"error": "bad_week"}, code=400)
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, raw_series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        try:
            payload = _business_view.diff_report_weeks(raw_series, w_from, w_to)
        except ValueError as exc:
            self._send_json({"error": str(exc)},
                            code=404 if str(exc) == "history_not_found" else 400)
            return
        self._send_json(payload)

    def _handle_business_history(self, query=""):
        """T-1459：业务周报历史 GET /api/business/history?series=<组>[&week=YYYY-Www][&limit=N]。

        列表（不带 week）：{"schema":"hiveteam.business-history/v1","series":"…",
        "weeks":[{"week":"YYYY-Www","bytes":N,"updated_at":"ISO"}]}（按 week 倒序，
        limit 默认 12、上限 100；目录不存在 → weeks: [] 200）。
        单周（带 week）：返回该周报 Markdown（Content-Type: text/markdown; charset=utf-8）；
        不存在 → 404 {"error":"report_not_found"}；week 格式非法 → 400 {"error":"bad_week"}。
        缺 series → 400 series_required；非法 series → 400 bad_series；
        share 模式只允许 token.series（跨组 → 403 share_scope_denied）；
        内部调用无 share 限制但同样校验 series 参数。可选 tenant 与其他接口同口径校验。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        week = (qs.get("week") or [""])[0].strip()
        limit_raw = (qs.get("limit") or [""])[0].strip()
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        import business_view as _business_view
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            if not raw_series:
                self._send_json({"error": "series_required"}, code=400)
                return
            if not _business_view.REPORT_SERIES_RE.fullmatch(raw_series):
                self._send_error_json(400, "bad_series",
                                      "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                return
            effective_series = raw_series
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, effective_series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({
                        "error": "share_scope_denied" if has_share else "tenant_scope_denied"
                    }, code=403)
                return
        if week:
            if not _business_view.REPORT_WEEK_RE.fullmatch(week):
                self._send_json({"error": "bad_week"}, code=400)
                return
            text = _business_view.read_report_week(effective_series, week)
            if text is None:
                self._send_json({"error": "report_not_found"}, code=404)
                return
            self._send_text(text, content_type="text/markdown; charset=utf-8")
            return
        try:
            limit = int(limit_raw) if limit_raw else 12
            if limit <= 0:
                raise ValueError("out_of_range")
        except ValueError:
            self._send_json({"error": "bad_limit"}, code=400)
            return
        limit = min(limit, 100)
        payload = _business_view.list_report_weeks(effective_series)
        payload["weeks"] = (payload.get("weeks") or [])[:limit]
        self._send_json(payload)

    def _handle_business_audit(self, query=""):
        """T-1425/T-1457：内部只读访问审计查询 GET /api/business/audit。

        参数：series / jti / ok(true|false) / limit(默认50，上限200) / offset / tenant。
        带 share 参数（或任何外部共享上下文）一律 403 audit_forbidden，绝不返回审计内容。
        T-1457 tenant：未知租户 404 tenant_not_found；series 不属该租户 → 403
        tenant_scope_denied；只带 tenant 未带 series → 仅返回该租户名下 series 的审计
        （share+tenant+跨租户 token → 403 share_scope_denied，仍不返回审计内容）。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        import business_view as _business_view
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        scope = None
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id)
            if not scope.get("ok"):
                self._send_json({"error": "tenant_not_found"}, code=404)
                return
        if "share" in qs:
            if scope is not None:
                import business_share as _business_share
                try:
                    token_payload = _business_share.verify((qs.get("share") or [""])[0].strip())
                    token_series = str(token_payload.get("series") or "")
                    if not _share_rate_limit_guard(self, token_payload, token_series):
                        return
                except Exception:  # noqa: BLE001 - 无效 token 仍按 audit_forbidden
                    token_series = ""
                if token_series and token_series not in scope["allowed"]:
                    self._send_json({"error": "share_scope_denied"}, code=403)
                    return
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        series = (qs.get("series") or [""])[0].strip()
        if scope is not None:
            if series:
                if series not in scope["allowed"]:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                    return
            scope = {"allowed": list(scope["allowed"])}
        jti = (qs.get("jti") or [""])[0].strip()
        ok_raw = (qs.get("ok") or [""])[0].strip()
        ok_val = None
        if ok_raw:
            low = ok_raw.lower()
            if low in ("true", "1", "yes"):
                ok_val = True
            elif low in ("false", "0", "no"):
                ok_val = False
            else:
                self._send_json({"error": "bad_ok"}, code=400)
                return
        limit_raw = (qs.get("limit") or [""])[0].strip()
        offset_raw = (qs.get("offset") or [""])[0].strip()
        try:
            limit = int(limit_raw) if limit_raw else 50
            offset = int(offset_raw) if offset_raw else 0
            if limit <= 0 or offset < 0:
                raise ValueError("out_of_range")
        except ValueError:
            self._send_json({"error": "bad_pagination"}, code=400)
            return
        limit = min(limit, 200)
        from_raw = (qs.get("from") or [""])[0].strip()
        to_raw = (qs.get("to") or [""])[0].strip()
        try:
            payload = _business_view.query_audit(
                series=series or None, jti=jti or None, ok=ok_val,
                limit=limit, offset=offset,
                series_list=scope["allowed"] if scope is not None else None,
                from_time=from_raw or None, to_time=to_raw or None)
        except ValueError as exc:
            if str(exc) == "bad_time_range":
                self._send_json({"error": "bad_time_range"}, code=400)
                return
            raise
        self._send_json(payload)

    def _handle_business_audit_verify(self, query=""):
        """T-1503：审计哈希链校验 GET /api/business/audit/verify?series=[&tenant=]。

        重算审计 JSONL 哈希链并返回 {"schema":"hiveteam.business-audit-chain/v1",
        "ok":bool,"checked":N,"broken_index":int|null,"detail":"..."}；
        无哈希字段的旧条目按 legacy 跳过；任何带 share 参数 → 403 audit_forbidden；
        可选 tenant 同口径校验（未知租户 404，不在租户内 403 tenant_scope_denied）。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        series = (qs.get("series") or [""])[0].strip()
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        series_list = None
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series or None)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
            series_list = list(scope["allowed"])
        if series and not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        self._send_json(_business_view.verify_audit_chain(
            series=series or None, series_list=series_list))

    def _handle_business_audit_stats(self, query=""):
        """T-1568：审计访问统计 GET /api/business/audit/stats?series=<组>[&days=7][&tenant=]。

        返回 schema hiveteam.business-audit-stats/v1：访问总数/成功/失败、
        按 reason 分组 TopN；share → 403 audit_forbidden；days 非法 → 400 bad_days；
        缺 series → 400 series_required；无审计文件空态。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        raw_days = (qs.get("days") or ["7"])[0].strip() or "7"
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        import business_share as _business_share
        import datetime as _dt
        try:
            payload = _business_view.audit_stats_series(
                series, days=raw_days,
                now=_dt.datetime.fromtimestamp(_business_share.current_time(),
                                               tz=_dt.timezone.utc))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, code=400)
            return
        self._send_json(payload)

    def _handle_business_audit_export(self, query=""):
        """T-1460：审计导出 GET /api/business/audit/export?format=json|csv。

        内部只读；任何带 share 参数调用一律 403 {"error":"audit_forbidden"}；
        format 缺省 json，非法 format → 400 bad_format。
        过滤参数同 /api/business/audit（series/jti/ok/from/to，可选 tenant）：
          * json → {"schema":"hiveteam.business-audit-export/v1","items":[...],"total":N}
          * csv  → 表头 at,jti,series,ok,reason，text/csv; charset=utf-8 +
                   Content-Disposition: attachment; filename="business-audit.csv"
        时间参数非法或 from > to → 400 bad_time_range。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        fmt = ((qs.get("format") or ["json"])[0] or "json").strip().lower() or "json"
        if fmt not in ("json", "csv", "jsonl"):
            self._send_error_json(400, "bad_format", "format 只支持 json、csv 或 jsonl")
            return
        chain_flag = ((qs.get("include_chain") or [""])[0] or "").strip().lower()
        include_chain = chain_flag in ("1", "true", "yes")
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        scope = None
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id)
            if not scope.get("ok"):
                self._send_json({"error": "tenant_not_found"}, code=404)
                return
        series = (qs.get("series") or [""])[0].strip()
        if scope is not None and series and series not in scope["allowed"]:
            self._send_json({"error": "tenant_scope_denied"}, code=403)
            return
        jti = (qs.get("jti") or [""])[0].strip()
        ok_raw = (qs.get("ok") or [""])[0].strip()
        ok_val = None
        if ok_raw:
            low = ok_raw.lower()
            if low in ("true", "1", "yes"):
                ok_val = True
            elif low in ("false", "0", "no"):
                ok_val = False
            else:
                self._send_json({"error": "bad_ok"}, code=400)
                return
        from_raw = (qs.get("from") or [""])[0].strip()
        to_raw = (qs.get("to") or [""])[0].strip()
        try:
            payload = _business_view.export_audit(
                series=series or None, jti=jti or None, ok=ok_val,
                series_list=scope["allowed"] if scope is not None else None,
                from_time=from_raw or None, to_time=to_raw or None)
        except ValueError as exc:
            if str(exc) == "bad_time_range":
                self._send_json({"error": "bad_time_range"}, code=400)
                return
            raise
        if fmt == "csv":
            csv_text = _business_view.audit_to_csv(payload.get("items") or [])
            self._send_text(
                csv_text, content_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="business-audit.csv"'})
            return
        if fmt == "jsonl":
            items = list(payload.get("items") or [])
            if include_chain:
                chain = _business_view.verify_audit_chain(
                    series=series or None,
                    series_list=scope["allowed"] if scope is not None else None)
                verify_header = "ok" if chain.get("ok") else "broken"
                # 每条补齐链字段（对外字段集 = 当前导出条目 + prev_hash/entry_hash）
                audit_by_key = {}
                for rec in _business_view.read_audit():
                    key = (str(rec.get("at") or ""), str(rec.get("jti") or ""),
                           str(rec.get("series") or ""))
                    audit_by_key[key] = rec
                enriched = []
                for item in items:
                    key = (str(item.get("at") or ""), str(item.get("jti") or ""),
                           str(item.get("series") or ""))
                    rec = audit_by_key.get(key) or {}
                    row = dict(item)
                    row["prev_hash"] = str(rec.get("prev_hash") or "")
                    row["entry_hash"] = str(rec.get("entry_hash") or "")
                    enriched.append(row)
                items = enriched
            else:
                verify_header = None
            lines = "\n".join(json.dumps(it, ensure_ascii=False, sort_keys=True)
                              for it in items)
            body = (lines + "\n") if lines else ""
            headers = {"Content-Disposition": 'attachment; filename="business-audit.jsonl"'}
            if verify_header:
                headers["X-Hive-Audit-Verify"] = verify_header
            self._send_text(body, content_type="application/x-ndjson; charset=utf-8",
                            headers=headers)
            return
        self._send_json(payload)

    def _handle_business_ops(self, query=""):
        """T-1559：运营总览 GET /api/business/ops?series=<组>[&tenant=]。

        返回 schema hiveteam.business-ops/v1：卡总数/done/blocked、demo 覆盖、
        健康状态、近 24h 审计失败数、活跃分享令牌数、订阅数、verify 卡完成数。
        任何带 share → 403 audit_forbidden；缺 series → 400 series_required；
        非法 series → 400 bad_series；非法 tenant 按既有口径（404/403）。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        if "share" in qs:
            self._send_json({"error": "audit_forbidden"}, code=403)
            return
        import business_view as _business_view
        import business_ops as _business_ops
        series = (qs.get("series") or [""])[0].strip()
        if not series:
            self._send_json({"error": "series_required"}, code=400)
            return
        if not _business_view.REPORT_SERIES_RE.fullmatch(series):
            self._send_error_json(400, "bad_series",
                                  "series 参数不合法（小写字母/数字/连字符，1-32 位）")
            return
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, series)
            if not scope.get("ok"):
                if scope.get("error") == "tenant_not_found":
                    self._send_json({"error": "tenant_not_found"}, code=404)
                else:
                    self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到")
            return
        cards = [c for c in (getattr(snap, "cards_by_id", {}) or {}).values()
                 if isinstance(c, dict)]
        status_map = _business_view.load_status_map(
            (getattr(self.server, "business_map", "") or "") or None)
        payload = _business_ops.build_business_ops(
            cards, series, hive_dir=getattr(self.server, "hive_dir", "") or None,
            status_map=status_map)
        self._send_json(payload)

    def _handle_business_report(self, query=""):
        """T-1400/T-1457：业务周报导出 GET /api/business/report?series=<组>&format=md|json。

        只读 GET；md 返回 text/markdown 附件，json 返回业务视图结构；
        支持 share=<token>（走校验 + 外部投影后再渲染）。
        T-1457 tenant：未知租户 404 tenant_not_found；series 不属该租户 → 403
        tenant_scope_denied（share 时 share_scope_denied）；带 tenant 未带 series（仅内部）
        → json 返回 {"schema":"hiveteam.business-report-tenant/v1","tenant":{...},
        "reports":[{"series":s,"report":<单组业务视图 payload>}]}；md 返回各组周报
        以 "\\n---\\n" 拼接的多组 Markdown。
        """
        qs = parse_qs(query or "", keep_blank_values=True)
        raw_series = (qs.get("series") or [""])[0].strip()
        tenant_id = (qs.get("tenant") or [""])[0].strip()
        fmt = ((qs.get("format") or ["md"])[0] or "md").strip().lower() or "md"
        has_share = "share" in qs
        share_token = (qs.get("share") or [""])[0].strip() if has_share else ""
        if fmt not in ("md", "json"):
            self._send_error_json(400, "bad_format", "format 只支持 md 或 json")
            return
        import business_view as _business_view
        scope = None
        if tenant_id:
            scope = _business_view.resolve_tenant_scope(tenant_id, raw_series or None)
            if not scope.get("ok") and scope.get("error") == "tenant_not_found":
                self._send_json({"error": "tenant_not_found"}, code=404)
                return
        if has_share:
            import business_share as _business_share
            try:
                token_payload = _business_share.verify(share_token)
            except Exception as exc:  # noqa: BLE001 - T-1504：过期/吊销 403，其它 401
                _share_code, _share_err = _share_error_response(exc)
                self._send_json({"error": _share_err}, code=_share_code)
                return
            token_series = str(token_payload.get("series") or "")
            if not _share_rate_limit_guard(self, token_payload, token_series):
                return
            if raw_series and raw_series != token_series:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            if scope is not None and token_series not in scope["allowed"]:
                self._send_json({"error": "share_scope_denied"}, code=403)
                return
            effective_series = token_series
        else:
            if scope is not None and not scope.get("ok"):
                self._send_json({"error": "tenant_scope_denied"}, code=403)
                return
            if raw_series:
                if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", raw_series):
                    self._send_error_json(400, "bad_series",
                                          "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                    return
                effective_series = raw_series
            elif scope is not None:
                effective_series = None
            else:
                self._send_error_json(400, "bad_series",
                                      "series 参数不合法（小写字母/数字/连字符，1-32 位）")
                return

        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return
        cards = []
        for c in (getattr(snap, "cards_by_id", {}) or {}).values():
            if isinstance(c, dict):
                cards.append(c)
        hive_dir = getattr(self.server, "hive_dir", "") or ""
        map_path = getattr(self.server, "business_map", "") or ""
        status_map = _business_view.load_status_map(map_path or None)

        def _build(series_name):
            payload = _business_view.build_business_view(
                cards, hive_dir, status_map, series=series_name,
                data_generated_at=getattr(snap, "data_generated_at", None) or None)
            meta = payload.setdefault("meta", {})
            meta["data_generated_at"] = snap.data_generated_at or None
            meta["task_count"] = len(cards)
            if has_share:
                payload = _business_view.external_projection(payload)
            return payload

        today = time.strftime("%Y%m%d")
        if effective_series is None:
            allowed = list(scope["allowed"])
            reports = [{"series": s, "report": _build(s)} for s in allowed]
            if fmt == "json":
                self._send_json({
                    "schema": "hiveteam.business-report-tenant/v1",
                    "tenant": {"id": scope["tenant"]["id"],
                               "name": scope["tenant"]["name"],
                               "series": allowed},
                    "reports": reports,
                })
                return
            md = "\n---\n".join(
                _business_view.render_report_markdown(r.get("report"), today=time.strftime("%Y-%m-%d"))
                for r in reports)
            filename = f"business-report-{scope['tenant']['id']}-{today}.md"
            self._send_text(
                md,
                content_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
            return
        payload = _build(effective_series)
        if fmt == "json":
            self._send_json(payload)
            return
        md = _business_view.render_report_markdown(payload)
        filename = f"business-report-{effective_series}-{today}.md"
        self._send_text(
            md,
            content_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    def _handle_summary(self):
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return
        self._send_json(snap.payload())

    def _handle_card(self, tid):
        tid = (tid or "").strip()
        if not TID_PATTERN.match(tid):
            self._send_error_json(400, "bad_tid", "任务 id 形如 T-0676")
            return
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming", dashboard.last_error() or "首份快照还没取到")
            return
        card = dashboard.card(tid)
        if card is None:
            self._send_error_json(404, "card_not_found", f"没有这张卡：{tid}")
            return
        self._attach_audit(card)
        # T-0919：时间线数据边界随响应一起给，页面不用猜哪些段是「快照没含」
        card = dict(card)
        card["timeline_scope"] = card_timeline_scope(card)
        self._send_json(card)

    # -- 沙盒接活（T-0921）：服务端签发 / 验签（进程内，24h 过期） ----------
    def _sandbox(self):
        return getattr(self.server, "sandbox", None)

    def _read_sandbox_json(self):
        """沙盒写入口共用的 body 解析（上限 SANDBOX_MAX_BODY）；不合法时已回错并返回 None。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > SANDBOX_MAX_BODY:
            self._send_error_json(413, "body_too_large",
                                  "body 必须在 1..%d 字节" % SANDBOX_MAX_BODY)
            return None
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_error_json(400, "bad_json", "body 必须是 JSON 对象")
            return None
        if not isinstance(body, dict):
            self._send_error_json(400, "bad_json", "body 必须是 JSON 对象")
            return None
        return body

    def _handle_sandbox_claim_post(self):
        box = self._sandbox()
        if box is None:
            self._send_error_json(503, "sandbox_off", "沙盒签发未启用（缺少服务端密钥）")
            return
        body = self._read_sandbox_json()
        if body is None:
            return
        ip = self.client_address[0] if self.client_address else ""
        status, payload = box.issue(body.get("tid"), body.get("who", ""), ip=ip)
        self._send_json(payload, code=status)

    def _handle_sandbox_submit_post(self):
        box = self._sandbox()
        if box is None:
            self._send_error_json(503, "sandbox_off", "沙盒签发未启用（缺少服务端密钥）")
            return
        body = self._read_sandbox_json()
        if body is None:
            return
        cid = body.get("id", body.get("cid", ""))
        ip = self.client_address[0] if self.client_address else ""
        status, payload = box.submit(cid, body.get("evidence", ""),
                                     body.get("summary", ""), ip=ip)
        self._send_json(payload, code=status)

    def _handle_sandbox_claim_get(self, cid):
        box = self._sandbox()
        if box is None:
            self._send_error_json(503, "sandbox_off", "沙盒签发未启用（缺少服务端密钥）")
            return
        status, payload = box.get(unquote(cid or ""))
        self._send_json(payload, code=status)

    def _handle_sandbox_proof_get(self, cid):
        box = self._sandbox()
        if box is None:
            self._send_error_json(503, "sandbox_off", "沙盒签发未启用（缺少服务端密钥）")
            return
        status, payload = box.proof(unquote(cid or ""))
        self._send_json(payload, code=status)

    def _handle_agent_receipt(self, rid):
        """公开只读：凭回执号看该条收件箱事件（含 note/evidence；不含 event_id/server_ts）。"""
        state_dir = str(getattr(self.server, "agent_state_dir", "") or "")
        if not state_dir:
            self._send_error_json(503, "agent_write_off",
                                  "写入口未启用（也就没有收件箱可读）")
            return
        inbox, _token_mod = self._agent_modules()
        rid = unquote(rid or "").strip()
        if not inbox.is_receipt_id(rid):
            self._send_error_json(400, "bad_receipt_id",
                                  "回执号形如 rc-<6~32 位小写十六进制>")
            return
        row = inbox.find_receipt(state_dir, rid)
        if row is None:
            self._send_error_json(404, "receipt_not_found",
                                  "查无此回执号（可能尚未提交或已被清理）")
            return
        self._send_json(inbox.public_receipt(row))

    def _attach_audit(self, card):
        """T-0763：把 `results/<task_ref>/audit.json` 的结论补进卡片证据。

        只补一个 verdict 字段，投影/白名单仍归 T-0755 的 projector。
        """
        results_dir = getattr(self.server, "results_dir", None)
        if not results_dir:
            return
        keys = [card.get("task_ref"), card.get("id")]
        for key in [k for k in keys if k]:
            path = Path(results_dir) / str(key) / "audit.json"
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            verdict = str(payload.get("verdict") or "")
            if verdict:
                card["audit_verdict"] = verdict
                return

    # -- 提案接口（T-0759）：业务在 proposals_api，这里只做路由与限流 ----------
    def _send_route(self, result):
        code, payload, headers = result
        if not headers:
            self._send_json(payload, code=code)
            return
        body = _json_bytes(payload)
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in headers.items():
            self.send_header(key, value)
        self._send_common_headers(self._cors_origin())
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _proposals(self):
        module = getattr(self.server, "proposals_module", None)
        if module is None:
            import proposals_api  # 与 dashboard_api 同目录
            module = proposals_api
        return module

    def _handle_proposals_list(self, query=""):
        module = self._proposals()
        store = getattr(self.server, "proposal_store", None)
        if store is None:
            self._send_error_json(503, "proposals_off", "提案库未挂载（启动时传 --proposals-file）")
            return
        self._send_route(module.list_proposals(store, query))

    def _handle_proposal(self, pid):
        module = self._proposals()
        store = getattr(self.server, "proposal_store", None)
        if store is None:
            self._send_error_json(503, "proposals_off", "提案库未挂载（启动时传 --proposals-file）")
            return
        self._send_route(module.get_proposal(store, (pid or "").strip()))

    # -- agent 写入口（T-0905）：验签 → scope → 配额 → 收件箱 -----------------
    def _agent_modules(self):
        inbox = getattr(self.server, "agent_inbox_module", None)
        token = getattr(self.server, "agent_token_module", None)
        if inbox is None:
            import agent_inbox as inbox  # 与本文件同目录
        if token is None:
            import agent_token as token
        self.server.agent_inbox_module = inbox
        self.server.agent_token_module = token
        return inbox, token

    def _agent_bearer(self):
        raw = (self.headers.get("Authorization") or "").strip()
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return (self.headers.get("X-Hive-Token") or "").strip()

    def _handle_agent_report(self):
        """收一条状态事件。这里只记账：不执行、不验收、不改卡。"""
        server = self.server
        state_dir = str(getattr(server, "agent_state_dir", "") or "")
        if not state_dir:
            self._send_error_json(
                503, "agent_write_off",
                "写入口未启用（启动时传 --agent-state-dir 或 HIVE_AGENT_STATE_DIR）")
            return
        secret = getattr(server, "agent_secret", None)
        if not secret:
            self._send_error_json(
                503, "secret_missing",
                "没有验签密钥，写入口拒绝受理；读接口不受影响")
            return
        inbox, token_mod = self._agent_modules()
        # 先把 body 收干净再判鉴权：401 提前 return 会留下一段没读的 body，
        # keep-alive 下它会被当成下一个请求行（线上实测 501 "Unsupported method"）。
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > AGENT_MAX_BODY:
            self._send_route((413, {
                "error": "body_too_large", "code": 413,
                "detail": f"body 必须在 1..{AGENT_MAX_BODY} 字节"},
                {"Connection": "close"}))
            return
        body = self.rfile.read(length)
        raw = self._agent_bearer()
        if not raw:
            self._send_error_json(401, "token_missing",
                                  "缺少令牌：Authorization: Bearer hv_... 或 X-Hive-Token")
            return
        try:
            payload = token_mod.verify(raw, secret=secret)
        except token_mod.AgentTokenError as exc:
            self._send_error_json(401, "token_invalid", str(exc))
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send_error_json(415, "bad_content_type",
                                  "Content-Type 必须是 application/json")
            return
        try:
            event = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_error_json(400, "bad_json", "body 不是合法 JSON")
            return
        if not isinstance(event, dict):
            self._send_error_json(400, "bad_event", "body 必须是 JSON 对象")
            return
        if str(event.get("agent") or "").strip() != payload["sub"]:
            self._send_error_json(403, "agent_mismatch",
                                  "事件里的 agent 必须等于令牌的 sub")
            return
        repo = str(event.get("repo") or "").strip()
        if not repo and len(payload.get("repos") or []) == 1:
            repo = payload["repos"][0]
            event["repo"] = repo
        if not token_mod.allows(payload, repo, str(event.get("tid") or "")):
            self._send_error_json(
                403, "scope_denied",
                f"令牌无权对 {repo or '（未给 repo）'}/{event.get('tid')} 上报")
            return
        quota = getattr(server, "agent_quota", None)
        # 重放先答：同一条事件不该因为「离上次太近」被 429 挡住，否则重试等于自锁。
        if inbox.known(state_dir, str(event.get("event_id") or "")):
            try:
                receipt = inbox.append(event, state_dir)
            except inbox.EventError as exc:
                self._send_error_json(400, "bad_event", str(exc))
                return
            self._send_json(dict(receipt, ok=True), code=202)
            return
        if quota is not None:
            decision = quota.take(payload["sub"])
            if not decision.ok:
                self._send_route((429, {
                    "ok": False, "error": "quota_exhausted", "code": 429,
                    "reason": decision.reason,
                    "retry_after": decision.retry_after,
                    "next_at": decision.next_at,
                    "detail": "演示期写入有限速；按 next_at 排下一次，别连点",
                }, {"Retry-After": str(decision.retry_after)}))
                return
        try:
            receipt = inbox.append(event, state_dir)
        except inbox.EventError as exc:
            self._send_error_json(400, "bad_event", str(exc))
            return
        self._send_json(dict(receipt, ok=True), code=202)

    def _handle_agent_inbox(self, query=""):
        state_dir = str(getattr(self.server, "agent_state_dir", "") or "")
        if not state_dir:
            self._send_error_json(503, "agent_write_off",
                                  "写入口未启用（也就没有收件箱可读）")
            return
        inbox, token_mod = self._agent_modules()
        params = parse_qs(query or "")
        try:
            since = int((params.get("since") or ["0"])[0] or 0)
            limit = int((params.get("limit") or ["20"])[0] or 20)
        except ValueError:
            self._send_error_json(400, "bad_query", "since/limit 必须是整数")
            return
        rows = inbox.read_since(state_dir, since, limit)
        raw = self._agent_bearer()
        if not raw:
            # 公开面：脱敏视图。不带令牌读不到原文，见 agent_inbox.redact()
            events = [inbox.redact(r) for r in rows]
            self._send_json({"ok": True, "since": since, "count": len(events),
                             "redacted": True, "events": events})
            return
        secret = getattr(self.server, "agent_secret", None)
        if not secret:
            self._send_error_json(503, "secret_missing",
                                  "没有验签密钥，不能验令牌；不带令牌只能读脱敏视图")
            return
        try:
            payload = token_mod.verify(raw, secret=secret)
        except token_mod.AgentTokenError as exc:
            self._send_error_json(401, "token_invalid", str(exc))
            return
        # 带令牌才是原文，而且只给它 scope 里的那些事件
        scoped = [r for r in rows
                  if token_mod.allows(payload, str(r.get("repo") or ""), str(r.get("tid") or ""))]
        self._send_json({"ok": True, "since": since, "count": len(scoped),
                         "redacted": False, "events": scoped})

    # -- 外网 Agent 网关公共鉴权（T-1617 起） ------------------------------
    def _agent_gateway_cards(self):
        """取当前快照的卡片字典；快照未就绪 → GatewayError(503)。"""
        import agent_gateway as _gw
        dashboard = self.server.dashboard
        snap = dashboard.peek(wait=getattr(self.server, "first_wait", 0.0))
        if snap is None:
            raise _gw.GatewayError(503, "warming", "任务快照尚未就绪")
        return getattr(snap, "cards_by_id", {}) or {}

    def _send_agent_error(self, status, error, detail=""):
        import agent_gateway as _gw
        self._send_json(_gw.error_payload(status, error, detail), code=int(status))

    def _agent_gateway_auth(self, scopes, path, *, method=None):
        """校验 Bearer 令牌 + 限流；失败直接写响应并返回 None，成功返回 auth dict。"""
        import agent_gateway as _gw
        header = self.headers.get("Authorization") or self.headers.get("authorization") or ""
        auth = _gw.verify_token(header, scopes)
        if not auth.get("ok"):
            status = int(auth.get("status") or 401)
            _gw.audit_event("agent.access.denied", agent_id=auth.get("agent_id") or "",
                            ok=False, reason=auth.get("error") or "unauthorized",
                            method=method or self.command, path=path)
            self._send_agent_error(status, auth.get("error") or "unauthorized")
            return None
        rl = _gw.rate_limit(auth["agent_id"], quota_per_min=auth.get("quota_per_min"))
        if not rl.get("allowed"):
            retry = int(rl.get("retry_after") or 1)
            _gw.audit_event("agent.rate_limited", agent_id=auth["agent_id"], ok=False,
                            reason="rate_limited", method=method or self.command,
                            path=path, retry_after=retry)
            payload = _gw.error_payload(429, "rate_limited", "超过每分钟配额")
            payload["retry_after"] = retry
            self._send_json(payload, code=429, headers={"Retry-After": str(retry)})
            return None
        return auth

    def _handle_agent_status(self, path="/api/agent/status"):
        """T-1645：GET /api/agent/status（本 token agent 的配额/窗口/计数）。"""
        import agent_gateway as _gw
        auth = self._agent_gateway_auth([], path)
        if auth is None:
            return
        payload = _gw.agent_status(auth["agent_id"], auth.get("scopes") or [],
                                   auth.get("quota_per_min") or 0)
        _gw.audit_event("agent.status.get", agent_id=auth["agent_id"], ok=True,
                        path=path)
        self._send_json(payload)

    def _handle_agent_admin_status(self, path="/api/agent/admin/status"):
        """T-1645：GET /api/agent/admin/status（admin scope 汇总各 agent 用量）。"""
        import agent_gateway as _gw
        auth = self._agent_gateway_auth(["admin"], path)
        if auth is None:
            return
        payload = _gw.admin_agent_status()
        _gw.audit_event("agent.admin.status", agent_id=auth["agent_id"], ok=True,
                        path=path)
        self._send_json(payload)

    def _handle_agent_tasks(self, query=""):
        """T-1617：GET /api/agent/tasks（外部安全字段 + 白名单 state 过滤）。"""
        import agent_gateway as _gw
        path = "/api/agent/tasks"
        auth = self._agent_gateway_auth(["tasks:read"], path)
        if auth is None:
            return
        qs = parse_qs(query or "", keep_blank_values=True)
        state = (qs.get("state") or ["ready"])[0].strip().lower() or "ready"
        series = (qs.get("series") or [""])[0].strip()
        raw_limit = (qs.get("limit") or [""])[0].strip()
        raw_offset = (qs.get("offset") or [""])[0].strip()
        try:
            limit = int(raw_limit) if raw_limit != "" else 20
            offset = int(raw_offset) if raw_offset != "" else 0
        except ValueError:
            self._send_agent_error(400, "bad_pagination", "limit/offset 必须是整数")
            return
        try:
            cards = self._agent_gateway_cards()
            payload = _gw.list_tasks(cards, state=state, series=series,
                                     limit=limit, offset=offset)
        except _gw.GatewayError as exc:
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        _gw.audit_event("agent.tasks.list", agent_id=auth["agent_id"], ok=True,
                        method="GET", path=path, state=state, series=series,
                        count=payload.get("count"), total=payload.get("total"))
        self._send_json(payload)

    def _handle_agent_task_get(self, tid, query=""):
        """T-1617：GET /api/agent/tasks/<id>（只暴露 ready 卡的外部安全字段）。"""
        import agent_gateway as _gw
        path = "/api/agent/tasks/" + str(tid or "")
        auth = self._agent_gateway_auth(["tasks:read"], path)
        if auth is None:
            return
        if "/" in str(tid or "") or not str(tid or "").strip():
            self._send_agent_error(404, "not_found", "任务不存在")
            return
        try:
            cards = self._agent_gateway_cards()
            payload = _gw.get_task(cards, tid)
        except _gw.GatewayError as exc:
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        _gw.audit_event("agent.tasks.get", agent_id=auth["agent_id"], ok=True,
                        method="GET", path=path, card_id=str(tid or ""))
        self._send_json(payload)

    def _agent_read_json_body(self, max_bytes=8192):
        """读取外网网关的小 JSON body；超限 413 并关闭连接（不盲读大包）。"""
        import agent_gateway as _gw
        raw_cl = self.headers.get("Content-Length")
        try:
            length = int(raw_cl) if raw_cl not in (None, "") else 0
        except ValueError:
            raise _gw.GatewayError(400, "bad_content_length", "Content-Length 非法")
        if length < 0:
            raise _gw.GatewayError(400, "bad_content_length", "Content-Length 非法")
        if length > max_bytes:
            self.close_connection = True
            raise _gw.GatewayError(413, "body_too_large", f"body 超过上限 {max_bytes} 字节")
        data = self.rfile.read(length) if length else b""
        if not data.strip():
            return {}
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise _gw.GatewayError(400, "bad_json", "body 必须是合法 JSON")
        if not isinstance(obj, dict):
            raise _gw.GatewayError(400, "bad_json", "body 必须是 JSON 对象")
        return obj

    def _agent_header_text(self, name):
        """取请求头并按 UTF-8 兜底解码（http.server 默认按 latin-1 读）。"""
        raw = self.headers.get(name)
        if raw is None:
            return ""
        try:
            return raw.encode("latin-1").decode("utf-8").strip()
        except (UnicodeEncodeError, UnicodeDecodeError):
            return str(raw).strip()

    def _agent_read_body(self, max_bytes):
        """流式读取外网提交 body，超限提前 413 并截断（不把超大包读进内存）。"""
        import agent_gateway as _gw
        raw_cl = self.headers.get("Content-Length")
        if raw_cl in (None, ""):
            raise _gw.GatewayError(400, "content_length_required", "需要 Content-Length")
        try:
            length = int(raw_cl)
        except ValueError:
            raise _gw.GatewayError(400, "bad_content_length", "Content-Length 非法")
        if length < 0:
            raise _gw.GatewayError(400, "bad_content_length", "Content-Length 非法")
        if length > max_bytes:
            self.close_connection = True
            raise _gw.GatewayError(413, "body_too_large", f"body 超过上限 {max_bytes} 字节")
        if length == 0:
            return b""
        chunks = []
        remaining = length
        total = 0
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                self.close_connection = True
                raise _gw.GatewayError(413, "body_too_large", f"body 超过上限 {max_bytes} 字节")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _handle_agent_admin_submissions(self, query=""):
        """T-1622：GET /api/agent/admin/submissions（admin scope，全部提交）。"""
        import agent_gateway as _gw
        path = "/api/agent/admin/submissions"
        auth = self._agent_gateway_auth(["admin"], path)
        if auth is None:
            return
        qs = parse_qs(query or "", keep_blank_values=True)
        status = (qs.get("status") or [""])[0].strip()
        try:
            rows = _gw.admin_list_submissions(
                status=status,
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        _gw.audit_event("agent.admin.submissions.list", agent_id=auth["agent_id"],
                        ok=True, method="GET", path=path, count=len(rows),
                        status=status)
        self._send_json({"schema": _gw.SUBMISSIONS_SCHEMA, "count": len(rows),
                         "submissions": rows})

    def _handle_agent_admin_review(self, sid, action, path):
        """T-1622：POST /api/agent/admin/submissions/<id>/accept|reject。"""
        import agent_gateway as _gw
        auth = self._agent_gateway_auth(["admin"], path, method="POST")
        if auth is None:
            return
        try:
            body = self._agent_read_json_body(8192)
            note = body.get("note", body.get("review_note", ""))
            meta = _gw.review_submission(
                sid, action, auth["agent_id"], note=note,
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            _gw.audit_event("agent.admin.submission." + str(action) + ".denied",
                            agent_id=auth["agent_id"], ok=False, reason=exc.error,
                            method="POST", path=path, submission_id=str(sid or ""))
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        self._send_json({"ok": True, "schema": _gw.SUBMISSION_SCHEMA,
                         "submission": meta})

    def _handle_agent_admin_download(self, sid, path):
        """T-1622：GET /api/agent/admin/submissions/<id>/download（admin 下载 zip）。"""
        import agent_gateway as _gw
        auth = self._agent_gateway_auth(["admin"], path)
        if auth is None:
            return
        try:
            meta, data = _gw.admin_download_submission(
                sid, runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            _gw.audit_event("agent.admin.submission.download.denied",
                            agent_id=auth["agent_id"], ok=False, reason=exc.error,
                            method="GET", path=path, submission_id=str(sid or ""))
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        _gw.audit_event("agent.admin.submission.download", agent_id=auth["agent_id"],
                        ok=True, method="GET", path=path,
                        submission_id=meta.get("submission_id"),
                        card_id=meta.get("card_id"))
        filename = str(meta.get("submission_id") or sid) + ".zip"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % filename)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _handle_agent_artifacts_get(self, query=""):
        """T-1621：GET /api/agent/artifacts（只列本 agent，可按 card 过滤）。"""
        import agent_gateway as _gw
        path = "/api/agent/artifacts"
        auth = self._agent_gateway_auth(["artifacts:read"], path)
        if auth is None:
            return
        qs = parse_qs(query or "", keep_blank_values=True)
        card = (qs.get("card") or [""])[0].strip()
        rows = _gw.list_artifacts(
            auth["agent_id"], card=card,
            runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
        )
        _gw.audit_event("agent.artifacts.list", agent_id=auth["agent_id"], ok=True,
                        method="GET", path=path, count=len(rows), card=card)
        self._send_json({"schema": _gw.ARTIFACTS_SCHEMA, "count": len(rows),
                         "artifacts": rows})

    def _handle_agent_artifacts_post(self, query=""):
        """T-1621：POST /api/agent/artifacts（只收元数据，不落二进制/base64）。"""
        import agent_gateway as _gw
        path = "/api/agent/artifacts"
        auth = self._agent_gateway_auth(["artifacts:write"], path, method="POST")
        if auth is None:
            return
        try:
            body = self._agent_read_json_body(16384)
            cards = self._agent_gateway_cards()
            rec = _gw.create_artifact(
                cards, body, auth["agent_id"],
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            _gw.audit_event("agent.artifact.create.denied", agent_id=auth["agent_id"],
                            ok=False, reason=exc.error, method="POST", path=path)
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        self._send_json({"ok": True, "schema": _gw.ARTIFACT_SCHEMA,
                         "artifact": rec}, code=201)

    def _handle_agent_submissions_list(self, query=""):
        """T-1620：GET /api/agent/submissions（只列本 agent，支持 card/status/limit）。"""
        import agent_gateway as _gw
        path = "/api/agent/submissions"
        auth = self._agent_gateway_auth(["submissions:read"], path)
        if auth is None:
            return
        qs = parse_qs(query or "", keep_blank_values=True)
        card = (qs.get("card") or [""])[0].strip()
        status = (qs.get("status") or [""])[0].strip()
        raw_limit = (qs.get("limit") or [""])[0].strip()
        try:
            limit = int(raw_limit) if raw_limit != "" else 50
        except ValueError:
            self._send_agent_error(400, "bad_limit", "limit 必须是整数")
            return
        try:
            rows = _gw.query_submissions(
                auth["agent_id"], card=card, status=status, limit=limit,
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        _gw.audit_event("agent.submissions.list", agent_id=auth["agent_id"], ok=True,
                        method="GET", path=path, count=len(rows), card=card,
                        status=status)
        self._send_json({"schema": _gw.SUBMISSIONS_SCHEMA, "count": len(rows),
                         "submissions": rows})

    def _handle_agent_submission_get(self, sid, query=""):
        """T-1620：GET /api/agent/submissions/<id>（跨 agent 统一 404）。"""
        import agent_gateway as _gw
        sid = str(sid or "")
        path = "/api/agent/submissions/" + sid
        auth = self._agent_gateway_auth(["submissions:read"], path)
        if auth is None:
            return
        if "/" in sid or not sid:
            self._send_agent_error(404, "not_found", "提交不存在")
            return
        try:
            meta = _gw.get_submission_for_agent(
                sid, auth["agent_id"],
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        _gw.audit_event("agent.submission.get", agent_id=auth["agent_id"], ok=True,
                        method="GET", path=path, submission_id=sid)
        self._send_json({"schema": _gw.SUBMISSION_SCHEMA,
                         "submission": _gw.submission_public_view(meta)})

    def _handle_agent_submission_cancel(self, sid, path):
        """T-1620：POST /api/agent/submissions/<id>/cancel。"""
        import agent_gateway as _gw
        auth = self._agent_gateway_auth(["submissions:write"], path, method="POST")
        if auth is None:
            return
        try:
            meta = _gw.cancel_submission(
                sid, auth["agent_id"],
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
            )
        except _gw.GatewayError as exc:
            _gw.audit_event("agent.submission.cancel.denied", agent_id=auth["agent_id"],
                            ok=False, reason=exc.error, method="POST", path=path,
                            submission_id=str(sid or ""))
            self._send_agent_error(exc.status, exc.error, exc.detail)
            return
        self._send_json({"ok": True, "schema": _gw.SUBMISSION_SCHEMA,
                         "submission": _gw.submission_public_view(meta)})

    def _handle_agent_submissions_post(self, query=""):
        """T-1619：POST /api/agent/submissions（zip/git bundle + manifest 头校验）。"""
        import base64
        import agent_gateway as _gw
        path = "/api/agent/submissions"
        auth = self._agent_gateway_auth(["submissions:write"], path, method="POST")
        if auth is None:
            return
        try:
            card = self._agent_header_text("X-Hive-Card")
            agent_hdr = self._agent_header_text("X-Hive-Agent")
            base = self._agent_header_text("X-Hive-Base")
            sha_hdr = self._agent_header_text("X-Hive-Sha256")
            message = self._agent_header_text("X-Hive-Message")
            required = (
                ("X-Hive-Card", card), ("X-Hive-Agent", agent_hdr),
                ("X-Hive-Base", base), ("X-Hive-Sha256", sha_hdr),
                ("X-Hive-Message", message),
            )
            missing = [name for name, val in required if not val]
            if missing:
                raise _gw.GatewayError(400, "missing_header",
                                       "缺少必填头: " + ", ".join(missing))
            if agent_hdr != auth["agent_id"]:
                raise _gw.GatewayError(403, "agent_mismatch",
                                       "X-Hive-Agent 与令牌身份不一致")
            # sha 格式在读 body 前先拒
            _gw.validate_sha256(sha_hdr, "X-Hive-Sha256")
            max_bytes = _gw.max_submit_bytes()
            ctype = (self.headers.get("Content-Type") or "").lower()
            is_json = "application/json" in ctype
            wire_max = int(max_bytes * 4 / 3) + 4096 if is_json else max_bytes
            raw = self._agent_read_body(wire_max)
            data = raw
            if is_json:
                try:
                    obj = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    raise _gw.GatewayError(400, "bad_json", "body 必须是合法 JSON")
                if not isinstance(obj, dict):
                    raise _gw.GatewayError(400, "bad_json", "body 必须是 JSON 对象")
                b64 = obj.get("content_base64")
                if b64 is None:
                    b64 = obj.get("zip_base64")
                if not isinstance(b64, str) or not b64.strip():
                    raise _gw.GatewayError(400, "bad_json", "缺少 content_base64")
                try:
                    data = base64.b64decode(b64, validate=True)
                except Exception:  # noqa: BLE001
                    raise _gw.GatewayError(400, "bad_base64", "content_base64 不是合法 base64")
                if len(data) > max_bytes:
                    raise _gw.GatewayError(413, "body_too_large",
                                           f"提交包超过上限 {max_bytes} 字节")
            cards = self._agent_gateway_cards()
            meta, replayed = _gw.create_submission(
                cards, card, auth["agent_id"], base, sha_hdr, message, data,
                runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
                max_bytes=max_bytes,
            )
            url = "/api/agent/submissions/" + meta["submission_id"]
            payload = {
                "schema": _gw.SUBMISSION_SCHEMA,
                "submission_id": meta["submission_id"],
                "status": meta["status"],
                "url": url,
                "replayed": bool(replayed),
                "submission": meta,
            }
            headers = {"Location": url}
            if replayed:
                headers["Idempotent-Replayed"] = "true"
            self._send_json(payload, code=200 if replayed else 201, headers=headers)
        except _gw.GatewayError as exc:
            _gw.audit_event("agent.submission.create.denied", agent_id=auth["agent_id"],
                            ok=False, reason=exc.error, method="POST", path=path,
                            card_id=self._agent_header_text("X-Hive-Card")[:64])
            self._send_agent_error(exc.status, exc.error, exc.detail)

    def _agent_gateway_card_or_error(self, cards, card_id):
        """校验卡存在且 ready；不存在 404，非 ready 409。"""
        import agent_gateway as _gw
        card_id = str(card_id or "").strip()
        card = cards.get(card_id) if isinstance(cards, dict) else None
        if not isinstance(card, dict):
            raise _gw.GatewayError(404, "not_found", "任务不存在")
        state = str(card.get("state") or "").strip().lower()
        if state != "ready":
            raise _gw.GatewayError(409, "card_not_available", "任务当前不可用")
        return card

    def _handle_agent_tasks_post(self, path, query=""):
        """T-1618：POST /api/agent/tasks/<id>/reserve 与 /reserve/cancel。"""
        import agent_gateway as _gw
        m_cancel = re.fullmatch(r"/api/agent/tasks/([^/]+)/reserve/cancel", path)
        m_reserve = re.fullmatch(r"/api/agent/tasks/([^/]+)/reserve", path)
        if not m_cancel and not m_reserve:
            self._send_agent_error(404, "not_found", "没有这个接口")
            return
        is_cancel = bool(m_cancel)
        card_id = m_cancel.group(1) if is_cancel else m_reserve.group(1)
        auth = self._agent_gateway_auth(["reservations:write"], path, method="POST")
        if auth is None:
            return
        event = "agent.reserve.cancel" if is_cancel else "agent.reserve"
        try:
            body = self._agent_read_json_body(8192)
            runtime_dir = getattr(self.server, "agent_runtime_dir", "") or None
            if is_cancel:
                rec = _gw.cancel_reservation(
                    card_id, auth["agent_id"],
                    reservation_id=body.get("reservation_id"),
                    runtime_dir=runtime_dir,
                )
                self._send_json({"ok": True, "schema": _gw.RESERVATION_SCHEMA,
                                 "reservation": rec})
            else:
                cards = self._agent_gateway_cards()
                self._agent_gateway_card_or_error(cards, card_id)
                rec = _gw.reserve_task(card_id, auth["agent_id"],
                                       ttl_seconds=body.get("ttl_seconds"),
                                       runtime_dir=runtime_dir)
                self._send_json({"ok": True, "schema": _gw.RESERVATION_SCHEMA,
                                 "reservation": rec}, code=201)
        except _gw.GatewayError as exc:
            _gw.audit_event(event + ".denied", agent_id=auth["agent_id"], ok=False,
                            reason=exc.error, method="POST", path=path, card_id=card_id)
            self._send_agent_error(exc.status, exc.error, exc.detail)

    def _handle_agent_reservations_get(self, query=""):
        """T-1618：GET /api/agent/reservations（只列本 token agent 的有效预约）。"""
        import agent_gateway as _gw
        path = "/api/agent/reservations"
        auth = self._agent_gateway_auth(["reservations:read"], path)
        if auth is None:
            return
        rows = _gw.list_reservations(
            auth["agent_id"], include_expired=False,
            runtime_dir=getattr(self.server, "agent_runtime_dir", "") or None,
        )
        _gw.audit_event("agent.reservations.list", agent_id=auth["agent_id"], ok=True,
                        method="GET", path=path, count=len(rows))
        self._send_json({"schema": _gw.RESERVATIONS_SCHEMA,
                         "count": len(rows), "reservations": rows})

    def do_POST(self):  # noqa: N802 - stdlib 约定
        parsed = urlparse(self.path)
        path = unquote(parsed.path or "/")
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        m_admin_review = re.fullmatch(r"/api/agent/admin/submissions/([^/]+)/(accept|reject)", path)
        if m_admin_review:
            self._handle_agent_admin_review(m_admin_review.group(1),
                                            m_admin_review.group(2), path)
            return
        if path == "/api/agent/artifacts":
            self._handle_agent_artifacts_post(parsed.query)
            return
        m_sub_cancel = re.fullmatch(r"/api/agent/submissions/([^/]+)/cancel", path)
        if m_sub_cancel:
            self._handle_agent_submission_cancel(m_sub_cancel.group(1), path)
            return
        if path == "/api/agent/submissions":
            self._handle_agent_submissions_post(parsed.query)
            return
        if path.startswith("/api/agent/tasks/"):
            self._handle_agent_tasks_post(path, parsed.query)
            return
        if path == "/api/agent/report":
            self._handle_agent_report()
            return
        if path == "/api/sandbox/claim":
            self._handle_sandbox_claim_post()
            return
        if path == "/api/sandbox/submit":
            self._handle_sandbox_submit_post()
            return
        if path == "/api/business/health/record":
            self._handle_business_health_record_post(parsed.query)
            return
        if path != "/api/proposals":
            self._send_error_json(404, "not_found", "只有 POST /api/proposals 可写")
            return
        module = self._proposals()
        store = getattr(self.server, "proposal_store", None)
        if store is None:
            self._send_error_json(503, "proposals_off", "提案库未挂载（启动时传 --proposals-file）")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._send_error_json(413, "body_too_large", "body 必须在 1..%d 字节" % MAX_BODY_BYTES)
            return
        body = self.rfile.read(length)
        limiter = getattr(self.server, "proposal_limiter", None) or module.RateLimiter()
        if not hasattr(self.server, "proposal_limiter"):
            self.server.proposal_limiter = limiter
        repo = getattr(self.server, "proposal_repo", None) or module.intake.GitRepo(str(ROOT_DIR))
        self._send_route(module.submit(
            store, limiter, body=body, headers=dict(self.headers), path=path,
            client_ip=self.client_address[0] if self.client_address else "",
            repo=repo))

    def _handle_tasks(self, query=""):
        """公开任务目录：只回 ready 卡（默认只回 open 卡），条数硬上限。

        T-0749 立了「有界」：只投影外部需要的字段、`?limit=` 默认 50 / 硬上限 200。
        T-0751 在其上加市场维度：
          1. **准入**：`open` 卡才对外（见 TASKS_MODES 的 auto/open/all）；
          2. **市场化字段**：difficulty / domain / est_hours / reward_rep（声誉，非货币），
             卡面没写就不出现这个键（老卡投影字节不变）；
          3. 仍然是**脱敏**投影：不出现 owner / result / 内部账户名。
        """
        server = self.server
        limit = int(getattr(server, "max_tasks", DEFAULT_MAX_TASKS) or DEFAULT_MAX_TASKS)
        mode = str(getattr(server, "tasks_mode", DEFAULT_TASKS_MODE) or DEFAULT_TASKS_MODE)
        if mode not in TASKS_MODES:
            mode = DEFAULT_TASKS_MODE
        clamped = False
        if query:
            raw = (parse_qs(query).get("limit") or [""])[0].strip()
            if raw:
                try:
                    want = int(raw)
                except ValueError:
                    self._send_error_json(400, "bad_limit", "limit 必须是正整数")
                    return
                if want < 1:
                    self._send_error_json(400, "bad_limit", "limit 必须 ≥ 1")
                    return
                if want > HARD_MAX_TASKS:
                    want = HARD_MAX_TASKS
                    clamped = True
                limit = want
        limit = max(1, min(limit, HARD_MAX_TASKS))

        dashboard = server.dashboard
        snap = dashboard.peek(wait=getattr(server, "first_wait", 0.0))
        if snap is None:
            self._send_error_json(503, "warming",
                                  dashboard.last_error() or "首份快照还没取到",
                                  hint="稍后重试；/api/healthz 可看取数状态")
            return

        ready_cards = [
            card for card in (snap.cards_by_id or {}).values()
            if str(card.get("state") or "").strip().lower() == "ready"
        ]
        # 卡库里有没有人用 open 这个字段——auto 档据此决定口径
        declared = any("open" in card for card in ready_cards)
        open_only = mode == "open" or (mode == "auto" and declared)

        ready = []
        for card in ready_cards:
            market = {k: card[k] for k in MARKET_FIELDS if k in card}
            if not market:
                market = dashboard.market_of(card.get("id"))
            if open_only and market.get("open") is not True:
                continue
            entry = {
                "id": str(card.get("id") or ""),
                "title": str(card.get("title") or ""),
                "repo": str(card.get("repo") or ""),
                "priority": str(card.get("priority") or ""),
                "series": str(card.get("series") or ""),
                "needs": card.get("needs") or [],
                "paths": card.get("paths") or [],
                "verify": card.get("verify") or [],
                "complexity": str(card.get("complexity") or ""),
                "updated_at": str(card.get("updated_at") or ""),
            }
            if "open" in market:
                entry["open"] = bool(market["open"])
            elif declared:
                # 卡库里有人用 open 这个字段时，没标的卡一律标 false——
                # 口径不撒谎：外部看到的就是「这张不可领」，而不是「不知道」。
                entry["open"] = False
            for key in ("difficulty", "domain", "est_hours", "reward_rep"):
                if key in market:
                    entry[key] = market[key]
            # T-1380：FDE 字段有值才写（老卡不新增键）
            for key in ("discovery_status", "business_outcome", "demo_ref", "blocked_reason"):
                if card.get(key):
                    entry[key] = card[key]
            ready.append(entry)
        ready.sort(key=lambda t: t["id"])
        total = len(ready)
        self._send_json({
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "data_generated_at": snap.data_generated_at or None,
            "total_ready": total,
            "count": min(total, limit),
            "limit": limit,
            "limit_hard": HARD_MAX_TASKS,
            "limit_clamped": clamped,
            "truncated": total > limit,
            "mode": mode,
            "open_only": open_only,
            "market_declared": declared,
            "market_notice": "reward_rep 是声誉分（非货币）：无资金流、不可兑换、不参与结算",
            "tasks": ready[:limit],
            # T-1373：公开演示体验池（独立字段，显式 demo:true；不计入 total_ready / count / tasks）
            "demo_tasks": sandbox_demo_tasks(),
            "demo_tasks_count": len(SANDBOX_TASKS),
            "demo_notice": SANDBOX_DEMO_NOTICE,
        })

    def _handle_stream(self):
        dashboard = self.server.dashboard
        lock = getattr(self.server, "sse_lock", None)
        if lock is not None:
            with lock:
                self.server.sse_clients = int(getattr(self.server, "sse_clients", 0)) + 1
        interval = float(getattr(self.server, "stream_interval", DEFAULT_STREAM_INTERVAL) or 3.0)
        origin = self._cors_origin()

        self.close_connection = True  # 流靠关连接结束，不设 Content-Length
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self._send_common_headers(origin)
        self.end_headers()

        write = self.wfile.write

        def emit(payload):
            write(b"data: " + _json_bytes(payload) + b"\n\n")
            self.wfile.flush()

        try:
            write(f"retry: {STREAM_RETRY_MS}\n\n".encode("utf-8"))
            self.wfile.flush()
            sent = -1
            while True:
                snap, generation = dashboard.wait(sent, interval)
                if snap is not None and generation != sent:
                    emit({"summary": snap.payload()})
                    sent = generation
                else:
                    emit({
                        "type": "heartbeat",
                        "ts": _iso(datetime.now(timezone.utc)),
                        "age_s": round(snap.age_s, 1) if snap else None,
                        "snapshot": snap is not None,
                    })
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            if lock is not None:
                with lock:
                    self.server.sse_clients = max(
                        0, int(getattr(self.server, "sse_clients", 1)) - 1)

    def _handle_leaderboard(self, query):
        """战绩榜（T-0753）：非货币声誉分，对外只给 ref，不泄内部账户名。"""
        server = self.server
        window = "all"
        limit = 10
        if query:
            params = parse_qs(query)
            raw_window = (params.get("window") or [""])[0].strip().lower()
            if raw_window:
                if raw_window not in LEADERBOARD_WINDOWS:
                    self._send_error_json(
                        400, "bad_window",
                        "window 只接受 " + " / ".join(LEADERBOARD_WINDOWS))
                    return
                window = raw_window
            raw_limit = (params.get("limit") or [""])[0].strip()
            if raw_limit:
                try:
                    limit = int(raw_limit)
                except ValueError:
                    self._send_error_json(400, "bad_limit", "limit 必须是正整数")
                    return
                if limit < 1:
                    self._send_error_json(400, "bad_limit", "limit 必须 ≥ 1")
                    return
        board = getattr(server, "leaderboard", None)
        if board is None:
            self._send_json({"available": False, "currency": "none",
                             "window": window, "count": 0, "items": [],
                             "reason": "not_configured",
                             "detail": "未配置声誉快照"})
            return
        self._send_json(board.payload(window, limit=limit))

    def _handle_static(self, path):
        """可选静态目录：让 /dashboard 与 /api/* 走同一个 origin（本地联调/单容器部署）。

        生产仍由 Caddy 挂 web/；这里只为 smoke 与无 Caddy 的演示提供同源页面。
        只允许读 web/ 下的常规文件，路径越界一律 404。
        """
        web_dir = getattr(self.server, "web_dir", None)
        if web_dir is None:
            self._send_error_json(404, "not_found", "没有配置静态目录")
            return
        rel = (path or "").lstrip("/")
        if rel in ("", "dashboard", "dashboard/", "dashboard.html"):
            rel = "dashboard.html"
        elif rel == "sample-summary.json":
            pass
        elif rel.startswith("dashboard/"):
            rel = rel[len("dashboard/"):] or "dashboard.html"
        if not rel or "/" in rel and rel.startswith("."):
            self._send_error_json(404, "not_found", f"没有这个文件：{path}")
            return
        try:
            target = (web_dir / rel).resolve()
            target.relative_to(web_dir.resolve())
        except (ValueError, OSError):
            self._send_error_json(404, "not_found", f"没有这个文件：{path}")
            return
        if not target.is_file():
            self._send_error_json(404, "not_found", f"没有这个文件：{path}")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/json", "application/javascript"):
            ctype += "; charset=utf-8"
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._send_common_headers(self._cors_origin())
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)


class _ThreadingServer(ThreadingHTTPServer):
    """T-0832 负载基线抓到的：默认 backlog=5，50 个 SSE 客户端同时连会有一批被 RST。

    `request_queue_size` 必须在 `server_activate()` 之前生效，所以只能靠类属性，
    实例上再赋值已经晚了。只影响接入排队，不改变任何响应语义。
    """

    request_queue_size = 256
    daemon_threads = True


def make_server(dashboard, *, host=DEFAULT_HOST, port=DEFAULT_PORT,
                allowed_origins=None, stream_interval=DEFAULT_STREAM_INTERVAL,
                first_wait=0.0, verbose=False, web_dir=None,
                max_tasks=DEFAULT_MAX_TASKS, tasks_mode=DEFAULT_TASKS_MODE,
                leaderboard=None, proposals_file="", proposals_repo="", results_dir="",
                repo_root=None, agent_state_dir="", agent_secret=None,
                agent_quota=None, sandbox=None, hive_dir=None, business_map=""):
    server = _ThreadingServer((host, int(port)), DashboardHandler)
    server.daemon_threads = True
    server.dashboard = dashboard
    server.allowed_origins = tuple(allowed_origins or ())
    server.stream_interval = float(stream_interval)
    server.first_wait = float(first_wait)
    server.verbose = bool(verbose)
    server.web_dir = Path(web_dir).resolve() if web_dir else None
    # /api/tasks.json 的默认条数（同样受 HARD_MAX_TASKS 夹紧）
    server.max_tasks = max(1, min(int(max_tasks or DEFAULT_MAX_TASKS), HARD_MAX_TASKS))
    # 公开目录准入模式：auto / open / all（T-0751）
    server.tasks_mode = tasks_mode if tasks_mode in TASKS_MODES else DEFAULT_TASKS_MODE
    # 声誉榜快照（T-0753）：LeaderboardFile 或 None（接口回空榜，不 500）
    server.leaderboard = leaderboard
    # 提案接口（T-0759）：库文件为空则接口回 503（不拿内存假库糊弄线上）
    server.proposal_store = None
    server.proposal_limiter = None
    server.proposal_repo = proposals_repo or ROOT_DIR
    if proposals_file:
        import proposals_api as _proposals_api
        server.proposals_module = _proposals_api
        server.proposal_store = _proposals_api.ProposalStore(str(proposals_file))
        server.proposal_limiter = _proposals_api.RateLimiter()
    server.results_dir = str(results_dir or "")
    server.repo_root = Path(repo_root).resolve() if repo_root else None
    # T-1382：业务视图只读协调仓 discovery/ plans/；未显式给就尝试取数据源的 hive_dir
    if hive_dir is None:
        hive_dir = getattr(getattr(dashboard, "_source", None), "hive_dir", "") or ""
    server.hive_dir = str(hive_dir or "")
    server.business_map = str(business_map or os.environ.get("BUSINESS_STATUS_MAP", "") or "")
    # agent 写入口（T-0905）：状态目录为空 = 关闭，接口回 503，读路径完全不变
    server.agent_state_dir = str(agent_state_dir or "")
    server.agent_secret = agent_secret
    server.agent_inbox_module = None
    server.agent_token_module = None
    if server.agent_state_dir:
        import agent_quota as _agent_quota
        server.agent_quota = agent_quota or _agent_quota.Quota(
            Path(server.agent_state_dir) / "quota.json")
    else:
        server.agent_quota = agent_quota
    server.sse_clients = 0
    server.sse_lock = threading.Lock()
    # T-0921：沙盒接活签发器；没传就按环境变量/密钥文件决定（缺密钥 → 503）
    server.sandbox = sandbox if sandbox is not None else SandboxClaims(load_sandbox_secret())
    return server


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------
def _default_hive_dir() -> Path:
    """找协调仓：$HIVE_DIR 优先；否则从脚本往上几层找带 hive.py 的 hive/ 目录。

    worktree 布局下脚本在 .worktrees/<agent>/<tid>/scripts/ 里，协调仓在更上层，
    所以不能只看“脚本同级”。
    """
    env = os.environ.get("HIVE_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    roots = [here.parents[i] for i in range(1, min(6, len(here.parents)))]
    roots.append(Path.cwd())
    for root in roots:
        candidate = root / "hive"
        if (candidate / "hive.py").is_file():
            return candidate
        if (root / "hive.py").is_file():
            return root
    return here.parents[1].parent / "hive"


def _saved_time_hive_dir(hive_dir) -> Path:
    """T-0922：定位带 tasks/ 的协调仓根。

    线上容器把 dashboard-p3 挂在 /hive，协调仓实际在 /hive/hive（tasks/ 在下层），
    而 HIVE_DIR=/hive 时 `_default_hive_dir()` 会直接返回上层，所以要兼容这两种布局。
    """
    base = Path(hive_dir)
    if (base / "tasks").is_dir():
        return base
    nested = base / "hive"
    if (nested / "tasks").is_dir():
        return nested
    return base


def _default_leaderboard_file(hive_dir) -> Path:
    env = os.environ.get("REPUTATION_FILE")
    if env:
        return Path(env)
    return Path(hive_dir) / ".hive" / "reputation.json"


def _default_cache_file() -> Path:
    env = os.environ.get("DASHBOARD_CACHE_FILE")
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "hive-dashboard-summary.json"


def build_parser(argv=None):
    parser = argparse.ArgumentParser(
        prog="dashboard_api.py",
        description="hive 看板只读聚合 API + SSE（T-0676）",
    )
    parser.add_argument("--serve", action="store_true", help="起 HTTP 服务（默认行为）")
    parser.add_argument("--once", action="store_true", help="只取一次数，打印后退出")
    parser.add_argument("--json", action="store_true", help="--once 时输出 JSON（默认就是）")
    parser.add_argument("--pretty", action="store_true", help="--once 时缩进输出")
    parser.add_argument("--host", default=os.environ.get("DASHBOARD_API_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("DASHBOARD_API_PORT", DEFAULT_PORT)))
    parser.add_argument("--business-map",
                        default=os.environ.get("BUSINESS_STATUS_MAP", ""),
                        help="业务视图状态映射表 JSON（默认 config/business-status-map.json）")
    parser.add_argument("--hive-dir", default=str(_default_hive_dir()),
                        help="协调仓路径（默认 $HIVE_DIR 或仓库同级的 hive/）")
    parser.add_argument("--python", default=os.environ.get("DASHBOARD_PYTHON") or sys.executable,
                        help="跑 hive.py 的解释器")
    parser.add_argument("--status-file", default="",
                        help="改用本地状态 JSON（离线演示/联调），不再起子进程")
    parser.add_argument("--web-dir", default=os.environ.get("DASHBOARD_WEB_DIR", ""),
                        help="可选静态目录：同源提供 /dashboard 与示例数据（默认不提供）")
    parser.add_argument("--cache-file", default=str(_default_cache_file()),
                        help="快照落盘路径；传空串关闭（DASHBOARD_CACHE_FILE）")
    parser.add_argument("--ttl", type=float, default=DEFAULT_TTL,
                        help=f"快照保鲜秒数，超过就同步刷新（默认 {DEFAULT_TTL:.0f}）")
    parser.add_argument("--refresh", type=float, default=DEFAULT_REFRESH,
                        help=f"后台刷新间隔秒数（默认 {DEFAULT_REFRESH:.0f}）")
    parser.add_argument("--data-warn-seconds", type=float,
                        default=_env_seconds("DASHBOARD_DATA_WARN_S", "HIVE_DATA_WARN_S",
                                             default=DEFAULT_DATA_WARN_S),
                        help=f"数据年龄超过该秒数显黄（默认 {DEFAULT_DATA_WARN_S:.0f}）")
    parser.add_argument("--data-critical-seconds", type=float,
                        default=_env_seconds("DASHBOARD_DATA_CRITICAL_S", "HIVE_DATA_CRITICAL_S",
                                             default=DEFAULT_DATA_CRITICAL_S),
                        help=f"数据年龄超过该秒数显红（默认 {DEFAULT_DATA_CRITICAL_S:.0f}）")
    parser.add_argument("--stream-interval", type=float, default=DEFAULT_STREAM_INTERVAL,
                        help=f"SSE 心跳间隔秒数（默认 {DEFAULT_STREAM_INTERVAL:.0f}）")
    parser.add_argument("--max-events", type=int, default=DEFAULT_MAX_EVENTS)
    parser.add_argument("--max-done-cards", type=int, default=DEFAULT_MAX_DONE_CARDS)
    parser.add_argument("--max-tasks", type=int,
                        default=int(os.environ.get("DASHBOARD_MAX_TASKS", DEFAULT_MAX_TASKS)),
                        help=f"/api/tasks.json 默认返回条数（硬上限 {HARD_MAX_TASKS}）")
    parser.add_argument("--tasks-mode", choices=list(TASKS_MODES),
                        default=os.environ.get(TASKS_MODE_ENV, DEFAULT_TASKS_MODE),
                        help="公开目录准入：auto（有卡声明 open 才只回 open）"
                             "/ open（线上）/ all（回滚到全量 ready）")
    parser.add_argument("--first-wait", type=float,
                        default=float(os.environ.get("DASHBOARD_FIRST_WAIT", 5.0)),
                        help="冷启动时一个请求最多等首份快照几秒（默认 5，超时回 503）")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                        help="单次取数超时秒数")
    parser.add_argument("--tz-offset", type=int, default=8, help="“今天”按哪个时区切（默认 +8）")
    parser.add_argument("--allow-origin", action="append", default=None,
                        help="允许跨域的来源，可重复；支持 * 与 http://localhost:*（默认见下）")
    parser.add_argument("--allow-autosync", action="store_true",
                        help="允许 hive 自己 autosync（默认关闭，看板不改协调仓）")
    parser.add_argument("--no-cache", action="store_true", help="等价 --cache-file ''")
    parser.add_argument("--leaderboard-file", default="",
                        help="声誉快照 JSON（默认 $REPUTATION_FILE 或 <hive>/.hive/reputation.json）")
    parser.add_argument("--leaderboard-ttl", type=float,
                        default=float(os.environ.get("REPUTATION_TTL", LEADERBOARD_TTL)),
                        help=f"声誉快照重读间隔秒数（默认 {LEADERBOARD_TTL:.0f}）")
    parser.add_argument("--proposals-file", default=os.environ.get("PROPOSALS_FILE", ""),
                        help="提案库 JSON（T-0759）；传空串则 /api/proposals 回 503")
    parser.add_argument("--proposals-repo", default="",
                        help="提案闸门读 base 的仓库根（默认本仓）")
    parser.add_argument("--results-dir", default=os.environ.get("HIVE_RESULTS_DIR", ""),
                        help="T-0762 的 results/ 目录：卡详情补审计结论（默认关闭）")
    parser.add_argument("--agent-state-dir",
                        default=os.environ.get("HIVE_AGENT_STATE_DIR", ""),
                        help="agent 写入口的收件箱目录（默认关闭；容器里一般 "
                             "/var/lib/hive-agent）")
    parser.add_argument("-v", "--verbose", action="store_true")
    return parser


DEFAULT_ORIGINS = (
    "https://hiveteam.quye.com",
    "https://quye.com",
    "http://localhost:*",
    "http://127.0.0.1:*",
)


def _build_source(args):
    if args.status_file:
        return StatusFile(args.status_file), "status-file"
    return StatusCommand(
        args.hive_dir,
        python=args.python,
        timeout=args.timeout,
        allow_autosync=args.allow_autosync,
    ), "hive-status"


def main(argv=None) -> int:
    try:  # Windows 控制台默认 GBK，中文 JSON 得自己钉住
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    args = build_parser(argv).parse_args(argv)
    log = (lambda msg: sys.stderr.write(f"[dashboard] {msg}\n")) if args.verbose else (lambda msg: None)

    source, label = _build_source(args)
    cache_file = "" if args.no_cache else (args.cache_file or "")
    # 市场字段只从协调仓卡面读；status-file / 测试快照直接把字段写在卡里。
    market = None
    if not args.status_file:
        market = MarketIndex(args.hive_dir, log=log)
    # T-0922：线上 API 用 --status-file 跑，但省时估算字段在协调仓卡面里，
    # 所以即使 status-file 模式也建索引（找不到 tasks/ 则为 None，按无估算处理）。
    saved_dir = _saved_time_hive_dir(args.hive_dir)
    saved_time_index = SavedTimeIndex(saved_dir, log=log) if (saved_dir / "tasks").is_dir() else None
    dashboard = Dashboard(
        source,
        ttl=args.ttl,
        tz_offset=args.tz_offset,
        max_events=args.max_events,
        max_done_cards=args.max_done_cards,
        cache_file=cache_file or None,
        source_label=label,
        log=log,
        data_warn_s=args.data_warn_seconds,
        data_critical_s=args.data_critical_seconds,
        market=market,
        saved_time=saved_time_index,
    )

    if args.once or not args.serve:
        try:
            snap = dashboard.refresh(force=True)
        except SourceError as exc:
            sys.stderr.write(f"[dashboard] 取数失败：{exc}\n")
            return 1
        payload = snap.payload()
        sys.stdout.write(json.dumps(payload, ensure_ascii=False,
                                    indent=2 if args.pretty else None))
        sys.stdout.write("\n")
        return 0

    origins = tuple(args.allow_origin) if args.allow_origin else DEFAULT_ORIGINS
    dashboard.load_cache()
    board_file = (Path(args.leaderboard_file) if args.leaderboard_file
                  else _default_leaderboard_file(args.hive_dir))
    leaderboard = LeaderboardFile(board_file, ttl=args.leaderboard_ttl, log=log)
    server = make_server(
        dashboard,
        host=args.host,
        port=args.port,
        allowed_origins=origins,
        stream_interval=args.stream_interval,
        first_wait=args.first_wait,
        verbose=args.verbose,
        web_dir=args.web_dir or None,
        max_tasks=args.max_tasks,
        tasks_mode=args.tasks_mode,
        leaderboard=leaderboard,
        proposals_file=args.proposals_file,
        proposals_repo=args.proposals_repo or ROOT_DIR,
        results_dir=args.results_dir,
        agent_state_dir=args.agent_state_dir,
        agent_secret=(load_agent_secret() if args.agent_state_dir else None),
        hive_dir=args.hive_dir,
        business_map=args.business_map,
    )
    refresher = Refresher(dashboard, interval=args.refresh, log=log)
    refresher.start()
    host, port = server.server_address[:2]
    sys.stderr.write(
        f"[dashboard] 只读看板 API 已起：http://{host}:{port} "
        f"(ttl={args.ttl:.0f}s refresh={args.refresh:.0f}s source={label})\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        refresher.stop()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
