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

import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import stat
import threading
import time
import zipfile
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
SUBMISSION_SCHEMA = "hiveteam.agent.submission/v1"
SUBMISSIONS_SCHEMA = "hiveteam.agent.submissions/v1"
MAX_SUBMIT_BYTES_ENV = "HIVE_AGENT_MAX_SUBMIT_BYTES"
DEFAULT_MAX_SUBMIT_BYTES = 5 * 1024 * 1024
MAX_ZIP_ENTRIES_ENV = "HIVE_AGENT_MAX_ZIP_ENTRIES"
DEFAULT_MAX_ZIP_ENTRIES = 1000
MAX_ZIP_UNCOMPRESSED_ENV = "HIVE_AGENT_MAX_ZIP_UNCOMPRESSED_BYTES"
DEFAULT_MAX_ZIP_UNCOMPRESSED = 50 * 1024 * 1024
SUBMISSION_ID_RE = re.compile(r"^sub_[A-Za-z0-9]{8,64}$")
STATUS_SCHEMA = "hiveteam.agent.status/v1"
ADMIN_STATUS_SCHEMA = "hiveteam.agent.admin.status/v1"
ARTIFACT_SCHEMA = "hiveteam.agent.artifact/v1"
ARTIFACTS_SCHEMA = "hiveteam.agent.artifacts/v1"
ARTIFACT_KINDS = ("dataset", "model")
ARTIFACT_BACKENDS = ("openi",)
MAX_ARTIFACT_SIZE = 50 * 1024 * 1024 * 1024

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
_RATE_LIMITED: dict = {}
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
_SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|password|passwd|authorization|cookie|api[_-]?key|access[_-]?key|credential)")
_SECRET_VALUE_RE = re.compile(
    r"(?i)(token|secret|password|passwd|authorization|api[_-]?key|access[_-]?key|credential)"
    r"\s*[=:]\s*\S+")
# T-1630：错误响应/审计不得回显本机绝对路径（API 路径如 /api/agent/tasks 不受影响）。
_FILE_URL_RE = re.compile(r"(?i)file://[^\s\"'<>|,;)]+")
_ABS_PATH_RE = re.compile(
    r"""(?ix)
    (?<![\w:/])
    (?:
      /(?:Users|home|root|tmp|var|etc|opt|private|mnt|Volumes|srv|proc|sys|dev|run|data|workspace)
        (?:/[^\s"'<>|,;)]*)?
      | [A-Za-z]:[\\/][^\s"'<>|,;)]*
      | \\\\[^\s"'<>|,;)]+
    )
    """
)
_REDACT_KEYS = {
    "authorization", "token", "access_token", "refresh_token", "secret",
    "password", "passwd", "cookie", "set-cookie", "x-hive-token",
    "api_key", "apikey", "access_key", "credential", "credentials",
}


def _redact_assignment(match) -> str:
    text = match.group(0)
    if "=" in text:
        return text.split("=", 1)[0] + "=***"
    return text.split(":", 1)[0] + ":***"


def redact_text(text: str) -> str:
    """把文本里的 Bearer 头 / token=xxx / 绝对路径替换成 ***，避免回显凭据与内网路径。"""
    if not isinstance(text, str):
        text = str(text)
    text = _BEARER_RE.sub(r"\1***", text)
    text = _SECRET_VALUE_RE.sub(_redact_assignment, text)
    text = _FILE_URL_RE.sub("***", text)
    text = _ABS_PATH_RE.sub("***", text)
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
            _RATE_LIMITED[key] = _RATE_LIMITED.get(key, 0) + 1
            retry_after = max(1, int(math.ceil(60.0 - (ts - bucket[0]))))
            return {"allowed": False, "limit": quota, "remaining": 0,
                    "retry_after": retry_after}
        bucket.append(ts)
        remaining = quota - len(bucket)
    return {"allowed": True, "limit": quota, "remaining": remaining, "retry_after": 0}


def rate_limit_usage(agent_id, now=None, quota_per_min=None, *,
                     tokens_file=None) -> dict:
    """只读查看当前 60 秒窗口已用/剩余与累计限流次数（不消耗额度）。"""
    if quota_per_min is None:
        quota_per_min = lookup_quota(agent_id, tokens_file=tokens_file, now=now)
    if quota_per_min is None:
        quota_per_min = DEFAULT_RATE_QUOTA
    try:
        quota = max(0, int(quota_per_min))
    except (TypeError, ValueError):
        quota = 0
    ts = current_time(now)
    key = str(agent_id or "")
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.setdefault(key, [])
        cutoff = ts - 60.0
        while bucket and bucket[0] <= cutoff:
            bucket.pop(0)
        used = len(bucket)
        limited = int(_RATE_LIMITED.get(key, 0))
    if quota <= 0:
        remaining = 0
    else:
        remaining = max(0, quota - used)
    return {
        "window_seconds": 60,
        "limit": quota,
        "used": used,
        "remaining": remaining,
        "rate_limited_count": limited,
    }


def reset_rate_limits(agent_id=None) -> None:
    """测试/运维用：清空限流计数（含限流命中次数）。"""
    with _RATE_LOCK:
        if agent_id is None:
            _RATE_BUCKETS.clear()
            _RATE_LIMITED.clear()
        else:
            _RATE_BUCKETS.pop(str(agent_id), None)
            _RATE_LIMITED.pop(str(agent_id), None)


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
# 提交包（T-1619）：上传 zip/git bundle/patch，落本机 runtime/external_inbox
# --------------------------------------------------------------------------- #
def max_submit_bytes() -> int:
    raw = (os.environ.get(MAX_SUBMIT_BYTES_ENV) or "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_SUBMIT_BYTES


def max_zip_entries() -> int:
    raw = (os.environ.get(MAX_ZIP_ENTRIES_ENV) or "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_ZIP_ENTRIES


def max_zip_uncompressed_bytes() -> int:
    raw = (os.environ.get(MAX_ZIP_UNCOMPRESSED_ENV) or "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_ZIP_UNCOMPRESSED


def validate_sha256(value, field: str = "sha256") -> str:
    """规范化并校验 64 位十六进制 sha256；非法 → 400 bad_sha256。"""
    text = str(value or "").strip()
    if text.lower().startswith("sha256:"):
        text = text[len("sha256:"):]
    text = text.lower()
    if not SHA256_RE.fullmatch(text):
        raise GatewayError(400, "bad_sha256", f"{field} 必须是 64 位十六进制")
    return text


def submission_paths(submission_id, runtime_dir=None):
    sid = str(submission_id or "")
    if not SUBMISSION_ID_RE.fullmatch(sid):
        raise GatewayError(404, "not_found", "提交不存在")
    base = external_inbox_dir(runtime_dir)
    return base / (sid + ".zip"), base / (sid + ".json")


def load_submission_meta(submission_id, runtime_dir=None):
    try:
        _zip_path, meta_path = submission_paths(submission_id, runtime_dir)
    except GatewayError:
        return None
    data = read_json_file(meta_path, None)
    if not isinstance(data, dict):
        return None
    if data.get("schema") != SUBMISSION_SCHEMA:
        return None
    if str(data.get("submission_id") or "") != str(submission_id or ""):
        return None
    return data


def list_submission_metas(runtime_dir=None, *, status=None) -> list:
    """列出收件箱内全部提交元数据（内部审核/CLI 用；外网查询需自行按 agent 过滤）。"""
    inbox = external_inbox_dir(runtime_dir)
    rows = []
    try:
        files = sorted(inbox.glob("*.json"))
    except OSError:
        return []
    for fp in files:
        data = read_json_file(fp, None)
        if not isinstance(data, dict) or data.get("schema") != SUBMISSION_SCHEMA:
            continue
        if status and str(data.get("status") or "") != str(status):
            continue
        rows.append(data)
    rows.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("submission_id") or "")))
    return rows


def _zip_name_unsafe(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    norm = name.replace("\\", "/")
    if norm.startswith("/"):
        return True
    if re.match(r"^[A-Za-z]:", norm):
        return True
    parts = norm.split("/")
    return any(part == ".." for part in parts)


def validate_zip_bytes(data: bytes, *, max_bytes=None) -> dict:
    """校验提交 zip 的安全基线：非空、无路径穿越/符号链接、解压前大小与条目数限制。"""
    limit = int(max_bytes) if max_bytes is not None else max_submit_bytes()
    if not data:
        raise GatewayError(400, "empty_submission", "提交包为空")
    if len(data) > limit:
        raise GatewayError(413, "body_too_large", f"提交包超过上限 {limit} 字节")
    bio = io.BytesIO(data)
    if not zipfile.is_zipfile(bio):
        raise GatewayError(400, "bad_archive", "提交包必须是 zip（可内含 git bundle 或 unified patch）")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, ValueError):
        raise GatewayError(400, "bad_archive", "zip 无法解析")
    types = set()
    total = 0
    with zf:
        infos = zf.infolist()
        if not infos:
            raise GatewayError(400, "empty_archive", "zip 是空包")
        if len(infos) > max_zip_entries():
            raise GatewayError(400, "zip_bomb", "zip 条目数超过上限")
        has_file = False
        max_unc = max_zip_uncompressed_bytes()
        for info in infos:
            if _zip_name_unsafe(info.filename):
                raise GatewayError(400, "path_traversal", "zip 内存在路径穿越或绝对路径")
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise GatewayError(400, "symlink_not_allowed", "zip 内不允许符号链接")
            if info.flag_bits & 0x1:
                raise GatewayError(400, "encrypted_zip", "不支持加密 zip")
            size = int(info.file_size or 0)
            if size < 0 or size > max_unc:
                raise GatewayError(400, "zip_bomb", "zip 单条目解压大小超过上限")
            total += size
            if total > max_unc:
                raise GatewayError(400, "zip_bomb", "zip 解压总大小超过上限")
            if not info.is_dir():
                has_file = True
                lower = info.filename.lower()
                if lower.endswith(".bundle"):
                    types.add("git_bundle")
                elif lower.endswith(".patch") or lower.endswith(".diff"):
                    types.add("patch")
        if not has_file:
            raise GatewayError(400, "empty_archive", "zip 内没有文件")
        try:
            bad = zf.testzip()
        except (zipfile.BadZipFile, OSError, ValueError, RuntimeError):
            raise GatewayError(400, "bad_archive", "zip 损坏")
        if bad is not None:
            raise GatewayError(400, "bad_archive", "zip CRC 校验失败")
    if "git_bundle" in types:
        bundle_type = "git_bundle"
    elif "patch" in types:
        bundle_type = "patch"
    else:
        bundle_type = "zip"
    return {"bundle_type": bundle_type, "entries": len(infos), "uncompressed_size": total}


def check_submission_card(cards, card_id, agent_id, *, runtime_dir=None, now=None):
    """提交前置校验：卡存在(404)、ready(409)、有本 agent 未过期预约(409)。"""
    card_id = str(card_id or "").strip()
    card = cards.get(card_id) if isinstance(cards, dict) else None
    if not isinstance(card, dict):
        raise GatewayError(404, "not_found", "任务不存在")
    state = str(card.get("state") or "").strip().lower()
    if state != "ready":
        raise GatewayError(409, "card_not_available", "任务当前不可提交")
    now_ts = current_time(now)
    with _FILE_LOCK:
        data = _load_reservations_unlocked(runtime_dir)
        changed = _refresh_reservations_unlocked(data, now_ts)
        if changed:
            _save_reservations_unlocked(data, runtime_dir)
        active = [rec for rec in (data.get("reservations") or [])
                  if isinstance(rec, dict) and rec.get("card_id") == card_id
                  and _is_active_reservation(rec, now_ts)]
    if not active:
        raise GatewayError(409, "reservation_required", "提交前需先预约该任务")
    mine = [rec for rec in active if rec.get("agent_id") == str(agent_id or "")]
    if not mine:
        raise GatewayError(409, "reserved_by_other", "任务已被其他 agent 预约")
    return card


def create_submission(cards, card_id, agent_id, base, sha256_value, message, data,
                      *, runtime_dir=None, now=None, max_bytes=None):
    """校验并保存提交包；同 agent+card+sha256+base 重复提交幂等返回旧记录。

    返回 (metadata, replayed: bool)。
    """
    card_id = str(card_id or "").strip()
    agent_id = str(agent_id or "").strip()
    base = str(base or "").strip()
    message = str(message or "").strip()
    if not AGENT_ID_RE.fullmatch(card_id):
        raise GatewayError(400, "bad_card_id", "卡号不合法")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", base) or ".." in base:
        raise GatewayError(400, "bad_base", "base 不合法")
    if not message or len(message) > 1000:
        raise GatewayError(400, "bad_message", "message 长度必须在 1..1000")
    sha = validate_sha256(sha256_value, "X-Hive-Sha256")
    limit = int(max_bytes) if max_bytes is not None else max_submit_bytes()
    if not data:
        raise GatewayError(400, "empty_submission", "提交包为空")
    if len(data) > limit:
        raise GatewayError(413, "body_too_large", f"提交包超过上限 {limit} 字节")
    actual = sha256_hex(data)
    if not hmac.compare_digest(actual, sha):
        raise GatewayError(400, "sha_mismatch", "X-Hive-Sha256 与提交包内容不一致")
    info = validate_zip_bytes(data, max_bytes=limit)
    now_ts = current_time(now)
    with _FILE_LOCK:
        for old in list_submission_metas(runtime_dir):
            if (str(old.get("agent_id") or "") == agent_id
                    and str(old.get("card_id") or "") == card_id
                    and str(old.get("sha256") or "") == sha
                    and str(old.get("base") or "") == base):
                return dict(old), True
        check_submission_card(cards, card_id, agent_id, runtime_dir=runtime_dir, now=now_ts)
        sid = "sub_" + secrets.token_hex(12)
        zip_path, meta_path = submission_paths(sid, runtime_dir)
        meta = {
            "schema": SUBMISSION_SCHEMA,
            "submission_id": sid,
            "card_id": card_id,
            "agent_id": agent_id,
            "base": base,
            "sha256": sha,
            "size": len(data),
            "message": message,
            "bundle_type": info["bundle_type"],
            "status": "pending_review",
            "created_at": iso_time(now_ts),
            "review_by": "",
            "review_at": "",
            "review_note": "",
        }
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = zip_path.with_name(zip_path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp_zip.write_bytes(data)
        os.replace(tmp_zip, zip_path)
        try:
            atomic_write_json(meta_path, meta)
        except OSError:
            try:
                zip_path.unlink()
            except OSError:
                pass
            raise GatewayError(500, "storage_error", "提交包落盘失败")
    audit_event("agent.submission.create", agent_id=agent_id, ok=True, card_id=card_id,
                submission_id=sid, sha256=sha, size=len(data), base=base,
                bundle_type=meta["bundle_type"])
    return meta, False


# --------------------------------------------------------------------------- #
# 提交查询与取消（T-1620）
# --------------------------------------------------------------------------- #
SUBMISSION_STATUSES = ("pending_review", "accepted", "rejected", "cancelled")


def submission_public_view(meta: dict) -> dict:
    """外网查询返回字段白名单（不含内部审核人/落盘路径）。"""
    meta = meta or {}
    return {
        "submission_id": str(meta.get("submission_id") or ""),
        "card_id": str(meta.get("card_id") or ""),
        "status": str(meta.get("status") or ""),
        "created_at": str(meta.get("created_at") or ""),
        "sha256": str(meta.get("sha256") or ""),
        "size": int(meta.get("size") or 0),
        "message": str(meta.get("message") or ""),
        "review_note": str(meta.get("review_note") or ""),
        "base": str(meta.get("base") or ""),
        "bundle_type": str(meta.get("bundle_type") or ""),
    }


def query_submissions(agent_id, *, card="", status="", limit=50, runtime_dir=None) -> list:
    """只查询本 agent 的提交；支持 card/status 过滤与 limit 上限 200。"""
    agent_id = str(agent_id or "").strip()
    card = str(card or "").strip()
    status = str(status or "").strip()
    if status and status not in SUBMISSION_STATUSES:
        raise GatewayError(400, "bad_status", "未知提交状态")
    try:
        limit_val = int(limit)
    except (TypeError, ValueError):
        raise GatewayError(400, "bad_limit", "limit 必须是整数")
    if limit_val < 1 or limit_val > 200:
        raise GatewayError(400, "bad_limit", "limit 必须在 1..200")
    rows = []
    for meta in list_submission_metas(runtime_dir):
        if str(meta.get("agent_id") or "") != agent_id:
            continue
        if card and str(meta.get("card_id") or "") != card:
            continue
        if status and str(meta.get("status") or "") != status:
            continue
        rows.append(meta)
    rows.sort(key=lambda r: (str(r.get("created_at") or ""),
                             str(r.get("submission_id") or "")), reverse=True)
    return [submission_public_view(m) for m in rows[:limit_val]]


def get_submission_for_agent(submission_id, agent_id, *, runtime_dir=None) -> dict:
    """取本 agent 的单条提交；跨 agent / 不存在统一 404（不泄漏存在性）。"""
    meta = load_submission_meta(submission_id, runtime_dir)
    if not meta or str(meta.get("agent_id") or "") != str(agent_id or ""):
        raise GatewayError(404, "not_found", "提交不存在")
    return meta


def cancel_submission(submission_id, agent_id, *, runtime_dir=None, now=None) -> dict:
    """仅 pending_review 可取消为 cancelled；终态 409；跨 agent 404。"""
    with _FILE_LOCK:
        meta = get_submission_for_agent(submission_id, agent_id, runtime_dir=runtime_dir)
        if str(meta.get("status") or "") != "pending_review":
            raise GatewayError(409, "not_cancellable", "只有 pending_review 的提交可以取消")
        meta["status"] = "cancelled"
        meta["cancelled_at"] = iso_time(current_time(now))
        _zip_path, meta_path = submission_paths(submission_id, runtime_dir)
        atomic_write_json(meta_path, meta)
        out = dict(meta)
    audit_event("agent.submission.cancel", agent_id=agent_id, ok=True,
                card_id=out.get("card_id"), submission_id=out.get("submission_id"))
    return out


# --------------------------------------------------------------------------- #
# 制品元数据账本（T-1621）：只收元数据，不收二进制/base64，不落敏感字段
# --------------------------------------------------------------------------- #
_ARTIFACT_FORBIDDEN_KEYS = {
    "token", "access_token", "refresh_token", "secret", "password", "passwd",
    "authorization", "cookie", "api_key", "apikey", "access_key", "private_key",
    "credential", "credentials",
}
_ARTIFACT_BINARY_KEYS = {
    "content", "data", "base64", "content_base64", "zip_base64", "blob",
    "binary", "bytes", "file", "file_content",
}
_SENSITIVE_TEXT_RE = re.compile(
    r"(?i)(bearer\s+\S+|(?:token|secret|password|passwd|authorization|api[_-]?key|access[_-]?key|credential)"
    r"\s*[=:]\s*\S+)"
)
_ARTIFACT_ALLOWED_KEYS = ("card_id", "kind", "backend", "name", "remote_ref",
                          "sha256", "size", "note")


def artifacts_path(runtime_dir=None) -> Path:
    return external_agent_dir(runtime_dir) / "artifacts.json"


def _load_artifacts_unlocked(runtime_dir=None) -> dict:
    data = read_json_file(artifacts_path(runtime_dir), None)
    if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
        data = {"schema": ARTIFACTS_SCHEMA, "artifacts": []}
    data["schema"] = ARTIFACTS_SCHEMA
    return data


def _save_artifacts_unlocked(data: dict, runtime_dir=None) -> None:
    atomic_write_json(artifacts_path(runtime_dir), data)


def _check_artifact_text(value, field, *, max_len=2000, required=True):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise GatewayError(400, "bad_" + field, f"{field} 必须是字符串")
    text = value.strip()
    if required and not text:
        raise GatewayError(400, "bad_" + field, f"{field} 不能为空")
    if len(text) > max_len:
        raise GatewayError(400, "bad_" + field, f"{field} 超过长度上限")
    if any(ord(ch) < 32 and ch not in ("\t",) for ch in text):
        raise GatewayError(400, "bad_" + field, f"{field} 含非法控制字符")
    if _SENSITIVE_TEXT_RE.search(text):
        raise GatewayError(400, "sensitive_content", f"{field} 含凭据样式文本")
    return text


def _remote_ref_local_unsafe(ref: str) -> bool:
    low = ref.strip().lower()
    if not low:
        return True
    if low.startswith(("/", "~/", "~\\", "file:", "smb:", "\\")):
        return True
    if re.match(r"^[a-z]:[\\/]", low):
        return True
    if ".." in ref:
        return True
    if "://" in low:
        scheme = low.split("://", 1)[0]
        if scheme not in ("https", "http", "openi", "s3", "hf", "huggingface", "git", "ssh"):
            return True
    return False


def validate_artifact_payload(payload: dict) -> dict:
    """校验制品元数据：白名单字段、kind/backend、sha256、size、remote_ref、脱敏。"""
    if not isinstance(payload, dict):
        raise GatewayError(400, "bad_json", "body 必须是 JSON 对象")
    for key, value in payload.items():
        low = str(key).strip().lower()
        if low in _ARTIFACT_BINARY_KEYS or isinstance(value, (bytes, bytearray)):
            raise GatewayError(400, "binary_not_allowed", "只接收元数据，不接收 base64/二进制")
        if low in _ARTIFACT_FORBIDDEN_KEYS or _SECRET_KEY_RE.search(str(key)):
            raise GatewayError(400, "forbidden_field", "请求包含敏感字段")
    unknown = [k for k in payload if k not in _ARTIFACT_ALLOWED_KEYS]
    if unknown:
        raise GatewayError(400, "unknown_field", "不支持字段: " + ",".join(sorted(map(str, unknown))))
    card_id = _check_artifact_text(payload.get("card_id"), "card_id", max_len=64)
    if not AGENT_ID_RE.fullmatch(card_id):
        raise GatewayError(400, "bad_card_id", "card_id 不合法")
    kind = _check_artifact_text(payload.get("kind"), "kind", max_len=16).lower()
    if kind not in ARTIFACT_KINDS:
        raise GatewayError(400, "bad_kind", "kind 只接受 dataset/model")
    backend = _check_artifact_text(payload.get("backend"), "backend", max_len=32).lower()
    if backend not in ARTIFACT_BACKENDS:
        raise GatewayError(400, "bad_backend", "backend 只接受 openi")
    name = _check_artifact_text(payload.get("name"), "name", max_len=200)
    remote_ref = _check_artifact_text(payload.get("remote_ref"), "remote_ref", max_len=512)
    if _remote_ref_local_unsafe(remote_ref):
        raise GatewayError(400, "bad_remote_ref", "remote_ref 不能是本地路径或含 ..")
    sha = validate_sha256(payload.get("sha256"), "sha256")
    raw_size = payload.get("size")
    if isinstance(raw_size, bool):
        raise GatewayError(400, "bad_size", "size 必须是整数")
    try:
        if isinstance(raw_size, str):
            if not raw_size.strip().isdigit():
                raise ValueError
            size = int(raw_size.strip())
        elif isinstance(raw_size, int):
            size = raw_size
        else:
            raise ValueError
    except (TypeError, ValueError):
        raise GatewayError(400, "bad_size", "size 必须是整数")
    if size < 1:
        raise GatewayError(400, "bad_size", "size 必须 ≥ 1")
    if size > MAX_ARTIFACT_SIZE:
        raise GatewayError(400, "size_too_large", "size 超过上限")
    note = _check_artifact_text(payload.get("note", ""), "note", max_len=500, required=False)
    return {
        "card_id": card_id, "kind": kind, "backend": backend, "name": name,
        "remote_ref": remote_ref, "sha256": sha, "size": size, "note": note,
    }


def create_artifact(cards, payload, agent_id, *, runtime_dir=None, now=None) -> dict:
    """校验并追加制品元数据；卡必须存在（任意状态，不要求 ready）。"""
    clean = validate_artifact_payload(payload)
    if not isinstance(cards, dict) or not isinstance(cards.get(clean["card_id"]), dict):
        raise GatewayError(404, "not_found", "任务不存在")
    now_ts = current_time(now)
    rec = {
        "schema": ARTIFACT_SCHEMA,
        "artifact_id": "art_" + secrets.token_hex(12),
        "card_id": clean["card_id"],
        "agent_id": str(agent_id or ""),
        "kind": clean["kind"],
        "backend": clean["backend"],
        "name": clean["name"],
        "remote_ref": clean["remote_ref"],
        "sha256": clean["sha256"],
        "size": clean["size"],
        "note": clean["note"],
        "created_at": iso_time(now_ts),
    }
    with _FILE_LOCK:
        data = _load_artifacts_unlocked(runtime_dir)
        data["artifacts"].append(rec)
        _save_artifacts_unlocked(data, runtime_dir)
    audit_event("agent.artifact.create", agent_id=rec["agent_id"], ok=True,
                card_id=rec["card_id"], artifact_id=rec["artifact_id"],
                kind=rec["kind"], backend=rec["backend"], sha256=rec["sha256"],
                size=rec["size"])
    return dict(rec)


def list_artifacts(agent_id, *, card="", runtime_dir=None) -> list:
    agent_id = str(agent_id or "").strip()
    card = str(card or "").strip()
    with _FILE_LOCK:
        data = _load_artifacts_unlocked(runtime_dir)
        rows = [dict(r) for r in data.get("artifacts") or []
                if isinstance(r, dict) and r.get("agent_id") == agent_id
                and (not card or r.get("card_id") == card)]
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows


# --------------------------------------------------------------------------- #
# 管理审核（T-1622）：admin scope 专用
# --------------------------------------------------------------------------- #
def admin_list_submissions(*, status="", runtime_dir=None) -> list:
    status = str(status or "").strip()
    if status and status not in SUBMISSION_STATUSES:
        raise GatewayError(400, "bad_status", "未知提交状态")
    rows = list_submission_metas(runtime_dir, status=status or None)
    rows.sort(key=lambda r: (str(r.get("created_at") or ""),
                             str(r.get("submission_id") or "")), reverse=True)
    return [dict(r) for r in rows]


def review_submission(submission_id, action, admin_id, note="", *, runtime_dir=None,
                      now=None) -> dict:
    """admin 审核：仅 pending_review → accepted/rejected；终态/重复 409。"""
    action = str(action or "").strip().lower()
    if action not in ("accept", "reject"):
        raise GatewayError(400, "bad_action", "action 必须是 accept 或 reject")
    note = "" if note is None else str(note)
    if len(note) > 1000:
        raise GatewayError(400, "bad_note", "note 超过 1000 字")
    new_status = "accepted" if action == "accept" else "rejected"
    with _FILE_LOCK:
        meta = load_submission_meta(submission_id, runtime_dir)
        if not meta:
            raise GatewayError(404, "not_found", "提交不存在")
        if str(meta.get("status") or "") != "pending_review":
            raise GatewayError(409, "not_pending",
                               "只有 pending_review 的提交可以审核")
        meta["status"] = new_status
        meta["review_by"] = str(admin_id or "")
        meta["review_at"] = iso_time(current_time(now))
        meta["review_note"] = note
        _zip_path, meta_path = submission_paths(submission_id, runtime_dir)
        atomic_write_json(meta_path, meta)
        out = dict(meta)
    audit_event("agent.submission." + action, agent_id=str(admin_id or ""), ok=True,
                card_id=out.get("card_id"), submission_id=submission_id,
                target_agent=out.get("agent_id"), note=note)
    return out


def admin_download_submission(submission_id, runtime_dir=None):
    """admin 下载提交 zip；元数据/文件缺失 404，sha 不一致 500。返回 (meta, bytes)。"""
    with _FILE_LOCK:
        meta = load_submission_meta(submission_id, runtime_dir)
        if not meta:
            raise GatewayError(404, "not_found", "提交不存在")
        zip_path, _meta_path = submission_paths(submission_id, runtime_dir)
        try:
            data = zip_path.read_bytes()
        except OSError:
            raise GatewayError(404, "not_found", "提交包文件不存在")
    expected_sha = str(meta.get("sha256") or "")
    if not hmac.compare_digest(sha256_hex(data), expected_sha):
        raise GatewayError(500, "integrity_error", "提交包 sha256 与元数据不一致")
    if int(meta.get("size") or -1) != len(data):
        raise GatewayError(500, "integrity_error", "提交包大小与元数据不一致")
    return dict(meta), data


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


# --------------------------------------------------------------------------- #
# Agent 状态与配额视图（T-1645）
# --------------------------------------------------------------------------- #
def _submission_counts(agent_id, runtime_dir=None) -> dict:
    by_status = {s: 0 for s in SUBMISSION_STATUSES}
    total = 0
    for meta in list_submission_metas(runtime_dir):
        if str(meta.get("agent_id") or "") != str(agent_id or ""):
            continue
        total += 1
        st = str(meta.get("status") or "unknown")
        by_status[st] = by_status.get(st, 0) + 1
    return {"total": total, "by_status": by_status}


def _reservation_counts(agent_id, runtime_dir=None, now=None) -> dict:
    rows = list_reservations(agent_id, include_expired=True,
                             runtime_dir=runtime_dir, now=now)
    active = sum(1 for r in rows if str(r.get("status") or "") == "active")
    return {"active": active, "total": len(rows)}


def agent_status(agent_id, scopes, quota_per_min, *, runtime_dir=None,
                 now=None) -> dict:
    """GET /api/agent/status 载荷：本 token agent 的配额/窗口/提交/预约计数。"""
    ts = current_time(now)
    try:
        quota = max(0, int(quota_per_min or 0))
    except (TypeError, ValueError):
        quota = 0
    window = rate_limit_usage(agent_id, now=ts, quota_per_min=quota)
    return {
        "schema": STATUS_SCHEMA,
        "agent_id": str(agent_id or ""),
        "scopes": sorted({str(x) for x in (scopes or [])}),
        "quota_per_min": quota,
        "window": window,
        "rate_limited_count": window["rate_limited_count"],
        "submissions": _submission_counts(agent_id, runtime_dir),
        "reservations": _reservation_counts(agent_id, runtime_dir, ts),
        "generated_at": iso_time(ts),
    }


def admin_agent_status(*, runtime_dir=None, now=None, tokens_file=None) -> dict:
    """GET /api/agent/admin/status 载荷：汇总各 agent 用量与限流次数（不含哈希）。"""
    ts = current_time(now)
    entries = load_tokens(tokens_file=tokens_file, now=ts)
    seen = {}
    for entry in entries:
        aid = str(entry.get("agent_id") or "")
        if aid and aid not in seen:
            seen[aid] = entry
    rows = []
    for aid in sorted(seen):
        entry = seen[aid]
        quota = int(entry.get("quota_per_min") or 0)
        window = rate_limit_usage(aid, now=ts, quota_per_min=quota)
        subs = _submission_counts(aid, runtime_dir)
        res = _reservation_counts(aid, runtime_dir, ts)
        rows.append({
            "agent_id": aid,
            "scopes": sorted(entry.get("scopes") or []),
            "quota_per_min": quota,
            "expired": bool(entry.get("expired")),
            "window": window,
            "rate_limited_count": window["rate_limited_count"],
            "submissions": subs,
            "reservations": res,
        })
    totals = {
        "agents": len(rows),
        "submissions": sum(r["submissions"]["total"] for r in rows),
        "active_reservations": sum(r["reservations"]["active"] for r in rows),
        "rate_limited": sum(r["rate_limited_count"] for r in rows),
    }
    return {
        "schema": ADMIN_STATUS_SCHEMA,
        "generated_at": iso_time(ts),
        "count": len(rows),
        "agents": rows,
        "totals": totals,
    }


__all__ = [
    "STATUS_SCHEMA", "ADMIN_STATUS_SCHEMA",
    "TOKENS_FILE_ENV", "RUNTIME_DIR_ENV", "AUDIT_ENV", "NOW_ENV",
    "AGENT_SCOPES", "ADMIN_SCOPES", "TASKS_SCHEMA", "TASK_SCHEMA",
    "GatewayError", "error_payload", "current_time", "parse_iso", "iso_time",
    "sha256_hex", "runtime_root", "external_agent_dir", "external_inbox_dir",
    "read_json_file", "atomic_write_json", "redact_text", "redact_obj",
    "load_tokens", "verify_token", "lookup_quota", "rate_limit",
    "rate_limit_usage", "reset_rate_limits", "agent_status", "admin_agent_status",
    "audit_event", "read_audit_entries", "project_task",
    "list_tasks", "get_task",
    "RESERVATIONS_SCHEMA", "RESERVATION_SCHEMA", "RESERVE_TTL_ENV",
    "reservations_path", "reserve_task", "list_reservations", "cancel_reservation",
    "SUBMISSION_SCHEMA", "SUBMISSIONS_SCHEMA", "MAX_SUBMIT_BYTES_ENV",
    "max_submit_bytes", "validate_sha256", "submission_paths",
    "load_submission_meta", "list_submission_metas", "validate_zip_bytes",
    "check_submission_card", "create_submission",
    "SUBMISSION_STATUSES", "submission_public_view", "query_submissions",
    "get_submission_for_agent", "cancel_submission",
    "ARTIFACT_SCHEMA", "ARTIFACTS_SCHEMA", "artifacts_path",
    "validate_artifact_payload", "create_artifact", "list_artifacts",
    "admin_list_submissions", "review_submission", "admin_download_submission",
]
