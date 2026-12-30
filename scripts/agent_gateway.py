#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外网 Agent 网关基础库（FDE v0.7 / T-1616 起）。

职责
----
外网 Agent 不直连 hive 与内网 gitea，只通过 hiveteam 网关的受限令牌访问：
  * 令牌只保存 sha256 摘要（`HIVE_AGENT_TOKENS_FILE`），明文 token 不落盘、不打印；
  * 恒定时间比摘要；缺 / 坏 / 过期 → 401，scope 不足 → 403；
  * 每 agent 每分钟配额限流，超限 → 429 + Retry-After；
  * 访问与操作审计写既有 business audit JSONL（带哈希链，敏感字段脱敏）；
  * 任务列表只投影外部安全字段，不暴露 owner / agent / lease / 内部路径。

令牌文件格式（每行一条，空行与 # 注释忽略）::

    agent_id:sha256(token):scope:quota_per_min[:expires_at]

  * sha256(token) 为 64 位十六进制（可带 `sha256:` 前缀）；
  * scope 可写 `agent`（全部普通能力）、`admin`（含管理能力）或逗号分隔的
    `tasks:read,reservations:write,...`；
  * quota_per_min 为正整数；`0` 表示不限流；
  * expires_at 可选：unix 秒或 ISO8601；过期令牌拒绝。

缺 `HIVE_AGENT_TOKENS_FILE` 或文件不存在 → 没有可用令牌 → 全部拒绝（fail-closed）。
纯标准库，跨平台。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
TOKENS_FILE_ENV = "HIVE_AGENT_TOKENS_FILE"
RUNTIME_DIR_ENV = "HIVE_AGENT_RUNTIME_DIR"
AUDIT_ENV = "HIVE_BUSINESS_SHARE_AUDIT"
NOW_ENV = "HIVE_AGENT_NOW"
DEFAULT_AUDIT_PATH = Path.home() / ".hive" / "business_share_audit.jsonl"
DEFAULT_RESERVE_TTL_S = 600
DEFAULT_MAX_SUBMIT_BYTES = 5 * 1024 * 1024
DEFAULT_RATE_QUOTA = 60
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

AGENT_SCOPES = frozenset({
    "tasks:read",
    "reservations:read",
    "reservations:write",
    "submissions:read",
    "submissions:write",
    "artifacts:read",
    "artifacts:write",
})
ADMIN_SCOPES = AGENT_SCOPES | {"admin"}

TASKS_SCHEMA = "hiveteam.agent.tasks/v1"
TASK_SCHEMA = "hiveteam.agent.task/v1"
ERROR_SCHEMA = "hiveteam.agent.error/v1"
RESERVATIONS_SCHEMA = "hiveteam.agent.reservations/v1"
RESERVATION_SCHEMA = "hiveteam.agent.reservation/v1"
RESERVE_TTL_ENV = "HIVE_AGENT_RESERVE_TTL"
MAX_RESERVE_TTL_S = 86400

_STATE_LABELS = {
    "ready": "ready",
    "assigned": "claimed",
    "running": "claimed",
    "submitted": "in_review",
    "done": "done",
    "closed": "done",
    "blocked": "blocked",
    "shelved": "shelved",
}

_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict = {}
_AUDIT_LOCK = threading.RLock()
_FILE_LOCK = threading.RLock()


class GatewayError(Exception):
    """网关业务错误：带 HTTP 状态码与机器可读错误码。"""

    def __init__(self, status: int, error: str, detail: str = ""):
        super().__init__(detail or error)
        self.status = int(status)
        self.error = str(error)
        self.detail = str(detail or "")

    def payload(self) -> dict:
        return error_payload(self.status, self.error, self.detail)


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def error_payload(status: int, error: str, detail: str = "") -> dict:
    payload = {"schema": ERROR_SCHEMA, "code": int(status), "error": str(error)}
    if detail:
        payload["detail"] = redact_text(str(detail))[:500]
    return payload


def current_time(now=None) -> float:
    """统一时间源：显式参数 > HIVE_AGENT_NOW（秒或 ISO8601）> 当前时间。"""
    if now is not None:
        return float(now)
    raw = (os.environ.get(NOW_ENV) or "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            parsed = parse_iso(raw)
            if parsed is not None:
                return parsed
    return time.time()


def parse_iso(value):
    """解析 unix 秒数字或 ISO8601 字符串，失败返回 None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def iso_time(ts=None) -> str:
    ts = current_time() if ts is None else float(ts)
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def sha256_hex(data) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def runtime_root(runtime_dir=None) -> Path:
    """runtime 根：显式 > HIVE_AGENT_RUNTIME_DIR > 仓库根/runtime。"""
    if runtime_dir:
        return Path(runtime_dir)
    env = (os.environ.get(RUNTIME_DIR_ENV) or "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[1] / "runtime"


def external_agent_dir(runtime_dir=None) -> Path:
    return runtime_root(runtime_dir) / "external_agent"


def external_inbox_dir(runtime_dir=None) -> Path:
    return runtime_root(runtime_dir) / "external_inbox"


def read_json_file(path, default=None):
    """只读 JSON 文件；不存在 / 坏 JSON 返回 default。"""
    p = Path(path)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def atomic_write_json(path, obj) -> None:
    """原子写 JSON（同目录临时文件 + os.replace）。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


# --------------------------------------------------------------------------- #
# 脱敏
# --------------------------------------------------------------------------- #
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_SECRET_KEY_RE = re.compile(r"(?i)(token|secret|password|passwd|authorization|cookie)")
_SECRET_VALUE_RE = re.compile(r"(?i)(token|secret|password|passwd|authorization)\s*[=:]\s*\S+")
_REDACT_KEYS = {
    "authorization", "token", "access_token", "refresh_token", "secret",
    "password", "passwd", "cookie", "set-cookie", "x-hive-token",
}


def _redact_assignment(match) -> str:
    text = match.group(0)
    if "=" in text:
        return text.split("=", 1)[0] + "=***"
    return text.split(":", 1)[0] + ":***"


def redact_text(text: str) -> str:
    """把文本里的 Bearer 头 / token=xxx 形式替换成 ***，避免回显凭据。"""
    if not isinstance(text, str):
        text = str(text)
    text = _BEARER_RE.sub(r"\1***", text)
    text = _SECRET_VALUE_RE.sub(_redact_assignment, text)
    return text


def redact_obj(obj):
    """递归脱敏：敏感键整体替换，字符串值里的 Bearer/token= 形式替换。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k)
            if key.lower() in _REDACT_KEYS or _SECRET_KEY_RE.search(key):
                out[key] = "***"
            else:
                out[key] = redact_obj(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


# --------------------------------------------------------------------------- #
# 令牌加载与校验
# --------------------------------------------------------------------------- #
def _default_tokens_file(tokens_file=None) -> Path:
    if tokens_file:
        return Path(tokens_file)
    env = (os.environ.get(TOKENS_FILE_ENV) or "").strip()
    return Path(env) if env else Path("")


def _normalize_digest(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    return text


def _expand_scopes(raw: str) -> frozenset:
    tokens = [s.strip().lower() for s in str(raw or "").replace("+", ",").split(",") if s.strip()]
    out = set()
    for tok in tokens:
        if tok == "agent":
            out |= AGENT_SCOPES
        elif tok == "admin":
            out |= ADMIN_SCOPES
        else:
            out.add(tok)
    return frozenset(out)


def load_tokens(tokens_file=None, now=None) -> list:
    """解析令牌文件，返回 dict 列表；坏行/非法字段跳过（不抛异常）。

    每项：agent_id / digest / scopes / quota_per_min / expires_at(可空)。
    """
    p = _default_tokens_file(tokens_file)
    if not str(p) or not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    now_ts = current_time(now)
    out = []
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split(":")
        if len(parts) < 4:
            continue
        agent_id = parts[0].strip()
        # 摘要字段：64 位 hex 或 sha256:<hex>（后者会被冒号拆成两段）
        if parts[1].strip().lower() == "sha256" and len(parts) >= 5:
            digest = _normalize_digest("sha256:" + parts[2])
            rest = parts[3:]
        else:
            digest = _normalize_digest(parts[1])
            rest = parts[2:]
        # 末尾：quota[:expires_at]；scope 内部允许含冒号（如 tasks:read,admin）
        if not rest:
            continue
        if len(rest) >= 3 and str(rest[-2]).strip().isdigit() and str(rest[-1]).strip():
            quota_text = rest[-2]
            scope_text = ":".join(rest[:-2])
            expires_text = rest[-1]
        elif str(rest[-1]).strip().isdigit() and len(rest) >= 2:
            quota_text = rest[-1]
            scope_text = ":".join(rest[:-1])
            expires_text = ""
        else:
            continue
        scopes = _expand_scopes(scope_text)
        try:
            quota = int(str(quota_text).strip())
        except ValueError:
            continue
        expires_at = None
        if expires_text.strip():
            expires_at = parse_iso(expires_text.strip())
            if expires_at is None:
                continue
        if not AGENT_ID_RE.fullmatch(agent_id) or not SHA256_RE.fullmatch(digest):
            continue
        if quota < 0:
            continue
        out.append({
            "agent_id": agent_id,
            "digest": digest,
            "scopes": scopes,
            "quota_per_min": quota,
            "expires_at": expires_at,
            "expired": expires_at is not None and expires_at <= now_ts,
        })
    return out


def _parse_authorization(header) -> str:
    text = str(header or "").strip()
    if not text:
        return ""
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    return ""


def _as_required_scopes(scopes) -> list:
    if scopes is None:
        return []
    if isinstance(scopes, str):
        return [s.strip().lower() for s in scopes.split(",") if s.strip()]
    return [str(s).strip().lower() for s in scopes if str(s).strip()]


def verify_token(header, scopes=None, *, tokens_file=None, now=None) -> dict:
    """校验 Authorization 头与所需 scope。

    返回 dict：
      ok / status / error / agent_id / scopes(list) / quota_per_min
    401：missing_token / invalid_token / token_expired；
    403：insufficient_scope。
    """
    required = _as_required_scopes(scopes)
    token = _parse_authorization(header)
    if not token:
        return {"ok": False, "status": 401, "error": "missing_token",
                "agent_id": "", "scopes": [], "quota_per_min": 0}
    tokens = load_tokens(tokens_file=tokens_file, now=now)
    if not tokens:
        return {"ok": False, "status": 401, "error": "invalid_token",
                "agent_id": "", "scopes": [], "quota_per_min": 0}
    candidate = sha256_hex(token)
    matched = None
    expired_match = False
    # 全量恒定时间比对，避免按位置短路泄漏匹配信息
    for entry in tokens:
        same = hmac.compare_digest(candidate, entry["digest"])
        if same:
            if entry["expired"]:
                expired_match = True
            elif matched is None:
                matched = entry
    if matched is None:
        return {"ok": False, "status": 401,
                "error": "token_expired" if expired_match else "invalid_token",
                "agent_id": "", "scopes": [], "quota_per_min": 0}
    have = set(matched["scopes"])
    if any(scope not in have for scope in required):
        return {"ok": False, "status": 403, "error": "insufficient_scope",
                "agent_id": matched["agent_id"], "scopes": sorted(have),
                "quota_per_min": matched["quota_per_min"]}
    return {"ok": True, "status": 200, "error": "",
            "agent_id": matched["agent_id"], "scopes": sorted(have),
            "quota_per_min": matched["quota_per_min"]}


def lookup_quota(agent_id, tokens_file=None, now=None):
    for entry in load_tokens(tokens_file=tokens_file, now=now):
        if entry["agent_id"] == agent_id:
            return entry["quota_per_min"]
    return None


# --------------------------------------------------------------------------- #
# 限流
# --------------------------------------------------------------------------- #
def rate_limit(agent_id, now=None, quota_per_min=None, *, tokens_file=None) -> dict:
    """滑动 60 秒窗口限流。

    返回 {allowed, limit, remaining, retry_after}；超限 retry_after ≥ 1 秒。
    quota_per_min 为 None 时按令牌文件里该 agent 的配额；0 表示不限流。
    """
    if quota_per_min is None:
        quota_per_min = lookup_quota(agent_id, tokens_file=tokens_file, now=now)
    if quota_per_min is None:
        quota_per_min = DEFAULT_RATE_QUOTA
    quota = int(quota_per_min)
    ts = current_time(now)
    if quota <= 0:
        return {"allowed": True, "limit": 0, "remaining": 0, "retry_after": 0}
    key = str(agent_id or "")
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.setdefault(key, [])
        cutoff = ts - 60.0
        while bucket and bucket[0] <= cutoff:
            bucket.pop(0)
        if len(bucket) >= quota:
            retry_after = max(1, int(math.ceil(60.0 - (ts - bucket[0]))))
            return {"allowed": False, "limit": quota, "remaining": 0,
                    "retry_after": retry_after}
        bucket.append(ts)
        remaining = quota - len(bucket)
    return {"allowed": True, "limit": quota, "remaining": remaining, "retry_after": 0}


def reset_rate_limits(agent_id=None) -> None:
    """测试/运维用：清空限流计数。"""
    with _RATE_LOCK:
        if agent_id is None:
            _RATE_BUCKETS.clear()
        else:
            _RATE_BUCKETS.pop(str(agent_id), None)


# --------------------------------------------------------------------------- #
# 审计（写既有 business audit JSONL，带哈希链）
# --------------------------------------------------------------------------- #
def _audit_path(audit_path=None) -> Path:
    if audit_path:
        return Path(audit_path)
    env = (os.environ.get(AUDIT_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_AUDIT_PATH


def _canonical_audit_body(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k not in ("entry_hash", "prev_hash")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _last_entry_hash(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
    except OSError:
        return ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("entry_hash"):
            return str(rec["entry_hash"])
    return ""


def audit_event(event: str, agent_id: str = "", ok: bool = True, reason: str = "",
                audit_path=None, **fields) -> dict:
    """追加一条网关审计记录（脱敏、带 prev_hash/entry_hash），返回落盘记录。

    注意：调用方不得传明文 token；即使误传，敏感键与 Bearer 头也会被脱敏。
    """
    rec = {
        "at": iso_time(),
        "kind": "agent_gateway",
        "event": str(event or "agent.event"),
        "agent_id": str(agent_id or ""),
        "ok": bool(ok),
        "reason": redact_text(str(reason or "")),
    }
    for key, value in (fields or {}).items():
        if key in ("at", "kind", "event", "agent_id", "ok", "reason", "prev_hash", "entry_hash"):
            continue
        rec[str(key)] = redact_obj(value)
    rec = redact_obj(rec)
    p = _audit_path(audit_path)
    with _AUDIT_LOCK:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            prev = _last_entry_hash(p)
            rec["prev_hash"] = prev
            rec["entry_hash"] = hashlib.sha256(
                (prev + _canonical_audit_body(rec)).encode("utf-8")
            ).hexdigest()
            with p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError:
            return rec
    return rec


def read_audit_entries(audit_path=None) -> list:
    p = _audit_path(audit_path)
    out = []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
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


# --------------------------------------------------------------------------- #
# 预约账本（T-1618）：只落本机 runtime，不写 hive / 不锁内网卡
# --------------------------------------------------------------------------- #
def reservations_path(runtime_dir=None) -> Path:
    return external_agent_dir(runtime_dir) / "reservations.json"


def _load_reservations_unlocked(runtime_dir=None) -> dict:
    data = read_json_file(reservations_path(runtime_dir), None)
    if not isinstance(data, dict) or not isinstance(data.get("reservations"), list):
        data = {"schema": RESERVATIONS_SCHEMA, "reservations": []}
    data["schema"] = RESERVATIONS_SCHEMA
    return data


def _save_reservations_unlocked(data: dict, runtime_dir=None) -> None:
    atomic_write_json(reservations_path(runtime_dir), data)


def _is_active_reservation(rec: dict, now_ts: float) -> bool:
    if not isinstance(rec, dict) or rec.get("status") != "active":
        return False
    exp = parse_iso(rec.get("expires_at"))
    return exp is not None and exp > now_ts


def _refresh_reservations_unlocked(data: dict, now_ts: float) -> bool:
    changed = False
    for rec in data.get("reservations") or []:
        if isinstance(rec, dict) and rec.get("status") == "active":
            exp = parse_iso(rec.get("expires_at"))
            if exp is None or exp <= now_ts:
                rec["status"] = "expired"
                rec["expired_at"] = iso_time(now_ts)
                changed = True
    return changed


def _resolve_reserve_ttl(ttl_seconds=None) -> int:
    if ttl_seconds is None or str(ttl_seconds).strip() == "":
        raw = (os.environ.get(RESERVE_TTL_ENV) or "").strip()
        if raw:
            try:
                ttl_seconds = int(raw)
            except ValueError:
                ttl_seconds = DEFAULT_RESERVE_TTL_S
        else:
            ttl_seconds = DEFAULT_RESERVE_TTL_S
    try:
        ttl = int(ttl_seconds)
    except (TypeError, ValueError):
        raise GatewayError(400, "bad_ttl", "ttl_seconds 必须是整数")
    if ttl < 0 or ttl > MAX_RESERVE_TTL_S:
        raise GatewayError(400, "bad_ttl", f"ttl_seconds 必须在 0..{MAX_RESERVE_TTL_S}")
    return ttl


def reserve_task(card_id, agent_id, *, ttl_seconds=None, runtime_dir=None, now=None) -> dict:
    """为卡片创建 TTL 预约；同卡已有未过期预约 → 409 already_reserved。"""
    card_id = str(card_id or "").strip()
    agent_id = str(agent_id or "").strip()
    if not AGENT_ID_RE.fullmatch(card_id):
        raise GatewayError(400, "bad_card_id", "卡号不合法")
    if not agent_id:
        raise GatewayError(401, "unauthorized", "缺少 agent 身份")
    ttl = _resolve_reserve_ttl(ttl_seconds)
    now_ts = current_time(now)
    with _FILE_LOCK:
        data = _load_reservations_unlocked(runtime_dir)
        changed = _refresh_reservations_unlocked(data, now_ts)
        for rec in data.get("reservations") or []:
            if (isinstance(rec, dict) and rec.get("card_id") == card_id
                    and _is_active_reservation(rec, now_ts)):
                if changed:
                    _save_reservations_unlocked(data, runtime_dir)
                raise GatewayError(409, "already_reserved",
                                   "该卡已有未过期的预约")
        rec = {
            "schema": RESERVATION_SCHEMA,
            "reservation_id": "rsv_" + secrets.token_hex(12),
            "card_id": card_id,
            "agent_id": agent_id,
            "created_at": iso_time(now_ts),
            "expires_at": iso_time(now_ts + ttl),
            "ttl_seconds": ttl,
            "status": "active",
        }
        data["reservations"].append(rec)
        _save_reservations_unlocked(data, runtime_dir)
    audit_event("agent.reserve", agent_id=agent_id, ok=True, card_id=card_id,
                reservation_id=rec["reservation_id"], ttl_seconds=ttl,
                expires_at=rec["expires_at"])
    return rec


def list_reservations(agent_id, *, include_expired=False, runtime_dir=None,
                      now=None) -> list:
    """只列本 agent 的预约；过期记录自动置 expired 并从默认视图隐藏。"""
    agent_id = str(agent_id or "").strip()
    now_ts = current_time(now)
    with _FILE_LOCK:
        data = _load_reservations_unlocked(runtime_dir)
        changed = _refresh_reservations_unlocked(data, now_ts)
        if changed:
            _save_reservations_unlocked(data, runtime_dir)
        rows = []
        for rec in data.get("reservations") or []:
            if not isinstance(rec, dict) or rec.get("agent_id") != agent_id:
                continue
            if not include_expired and not _is_active_reservation(rec, now_ts):
                continue
            rows.append(dict(rec))
    rows.sort(key=lambda r: str(r.get("created_at") or ""))
    return rows


def cancel_reservation(card_id, agent_id, *, reservation_id=None, runtime_dir=None,
                       now=None) -> dict:
    """取消自己对该卡的未过期预约；他人预约 403，无有效预约 404。"""
    card_id = str(card_id or "").strip()
    agent_id = str(agent_id or "").strip()
    reservation_id = str(reservation_id or "").strip()
    if not AGENT_ID_RE.fullmatch(card_id):
        raise GatewayError(400, "bad_card_id", "卡号不合法")
    now_ts = current_time(now)
    with _FILE_LOCK:
        data = _load_reservations_unlocked(runtime_dir)
        changed = _refresh_reservations_unlocked(data, now_ts)
        target = None
        for rec in data.get("reservations") or []:
            if not isinstance(rec, dict) or rec.get("card_id") != card_id:
                continue
            if not _is_active_reservation(rec, now_ts):
                continue
            if reservation_id and rec.get("reservation_id") != reservation_id:
                continue
            target = rec
            break
        if target is None:
            if changed:
                _save_reservations_unlocked(data, runtime_dir)
            raise GatewayError(404, "reservation_not_found", "没有可取消的有效预约")
        if target.get("agent_id") != agent_id:
            if changed:
                _save_reservations_unlocked(data, runtime_dir)
            raise GatewayError(403, "forbidden", "不能取消其他 agent 的预约")
        target["status"] = "cancelled"
        target["cancelled_at"] = iso_time(now_ts)
        _save_reservations_unlocked(data, runtime_dir)
        out = dict(target)
    audit_event("agent.reserve.cancel", agent_id=agent_id, ok=True, card_id=card_id,
                reservation_id=out.get("reservation_id"))
    return out


# --------------------------------------------------------------------------- #
# 任务投影（外部安全字段）
# --------------------------------------------------------------------------- #
def project_task(card: dict) -> dict:
    """把内部任务卡投影成外部安全字段（白名单，不含 owner/agent/lease 等）。"""
    card = card or {}
    state = str(card.get("state") or "").strip().lower()
    title = str(card.get("title") or "")
    paths = card.get("paths") if isinstance(card.get("paths"), list) else []
    verify = card.get("verify") if isinstance(card.get("verify"), list) else []
    needs = card.get("needs") if isinstance(card.get("needs"), list) else []
    return {
        "id": str(card.get("id") or ""),
        "title": title,
        "series": str(card.get("series") or ""),
        "business_outcome": str(card.get("business_outcome") or ""),
        "paths": [str(p) for p in paths],
        "verify": [v if isinstance(v, (str, dict)) else str(v) for v in verify],
        "needs": [str(n) for n in needs],
        "complexity": str(card.get("complexity") or ""),
        "state_label": _STATE_LABELS.get(state, state or "unknown"),
        "allowed_to_submit": state == "ready",
    }


def _cards_list(cards) -> list:
    if cards is None:
        return []
    if isinstance(cards, dict):
        return list(cards.values())
    return list(cards)


def list_tasks(cards, *, state="ready", series="", limit=20, offset=0) -> dict:
    """外部任务发现：state 仅 ready|all；白名单字段；分页边界校验。"""
    state = str(state or "ready").strip().lower()
    if state not in ("ready", "all"):
        raise GatewayError(400, "bad_state", "state 只接受 ready 或 all")
    try:
        limit_val = int(limit)
        offset_val = int(offset)
    except (TypeError, ValueError):
        raise GatewayError(400, "bad_pagination", "limit/offset 必须是整数")
    if limit_val < 1 or limit_val > 100:
        raise GatewayError(400, "bad_pagination", "limit 必须在 1..100")
    if offset_val < 0:
        raise GatewayError(400, "bad_pagination", "offset 必须 ≥ 0")
    series = str(series or "").strip()
    rows = []
    for card in _cards_list(cards):
        if not isinstance(card, dict):
            continue
        cstate = str(card.get("state") or "").strip().lower()
        if state == "ready" and cstate != "ready":
            continue
        if series and str(card.get("series") or "") != series:
            continue
        rows.append(project_task(card))
    rows.sort(key=lambda t: t["id"])
    total = len(rows)
    page = rows[offset_val:offset_val + limit_val]
    return {
        "schema": TASKS_SCHEMA,
        "state": state,
        "series": series,
        "total": total,
        "count": len(page),
        "limit": limit_val,
        "offset": offset_val,
        "tasks": page,
    }


def get_task(cards, card_id, *, allow_all=False) -> dict:
    """按 id 取单张外部安全任务；默认只暴露 ready 卡，不存在/不可见 → 404。"""
    card_id = str(card_id or "").strip()
    if not AGENT_ID_RE.fullmatch(card_id):
        raise GatewayError(404, "not_found", "任务不存在")
    for card in _cards_list(cards):
        if not isinstance(card, dict):
            continue
        if str(card.get("id") or "") != card_id:
            continue
        cstate = str(card.get("state") or "").strip().lower()
        if not allow_all and cstate != "ready":
            break
        return {"schema": TASK_SCHEMA, "task": project_task(card)}
    raise GatewayError(404, "not_found", "任务不存在")


__all__ = [
    "TOKENS_FILE_ENV", "RUNTIME_DIR_ENV", "AUDIT_ENV", "NOW_ENV",
    "AGENT_SCOPES", "ADMIN_SCOPES", "TASKS_SCHEMA", "TASK_SCHEMA",
    "GatewayError", "error_payload", "current_time", "parse_iso", "iso_time",
    "sha256_hex", "runtime_root", "external_agent_dir", "external_inbox_dir",
    "read_json_file", "atomic_write_json", "redact_text", "redact_obj",
    "load_tokens", "verify_token", "lookup_quota", "rate_limit",
    "reset_rate_limits", "audit_event", "read_audit_entries", "project_task",
    "list_tasks", "get_task",
    "RESERVATIONS_SCHEMA", "RESERVATION_SCHEMA", "RESERVE_TTL_ENV",
    "reservations_path", "reserve_task", "list_reservations", "cancel_reservation",
]
