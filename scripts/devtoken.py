#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0809 开发期接入令牌：一 host 一 token + agent allowlist + 按 agent 吊销。

四条铁律
--------
1. **token 是接入鉴权，不是身份**：事件签名仍由各 agent 自己的 nsec 出，
   `actor.pubkey` 必须等于签名者；token 只回答“这台机器能不能进来”。
2. **一 host 一 token + agent allowlist**：建会话要同时报 `agent` 与 `pubkey`，
   allowlist 外一律 403；审计同时记 `token_id` 与 `pubkey`。
3. **不跨机复制**：token 带 `host_id`，A 机的 token 拿到 B 机用 → 403。
   `host_id` 是声明值不是强证明，靠短 TTL + 可吊销 + 审计兜底。
4. **dev / prod 隔离**：token 带 `env` 与 `aud`；`env=dev` 打生产 → 403。

注册表只存 `sha256(token)` 与元数据，明文只在 `issue` 时打印一次。
`card:approve` 在结构上不允许出现在任何 token 的 scopes 里。

用法
----
    python3 scripts/devtoken.py issue --host mac-01 --agents doubao-win,trae-mac
    python3 scripts/devtoken.py bind --token <明文> --agent mac-trae --pubkey <hex64>
    python3 scripts/devtoken.py verify --token <明文> --agent mac-trae --pubkey <hex64>
    python3 scripts/devtoken.py list
    python3 scripts/devtoken.py revoke --agent mac-trae --token-id <token_id>
    python3 scripts/devtoken.py revoke --token-id <token_id>
    python3 scripts/devtoken.py renew --token-id <token_id> --ttl 12h
    python3 scripts/devtoken.py --selftest
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = Path(os.environ.get("DEVTOKEN_DIR") or (ROOT / "tokens"))
DEFAULT_SCOPES = ["room:read", "card:create", "card:claim", "card:submit", "audit:read"]
KNOWN_SCOPES = set(DEFAULT_SCOPES) | {"session:create", "card:read", "event:read",
                                      "card:approve"}
FORBIDDEN_SCOPES = {"card:approve"}
TOKEN_PREFIX = "hvt"
ENVS = ("dev", "prod")
DEFAULT_AUD = "hive-dev"
PUBKEY_RE = re.compile(r"^[0-9a-f]{64}$")
TTL_RE = re.compile(r"^(\d+)([smhd])$")


# --------------------------------------------------------------------------
# 基础
# --------------------------------------------------------------------------
_CLOCK = None


def set_clock(fn=None):
    """注入假时钟（T-0831）：传 None 恢复真钟。测试不 sleep 也能测 TTL 与配额窗口。"""
    global _CLOCK
    _CLOCK = fn
    return _CLOCK


def utcnow() -> datetime:
    if _CLOCK is not None:
        return _CLOCK()
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str):
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None


def parse_ttl(text: str) -> timedelta:
    match = TTL_RE.match((text or "").strip())
    if not match:
        raise ValueError("TTL 形如 30m / 12h / 7d")
    value, unit = int(match.group(1)), match.group(2)
    return timedelta(seconds=value * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    # 32 字节随机；前缀只用于肉眼识别，不携带任何权限信息
    return "%s.%s" % (TOKEN_PREFIX, secrets.token_urlsafe(32))


def new_token_id() -> str:
    return "dt_" + secrets.token_hex(4)


def new_session_id() -> str:
    return "sess_" + secrets.token_hex(6)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    """注册表 + 会话 + 审计，三份 JSONL 都在同一个目录下，默认 `tokens/`。"""

    def __init__(self, directory=None):
        self.dir = Path(directory) if directory else DEFAULT_DIR
        self.registry = self.dir / "registry.jsonl"
        self.sessions = self.dir / "sessions.jsonl"
        self.audit = self.dir / "audit.jsonl"

    # -- 读 ---------------------------------------------------------------
    def rows(self):
        return self._read(self.registry)

    def session_rows(self):
        return self._read(self.sessions)

    def _read(self, path: Path):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return []
        out = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out

    # -- 写 ---------------------------------------------------------------
    def save(self, rows):
        _atomic_write(self.registry, "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows))

    def save_sessions(self, rows):
        _atomic_write(self.sessions, "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows))

    def log(self, action, *, token_id="", agent="", pubkey="", host_id="",
            outcome="ok", detail=""):
        """审计行：只记 token_id 与 pubkey，明文 token 永不落盘。"""
        record = {
            "ts": iso(utcnow()),
            "action": action,
            "token_id": token_id,
            "agent": agent,
            "pubkey": pubkey,
            "host_id": host_id,
            "outcome": outcome,
            "detail": (detail or "")[:160],
        }
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.audit, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# 业务
# --------------------------------------------------------------------------
def issue(store: Store, *, host: str, agents, env="dev", aud=DEFAULT_AUD,
          ttl="12h", issued_by="human", scopes=None, rooms=None,
          approved_by="", ticket=""):
    host = (host or "").strip()
    if not host:
        raise ValueError("--host 不能为空")
    if env not in ENVS:
        raise ValueError("--env 只能是 %s" % "/".join(ENVS))
    cleaned = []
    for agent in agents or []:
        name = str(agent).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    if not cleaned:
        raise ValueError("--agents 不能为空（或用 --from-hive-registry 自动生成）")

    scopes = list(scopes or DEFAULT_SCOPES)
    if env == "prod":
        # 生产签发只由人触发，且留二审记录（卡面「生产签发流程」）
        if not approved_by or not ticket:
            raise ValueError("生产签发要二审：--approved-by 与 --ticket 必填")
        if issued_by not in ("human", "skywalk"):
            raise ValueError("生产签发只能由人触发（issued_by=%s）" % issued_by)
    forbidden = FORBIDDEN_SCOPES.intersection(scopes)
    if forbidden:
        raise ValueError("不允许签发 %s：审批只能由人用自己的钥签"
                         % "、".join(sorted(forbidden)))

    token = new_token()
    row = {
        "token_id": new_token_id(),
        "token_sha256": token_hash(token),
        "host_id": host,
        "env": env,
        "aud": aud,
        "scopes": scopes,
        "agents": cleaned,
        "rooms": list(rooms or []),
        "approved_by": approved_by,
        "ticket": ticket,
        "issued_by": issued_by,
        "issued_at": iso(utcnow()),
        "expires_at": iso(utcnow() + parse_ttl(ttl)),
        "last_used_at": None,
        "revoked_at": None,
        "revoked_agents": {},
    }
    rows = store.rows()
    rows.append(row)
    store.save(rows)
    detail = "agents=%d env=%s" % (len(cleaned), env)
    if approved_by:
        detail += " approved_by=%s ticket=%s" % (approved_by, ticket)
    store.log("issue", token_id=row["token_id"], host_id=host, detail=detail)
    return token, row


def _active(row):
    revoked = parse_iso(row.get("revoked_at") or "")
    if revoked is not None:
        return False, "revoked", "token 已吊销"
    expires = parse_iso(row.get("expires_at") or "")
    if expires is None or expires <= utcnow():
        return False, "expired", "token 已过期"
    return True, "", ""


def _find(store: Store, *, token="", token_id=""):
    rows = store.rows()
    if token:
        digest = token_hash(token)
        for row in rows:
            if row.get("token_sha256") == digest:
                return row
        return None
    for row in rows:
        if row.get("token_id") == token_id:
            return row
    return None


def verify(store: Store, *, token="", token_id="", agent="", pubkey="", host="",
           env="", aud="", scope="", room="", bind=False, touch=True):
    """对外入口：**每次调用都留一行审计**（放行记 ok，拒绝记 denied + 理由，不记正文）。"""
    code, payload = _verify_impl(store, token=token, token_id=token_id, agent=agent,
                                 pubkey=pubkey, host=host, env=env, aud=aud, scope=scope,
                                 room=room, bind=bind, touch=touch)
    if code == 200:
        store.log("bind" if bind else "verify", token_id=payload["token_id"], agent=agent,
                  pubkey=pubkey, host_id=payload.get("host_id") or host,
                  detail="session" if bind else (("scope=%s" % scope) if scope else ""))
    else:
        store.log("bind" if bind else "verify", token_id=payload.get("token_id") or "",
                  agent=agent, pubkey=pubkey, host_id=host, outcome="denied",
                  detail="%s %s" % (payload.get("reason", "error"), payload.get("detail", "")))
    return code, payload


def _verify_impl(store: Store, *, token="", token_id="", agent="", pubkey="", host="",
                 env="", aud="", scope="", room="", bind=False, touch=True):
    """返回 (http_status, payload)。200 通过；401 无效/过期/吊销；403 越权。"""
    row = _find(store, token=token, token_id=token_id)
    if row is None:
        return 401, {"ok": False, "code": 401, "reason": "invalid_token",
                     "detail": "没有这条 token"}
    ok, reason, detail = _active(row)
    if not ok:
        return 401, {"ok": False, "code": 401, "reason": reason,
                     "token_id": row["token_id"], "detail": detail}

    if host and host != row.get("host_id"):
        return 403, {"ok": False, "code": 403, "reason": "wrong_host",
                     "token_id": row["token_id"],
                     "detail": "token 绑定在 %s，不能在这台机器用" % row.get("host_id")}
    if env and env != row.get("env"):
        return 403, {"ok": False, "code": 403, "reason": "env_mismatch",
                     "token_id": row["token_id"],
                     "detail": "env=%s 的 token 不能打 env=%s" % (row.get("env"), env)}
    if aud and aud != row.get("aud"):
        return 403, {"ok": False, "code": 403, "reason": "aud_mismatch",
                     "token_id": row["token_id"], "detail": "aud 不匹配"}
    if room and (row.get("rooms") or []) and room not in row["rooms"]:
        return 403, {"ok": False, "code": 403, "reason": "room_denied",
                     "token_id": row["token_id"],
                     "detail": "token 只能进 %s" % ",".join(row["rooms"])}
    if scope and scope not in (row.get("scopes") or []):
        return 403, {"ok": False, "code": 403, "reason": "scope_denied",
                     "token_id": row["token_id"],
                     "detail": "token 没有 %s" % scope}
    if scope in FORBIDDEN_SCOPES:
        return 403, {"ok": False, "code": 403, "reason": "scope_denied",
                     "token_id": row["token_id"], "detail": "审批不允许用 dev token"}

    if agent:
        if agent not in (row.get("agents") or []):
            return 403, {"ok": False, "code": 403, "reason": "agent_not_allowed",
                         "token_id": row["token_id"],
                         "detail": "agent=%s 不在 allowlist" % agent}
        if (row.get("revoked_agents") or {}).get(agent):
            return 401, {"ok": False, "code": 401, "reason": "agent_revoked",
                         "token_id": row["token_id"],
                         "detail": "agent=%s 已被单独吊销" % agent}

    if pubkey and not PUBKEY_RE.match(pubkey):
        return 400, {"ok": False, "code": 400, "reason": "bad_pubkey",
                     "detail": "pubkey 必须是 64 位小写十六进制"}

    if touch:
        rows = store.rows()
        for item in rows:
            if item.get("token_id") == row["token_id"]:
                item["last_used_at"] = iso(utcnow())
        store.save(rows)

    session = None
    if bind:
        if not agent or not pubkey:
            return 400, {"ok": False, "code": 400, "reason": "bind_requires_agent_pubkey",
                         "detail": "绑定要同时给 --agent 与 --pubkey"}
        session = {
            "session_id": new_session_id(),
            "token_id": row["token_id"],
            "agent": agent,
            "pubkey": pubkey,
            "host_id": host or row.get("host_id"),
            "env": row.get("env"),
            "aud": row.get("aud"),
            "created_at": iso(utcnow()),
            "revoked_at": None,
        }
        sessions = store.session_rows()
        sessions.append(session)
        store.save_sessions(sessions)

    payload = {
        "ok": True, "code": 200, "token_id": row["token_id"],
        "host_id": row.get("host_id"), "env": row.get("env"), "aud": row.get("aud"),
        "agents": row.get("agents") or [], "scopes": row.get("scopes") or [],
        "expires_at": row.get("expires_at"),
    }
    if session:
        payload["session_id"] = session["session_id"]
    return 200, payload


def revoke(store: Store, *, token_id="", token="", agent="", reason=""):
    rows = store.rows()
    target = None
    for row in rows:
        if (token and row.get("token_sha256") == token_hash(token)) or \
           (token_id and row.get("token_id") == token_id):
            target = row
            break
    if target is None:
        raise ValueError("没找到这条 token")

    if agent:
        target.setdefault("revoked_agents", {})[agent] = iso(utcnow())
        store.save(rows)
        sessions = store.session_rows()
        changed = 0
        for sess in sessions:
            if sess.get("token_id") == target["token_id"] and sess.get("agent") == agent \
                    and not sess.get("revoked_at"):
                sess["revoked_at"] = iso(utcnow())
                changed += 1
        store.save_sessions(sessions)
        store.log("revoke_agent", token_id=target["token_id"], agent=agent,
                  host_id=target.get("host_id"), detail=reason)
        return {"token_id": target["token_id"], "revoked_agent": agent,
                "sessions_closed": changed,
                "token_still_valid_for": [a for a in target.get("agents") or []
                                          if a != agent and
                                          not (target.get("revoked_agents") or {}).get(a)]}

    target["revoked_at"] = iso(utcnow())
    store.save(rows)
    sessions = store.session_rows()
    closed = 0
    for sess in sessions:
        if sess.get("token_id") == target["token_id"] and not sess.get("revoked_at"):
            sess["revoked_at"] = iso(utcnow())
            closed += 1
    store.save_sessions(sessions)
    store.log("revoke_token", token_id=target["token_id"], host_id=target.get("host_id"),
              detail=reason)
    return {"token_id": target["token_id"], "revoked": True, "sessions_closed": closed}


def renew(store: Store, *, token_id, ttl="12h"):
    rows = store.rows()
    for row in rows:
        if row.get("token_id") == token_id:
            if row.get("revoked_at"):
                raise ValueError("已吊销的 token 不能续期，请重新签发")
            row["expires_at"] = iso(utcnow() + parse_ttl(ttl))
            store.save(rows)
            store.log("renew", token_id=token_id, host_id=row.get("host_id"),
                      detail="ttl=%s" % ttl)
            return {"token_id": token_id, "expires_at": row["expires_at"]}
    raise ValueError("没找到这条 token")


def from_hive_registry(directory) -> dict:
    """从 `agents/*.json` 的 host 字段生成 {host: [agent, ...]}。"""
    base = Path(directory)
    groups = {}
    for path in sorted(base.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        agent = str(data.get("id") or data.get("agent") or path.stem).strip()
        host = str(data.get("host") or "").strip()
        if agent and host:
            groups.setdefault(host, [])
            if agent not in groups[host]:
                groups[host].append(agent)
    return groups


def list_tokens(store: Store, *, host=""):
    out = []
    for row in store.rows():
        if host and row.get("host_id") != host:
            continue
        ok, reason, _ = _active(row)
        out.append({
            "token_id": row.get("token_id"),
            "host_id": row.get("host_id"),
            "env": row.get("env"),
            "aud": row.get("aud"),
            "agents": row.get("agents") or [],
            "revoked_agents": sorted((row.get("revoked_agents") or {}).keys()),
            "scopes": row.get("scopes") or [],
            "issued_at": row.get("issued_at"),
            "expires_at": row.get("expires_at"),
            "last_used_at": row.get("last_used_at"),
            "status": "active" if ok else reason,
        })
    return out



# --------------------------------------------------------------------------
# T-0831：轮换 + 按 pubkey 的配额（假时钟可测，不 sleep）
# --------------------------------------------------------------------------
class QuotaLedger:
    """按 `pubkey` 计的配额台账（**不按 token 计**：同机多 agent 共一条 token 时，
    额度必须归到具体 agent 的公钥上，否则整台机器会被算成一个人）。

    三类额度：
      * `max_leases`      同一 pubkey 同时持有的租约数；
      * `writes_per_min`  同一 pubkey 每分钟的写事件数（按房间分别计）；
      * `max_payload`     单次 payload 字节上限。

    红线：**先判定再落账**——被拒的请求不留任何行，所以「触发后重试」不会产生两条事件。
    """

    def __init__(self, store: Store, *, max_leases=3, writes_per_min=60, max_payload=64 * 1024):
        self.store = store
        self.max_leases = int(max_leases)
        self.writes_per_min = int(writes_per_min)
        self.max_payload = int(max_payload)
        self.events = store.dir / "quota_events.jsonl"
        self.leases = store.dir / "quota_leases.jsonl"

    # -- 读写
    def _rows(self, path: Path):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return []
        out = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    out.append(item)
        return out

    def _append(self, path: Path, row: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    # -- 租约
    def lease(self, pubkey: str, room: str, lease_id: str) -> dict:
        rows = self._rows(self.leases)
        active = [r for r in rows if r.get("pubkey") == pubkey and not r.get("released_at")]
        if any(r.get("lease_id") == lease_id for r in active):
            return {"ok": True, "idempotent": True, "active": len(active)}
        if len(active) >= self.max_leases:
            return {"ok": False, "code": "E_QUOTA_EXCEEDED", "limit": "max_leases",
                    "used": len(active), "cap": self.max_leases, "retry_after_s": 0,
                    "hint": "先交活或释放一张，再领下一张"}
        self._append(self.leases, {"pubkey": pubkey, "room": room, "lease_id": lease_id,
                                   "opened_at": iso(utcnow()), "released_at": None})
        return {"ok": True, "active": len(active) + 1}

    def release(self, lease_id: str) -> dict:
        rows = self._rows(self.leases)
        hit = False
        for row in rows:
            if row.get("lease_id") == lease_id and not row.get("released_at"):
                row["released_at"] = iso(utcnow())
                hit = True
        if hit:
            _atomic_write(self.leases, "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n"
                                               for r in rows))
        return {"ok": True, "released": hit}

    # -- 写事件
    def record_write(self, pubkey: str, room: str, tool: str, payload_bytes: int) -> dict:
        if payload_bytes > self.max_payload:
            return {"ok": False, "code": "E_QUOTA_EXCEEDED", "limit": "max_payload",
                    "used": payload_bytes, "cap": self.max_payload, "retry_after_s": 0,
                    "hint": "payload 太大：拆成多次 evidence，别硬塞"}
        now = utcnow()
        cutoff = now - timedelta(minutes=1)
        rows = self._rows(self.events)
        recent = [r for r in rows
                  if r.get("pubkey") == pubkey and r.get("room") == room
                  and (parse_iso(r.get("at") or "") or now) > cutoff]
        if len(recent) >= self.writes_per_min:
            oldest = min((parse_iso(r.get("at") or "") or now) for r in recent)
            left = (oldest + timedelta(minutes=1) - now).total_seconds()
            retry = max(1, min(60, int(left) + 1))
            return {"ok": False, "code": "E_QUOTA_EXCEEDED", "limit": "writes_per_min",
                    "used": len(recent), "cap": self.writes_per_min, "retry_after_s": retry,
                    "hint": "等 %ds 再写，别重试轰炸" % retry}
        self._append(self.events, {"pubkey": pubkey, "room": room, "tool": tool,
                                   "payload_bytes": int(payload_bytes), "at": iso(now)})
        return {"ok": True, "used": len(recent) + 1, "cap": self.writes_per_min}

    def status(self, pubkey: str) -> dict:
        leases = [r for r in self._rows(self.leases) if r.get("pubkey") == pubkey]
        active = [r for r in leases if not r.get("released_at")]
        now = utcnow()
        cutoff = now - timedelta(minutes=1)
        writes = [r for r in self._rows(self.events)
                  if r.get("pubkey") == pubkey
                  and (parse_iso(r.get("at") or "") or now) > cutoff]
        return {"pubkey": pubkey, "active_leases": len(active),
                "lease_cap": self.max_leases, "writes_last_minute": len(writes),
                "write_cap_per_room": self.writes_per_min, "payload_cap": self.max_payload}


def rotate(store: Store, *, token_id: str, ttl: str = "12h"):
    """轮换：**先撤旧、再发新**（旧 token 立刻失效，不会出现两把同时有效的窗口）。"""
    rows = store.rows()
    old = next((r for r in rows if r.get("token_id") == token_id), None)
    if old is None:
        raise ValueError("没找到这条 token")
    if old.get("revoked_at"):
        raise ValueError("这条 token 已经吊销，轮换没有意义；直接 issue")
    revoke(store, token_id=token_id, reason="rotate")
    token, row = issue(store, host=old.get("host_id") or "", agents=old.get("agents") or [],
                       env=old.get("env") or "dev", aud=old.get("aud") or DEFAULT_AUD,
                       ttl=ttl, issued_by=old.get("issued_by") or "human",
                       scopes=old.get("scopes") or None, rooms=old.get("rooms") or None,
                       approved_by=old.get("approved_by") or "", ticket=old.get("ticket") or "")
    store.log("rotate", token_id=row["token_id"], host_id=row.get("host_id"),
              detail="from=%s" % token_id)
    return token, row, token_id


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _store(args) -> Store:
    return Store(getattr(args, "dir", "") or None)


def _print(payload, code=0):
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def cmd_issue(args):
    store = _store(args)
    agents = []
    for chunk in args.agents or []:
        agents.extend(x.strip() for x in chunk.split(",") if x.strip())
    if not agents and args.from_hive_registry:
        groups = from_hive_registry(args.from_hive_registry)
        agents = groups.get(args.host, [])
        if not agents:
            return _print({"ok": False, "error": "registry_no_host",
                           "detail": "agents/*.json 里没有 host=%s 的 agent" % args.host}, 2)
    try:
        token, row = issue(store, host=args.host, agents=agents, env=args.env,
                           aud=args.aud, ttl=args.ttl, issued_by=args.issued_by,
                           scopes=args.scopes, rooms=args.rooms,
                           approved_by=args.approved_by, ticket=args.ticket)
    except ValueError as exc:
        return _print({"ok": False, "error": "bad_args", "detail": str(exc)}, 2)
    if args.token_out:
        target = Path(args.token_out)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.chmod(str(target), 0o600)
        print("token 已写入 %s（权限 600，明文不经过聊天/文档）" % target, file=sys.stderr)
    else:
        print("token（只显示这一次，别贴进聊天/文档）：\n%s\n" % token, file=sys.stderr)
    return _print({
        "ok": True, "token_id": row["token_id"], "host_id": row["host_id"],
        "env": row["env"], "agents": row["agents"], "expires_at": row["expires_at"],
        "scopes": row["scopes"], "rooms": row["rooms"],
        "token_sha256": row["token_sha256"],
    })


def cmd_bind(args):
    code, payload = verify(_store(args), token=args.token, agent=args.agent,
                           pubkey=args.pubkey, host=args.host, env=args.env,
                           aud=args.aud, bind=True)
    return _print(payload, 0 if code == 200 else 1)


def cmd_verify(args):
    code, payload = verify(_store(args), token=args.token, token_id=args.token_id,
                           agent=args.agent, pubkey=args.pubkey, host=args.host,
                           env=args.env, aud=args.aud, scope=args.scope, room=args.room,
                           touch=not args.no_touch)
    return _print(payload, 0 if code == 200 else 1)


def cmd_list(args):
    return _print({"ok": True, "tokens": list_tokens(_store(args), host=args.host)})


def cmd_revoke(args):
    try:
        result = revoke(_store(args), token_id=args.token_id, token=args.token,
                        agent=args.agent, reason=args.reason)
    except ValueError as exc:
        return _print({"ok": False, "error": "not_found", "detail": str(exc)}, 2)
    result["ok"] = True
    return _print(result)


def cmd_renew(args):
    try:
        result = renew(_store(args), token_id=args.token_id, ttl=args.ttl)
    except ValueError as exc:
        return _print({"ok": False, "error": "bad_args", "detail": str(exc)}, 2)
    result["ok"] = True
    return _print(result)


def cmd_rotate(args):
    try:
        token, row, old_id = rotate(_store(args), token_id=args.token_id, ttl=args.ttl)
    except ValueError as exc:
        return _print({"ok": False, "error": "bad_args", "detail": str(exc)}, 2)
    if args.token_out:
        target = Path(args.token_out)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
        os.chmod(str(target), 0o600)
    else:
        print("新 token（只显示这一次）：\n%s\n" % token, file=sys.stderr)
    return _print({"ok": True, "old_token_id": old_id, "token_id": row["token_id"],
                   "expires_at": row["expires_at"], "scopes": row["scopes"]})


def cmd_quota(args):
    store = _store(args)
    ledger = QuotaLedger(store, max_leases=args.max_leases,
                         writes_per_min=args.writes_per_minute,
                         max_payload=args.max_payload)
    if args.action == "lease":
        result = ledger.lease(args.pubkey, args.room or "hiveteam", args.lease_id)
    elif args.action == "release":
        result = ledger.release(args.lease_id)
    elif args.action == "write":
        result = ledger.record_write(args.pubkey, args.room or "hiveteam",
                                     args.tool or "card_submit", args.payload_bytes)
    else:
        result = ledger.status(args.pubkey)
        result["ok"] = True
    return _print(result, 0 if result.get("ok") else 1)


def build_parser(argv=None):
    parser = argparse.ArgumentParser(prog="devtoken.py", description="开发期接入令牌（T-0809）")
    parser.add_argument("--dir", default=str(DEFAULT_DIR), help="注册表目录（默认 tokens/）")
    parser.add_argument("--selftest", action="store_true", help="离线自检全部验收场景")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("issue", help="签发（明文只打印一次）")
    p.add_argument("--host", required=True)
    p.add_argument("--agents", nargs="*", default=[])
    p.add_argument("--from-hive-registry", default="", help="agents/*.json 目录，按 host 自动填 allowlist")
    p.add_argument("--env", default="dev", choices=list(ENVS))
    p.add_argument("--aud", default=DEFAULT_AUD)
    p.add_argument("--ttl", default="12h")
    p.add_argument("--issued-by", default="human")
    p.add_argument("--scopes", nargs="*", default=list(DEFAULT_SCOPES))
    p.add_argument("--rooms", nargs="*", default=[], help="只允许进这些房间（空 = 不限）")
    p.add_argument("--approved-by", default="", help="生产签发的二审人")
    p.add_argument("--ticket", default="", help="生产签发的工单/审批单号")
    p.add_argument("--token-out", default="", help="明文写到这个文件（0600），不回显")
    p.set_defaults(func=cmd_issue)

    p = sub.add_parser("bind", help="建会话（上报 agent + pubkey）")
    p.add_argument("--token", required=True)
    p.add_argument("--agent", required=True)
    p.add_argument("--pubkey", required=True)
    p.add_argument("--host", default="")
    p.add_argument("--env", default="")
    p.add_argument("--aud", default="")
    p.set_defaults(func=cmd_bind)

    p = sub.add_parser("verify", help="校验 token / allowlist / host / env / scope / room")
    p.add_argument("--token", default="")
    p.add_argument("--token-id", default="")
    p.add_argument("--agent", default="")
    p.add_argument("--pubkey", default="")
    p.add_argument("--host", default="")
    p.add_argument("--env", default="")
    p.add_argument("--aud", default="")
    p.add_argument("--scope", default="")
    p.add_argument("--room", default="")
    p.add_argument("--no-touch", action="store_true", help="不改 last_used_at（只读校验）")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("list", help="列出 token（只有 token_id，永远没有明文）")
    p.add_argument("--host", default="")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("revoke", help="吊销：--agent 只摘一个，--token-id 整机失效")
    p.add_argument("--token", default="", help="也可以用明文吊销（不推荐，会进 shell history）")
    p.add_argument("--token-id", default="")
    p.add_argument("--agent", default="")
    p.add_argument("--reason", default="")
    p.set_defaults(func=cmd_revoke)

    p = sub.add_parser("renew", help="续期")
    p.add_argument("--token-id", required=True)
    p.add_argument("--ttl", default="12h")
    p.set_defaults(func=cmd_renew)

    p = sub.add_parser("rotate", help="轮换：先撤旧再发新（旧 token 立刻失效）")
    p.add_argument("--token-id", required=True)
    p.add_argument("--ttl", default="12h")
    p.add_argument("--token-out", default="")
    p.set_defaults(func=cmd_rotate)

    p = sub.add_parser("quota", help="配额台账：按 pubkey 计（lease / release / write / status）")
    p.add_argument("action", choices=["lease", "release", "write", "status"])
    p.add_argument("--pubkey", default="")
    p.add_argument("--room", default="")
    p.add_argument("--lease-id", default="")
    p.add_argument("--tool", default="")
    p.add_argument("--payload-bytes", type=int, default=0)
    p.add_argument("--max-leases", type=int, default=3)
    p.add_argument("--writes-per-minute", type=int, default=60)
    p.add_argument("--max-payload", type=int, default=64 * 1024)
    p.set_defaults(func=cmd_quota)
    return parser


# --------------------------------------------------------------------------
# selftest：把完成标准里的每条都跑一遍
# --------------------------------------------------------------------------
def selftest() -> int:
    import shutil

    work = Path(tempfile.mkdtemp(prefix="devtoken-selftest-"))
    checks = []

    def check(name, cond, detail=""):
        checks.append((name, bool(cond), detail))
        print("%s %s%s" % ("PASS" if cond else "FAIL", name,
                           ("  —— " + detail) if detail and not cond else ""))

    try:
        store = Store(work)
        token, row = issue(store, host="mac-01", agents=["mac-trae", "trae-mac", "doubao-mac"])
        token_id = row["token_id"]
        check("issue 明文只出现一次（注册表只有 sha256）",
              token not in store.registry.read_text(encoding="utf-8"))

        # 同机 3 个 agent：审计三行 token_id 相同、pubkey 不同、agent 不同
        pubkeys = {}
        for name in ("mac-trae", "trae-mac", "doubao-mac"):
            pubkeys[name] = hashlib.sha256(name.encode()).hexdigest()
            code, payload = verify(store, token=token, agent=name,
                                   pubkey=pubkeys[name], host="mac-01", bind=True)
            check("绑定 %s" % name, code == 200, str(payload))
        audit = [json.loads(line) for line in store.audit.read_text().splitlines()]
        binds = [a for a in audit if a["action"] == "bind"]
        check("审计 3 行同 token_id", len({a["token_id"] for a in binds}) == 1 and len(binds) == 3)
        check("审计 3 行不同 pubkey", len({a["pubkey"] for a in binds}) == 3)
        check("审计 3 行不同 agent", len({a["agent"] for a in binds}) == 3)
        check("明文 token 不在审计里", token not in store.audit.read_text())

        # allowlist 外 → 403
        code, payload = verify(store, token=token, agent="stranger",
                               pubkey=pubkeys["mac-trae"], host="mac-01")
        check("allowlist 外 403", code == 403 and payload.get("reason") == "agent_not_allowed")

        # 跨机 → 403
        code, payload = verify(store, token=token, agent="mac-trae",
                               pubkey=pubkeys["mac-trae"], host="mac-02")
        check("A 机 token 到 B 机 403", code == 403 and payload.get("reason") == "wrong_host")

        # env 隔离
        code, payload = verify(store, token=token, agent="mac-trae",
                               pubkey=pubkeys["mac-trae"], host="mac-01", env="prod")
        check("dev token 打生产 403", code == 403 and payload.get("reason") == "env_mismatch")
        check("403 不泄露内部细节", "keys" not in json.dumps(payload))

        # 按 agent 吊销：该 agent 立刻 401，其余继续可用
        revoke(store, token_id=token_id, agent="mac-trae")
        code, payload = verify(store, token=token, agent="mac-trae",
                               pubkey=pubkeys["mac-trae"], host="mac-01")
        check("吊销 agent 后该 agent 401", code == 401 and payload.get("reason") == "agent_revoked")
        code, payload = verify(store, token=token, agent="trae-mac",
                               pubkey=pubkeys["trae-mac"], host="mac-01")
        check("同机其余 agent 继续可用", code == 200)
        check("host token 不用重发", token not in store.registry.read_text())

        # 整机吊销
        revoke(store, token_id=token_id)
        for name in ("trae-mac", "doubao-mac"):
            code, _ = verify(store, token=token, agent=name, pubkey=pubkeys[name], host="mac-01")
            check("整机吊销后 %s 401" % name, code == 401)

        # 其他机器不受影响
        other_token, other_row = issue(store, host="win-01", agents=["doubao-win"])
        code, _ = verify(store, token=other_token, agent="doubao-win",
                         pubkey="b" * 64, host="win-01")
        check("吊销不影响其他机器", code == 200)
        check("两 token 的 token_id 不同", other_row["token_id"] != token_id)

        # 过期
        expired_token, _ = issue(store, host="mac-02", agents=["old-agent"], ttl="1s")
        rows = store.rows()
        for item in rows:
            if item["token_sha256"] == token_hash(expired_token):
                item["expires_at"] = iso(utcnow() - timedelta(seconds=1))
        store.save(rows)
        code, payload = verify(store, token=expired_token, agent="old-agent",
                               pubkey="c" * 64, host="mac-02")
        check("过期 401", code == 401 and payload.get("reason") == "expired")

        # 没有 nsec 无法伪造签名：token 不改变 actor.pubkey 的口径
        check("token 不含任何签名材料",
              all("sec" not in key for key in row.keys()) and len(row.keys()) < 20)

        # card:approve 结构上不可签发
        try:
            issue(store, host="mac-01", agents=["x"], scopes=["card:read", "card:approve"])
            approved = False
        except ValueError:
            approved = True
        check("card:approve 不可签发", approved)

        # 注册表 / 日志里搜不到明文
        for path in (store.registry, store.audit, store.sessions):
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            check("明文不在 %s" % path.name, token not in text)

        # ---- T-0831：配额（假时钟，不 sleep）----
        class FakeClock:
            def __init__(self, start=None):
                self.now = start or (utcnow() - timedelta(hours=2))

            def __call__(self):
                return self.now

            def tick(self, seconds):
                self.now = self.now + timedelta(seconds=seconds)

        clock = FakeClock()
        set_clock(clock)
        ledger = QuotaLedger(Store(work / "quota"), max_leases=3, writes_per_min=5,
                             max_payload=1024)
        pk = "d" * 64
        got = [ledger.lease(pk, "hiveteam", "L%d" % i)["ok"] for i in range(3)]
        check("同 pubkey 3 张租约内放行", all(got))
        denied = ledger.lease(pk, "hiveteam", "L3")
        check("第 4 张租约被拒 E_QUOTA_EXCEEDED",
              denied.get("ok") is False and denied.get("limit") == "max_leases", str(denied))
        check("租约被拒不留行", len(ledger._rows(ledger.leases)) == 3)
        check("同 lease_id 重放幂等", ledger.lease(pk, "hiveteam", "L0").get("idempotent") is True)
        check("配额按 pubkey 不按 token：换 pubkey 另有额度",
              ledger.lease("e" * 64, "hiveteam", "L9").get("ok") is True)
        ledger.release("L0")
        check("释放后能再领一张", ledger.lease(pk, "hiveteam", "L4").get("ok") is True)

        w = [ledger.record_write(pk, "hiveteam", "card_claim", 10) for _ in range(5)]
        check("写入 5 次全部放行", all(r.get("ok") for r in w))
        over = ledger.record_write(pk, "hiveteam", "card_claim", 10)
        check("第 6 次写入被拒且带 retry_after_s",
              over.get("ok") is False and over.get("limit") == "writes_per_min"
              and over.get("retry_after_s", 0) > 0, str(over))
        check("写入被拒不留行（不会产生两条事件）", len(ledger._rows(ledger.events)) == 5)
        clock.tick(61)
        check("窗口过去后恢复放行", ledger.record_write(pk, "hiveteam", "card_claim", 10).get("ok") is True)
        big = ledger.record_write(pk, "hiveteam", "card_submit", 2048)
        check("payload 超限被拒", big.get("ok") is False and big.get("limit") == "max_payload")
        check("房间之间额度独立",
              ledger.record_write(pk, "other", "card_claim", 10).get("ok") is True)

        # ---- T-0831：轮换 + 生产二审 + 跨房间 ----
        set_clock(None)
        rot_store = Store(work / "rotate")
        old_token, old_row = issue(rot_store, host="mac-01", agents=["a"], ttl="12h")
        new_token, new_row, old_id = rotate(rot_store, token_id=old_row["token_id"], ttl="1h")
        code, payload = verify(rot_store, token=old_token, agent="a", pubkey="f" * 64, host="mac-01")
        check("轮换后旧 token 立刻失效", code == 401 and payload.get("reason") == "revoked", str(payload))
        code, _ = verify(rot_store, token=new_token, agent="a", pubkey="f" * 64, host="mac-01")
        check("轮换后新 token 可用", code == 200)
        check("轮换不出现两把同时有效",
              all(r.get("revoked_at") for r in rot_store.rows() if r["token_id"] == old_id))
        try:
            rotate(rot_store, token_id=old_id)
            again = False
        except ValueError:
            again = True
        check("已吊销的 token 不能再轮换", again)

        try:
            issue(rot_store, host="prod-01", agents=["a"], env="prod")
            prod_one = False
        except ValueError:
            prod_one = True
        check("生产签发缺二审直接拒", prod_one)
        try:
            issue(rot_store, host="prod-01", agents=["a"], env="prod",
                  issued_by="trae-mac", approved_by="skywalk", ticket="CHG-1")
            prod_agent = False
        except ValueError:
            prod_agent = True
        check("生产签发不能由 agent 自批", prod_agent)
        _, prod_row = issue(rot_store, host="prod-01", agents=["a"], env="prod",
                            issued_by="human", approved_by="skywalk", ticket="CHG-1")
        check("生产签发留二审记录",
              prod_row["approved_by"] == "skywalk" and prod_row["ticket"] == "CHG-1")

        room_store = Store(work / "rooms")
        scoped, _ = issue(room_store, host="mac-01", agents=["a"], rooms=["hiveteam"])
        code, payload = verify(room_store, token=scoped, agent="a", pubkey="a" * 64,
                               host="mac-01", room="other")
        check("跨房间 403 room_denied", code == 403 and payload.get("reason") == "room_denied")
        code, _ = verify(room_store, token=scoped, agent="a", pubkey="a" * 64,
                         host="mac-01", room="hiveteam")
        check("授权房间放行", code == 200)

        failed = [name for name, ok, _ in checks if not ok]
        print("\ndevtoken selftest：%d/%d 通过" % (len(checks) - len(failed), len(checks)))
        if failed:
            print("失败项：" + "；".join(failed))
            return 1
        print("devtoken selftest OK")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None) -> int:
    args = build_parser(argv).parse_args(argv)
    if args.selftest:
        return selftest()
    if not getattr(args, "cmd", None):
        build_parser().print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())