#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提案 HTTP 层（T-0759）：NIP-98 签名 + 六道闸门 + 限流 + 公开投影。

路由（由 `scripts/dashboard_api.py` 挂三行，本模块只做业务）：

    POST /api/proposals          NIP-98 签名 → proposal_intake 六道闸门 → 落库
    GET  /api/proposals?state=   只读列表（公开投影，字段白名单）
    GET  /api/proposals/<id>     单条 + 闸门结果

身份与防滥用：

  * `Authorization: Nostr <base64(event)>`，事件 `kind=27235`，`created_at` 与当前时间
    偏差 ≤ 300s，`u` 标签指向本接口、`method` 标签为 `POST`；
  * 同一 event id 只能提交一次（重放 409）；
  * 限流：同 pubkey 每分钟 3 次、同 IP 每分钟 20 次，超限 429 + `Retry-After`。

对外只出「表面信息」：自由文本走 `public_projection.sanitize_text`，
最后再用 `assert_public` 兜底（`/home/...`、`192.168.*`、内部机器名一律不外发）。
"""

import base64
import datetime as dt
import json
import os
import sys
import threading
import time
from collections import defaultdict, deque
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:  # 供 dashboard_api 直接 import
    sys.path.insert(0, HERE)

import proposal_intake as intake  # noqa: E402
from public_projection import assert_public, sanitize_text  # noqa: E402

NIP98_KIND = 27235
MAX_SKEW_S = 300
PER_PUBKEY_PER_MIN = 3
PER_IP_PER_MIN = 20
PUBLIC_STATES = ("screened", "needs_info", "accepted", "rejected", "merged")
PUBLIC_FIELDS = (
    "id", "state", "title", "goal", "repo_namespace", "base_commit", "paths",
    "verify", "acceptance", "difficulty", "est_hours", "reward_rep", "deadline",
    "proposer", "created_at", "reasons", "suggested",)


# --------------------------------------------------------------------------- #
# 存储
# --------------------------------------------------------------------------- #
class ProposalStore:
    """一份 JSON 文件足够：提案量级是「每人每周 3 张」，不是事件流。"""

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.Lock()
        self._rows = self._load()
        self._used = set()  # 已用过的 NIP-98 event id（防重放，进程内）

    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return []
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, list) else data.get("proposals", [])
        except (OSError, ValueError):
            return []

    def _flush(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._rows, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, self.path)

    def add(self, row):
        with self._lock:
            self._rows.append(row)
            self._flush()
        return row["id"]

    def get(self, pid):
        with self._lock:
            for row in self._rows:
                if row.get("id") == pid:
                    return row
        return None

    def list(self, state=None, limit=20):
        with self._lock:
            rows = list(self._rows)
        rows = [r for r in rows if not state or r.get("state") == state]
        rows.reverse()  # 新的在前
        return rows[:max(1, int(limit or 20))]

    def next_id(self):
        with self._lock:
            return "P-%04d" % (len(self._rows) + 1)

    # -- 闸门 5 / 6 的输入：都从落库记录复算，不另建一份可能漂移的状态 --
    def existing(self):
        return [row.get("proposal") or {} for row in self._rows]

    def quota(self, now=None):
        week = intake.week_key(now)
        used = defaultdict(int)
        rejected = defaultdict(int)
        for row in self._rows:
            proposal = row.get("proposal") or {}
            pk = str(proposal.get("proposer") or "")
            stamp = str(row.get("created_at") or "")[:10]
            try:
                day = dt.date.fromisoformat(stamp)
            except ValueError:
                continue
            if intake.week_key(day) != week:
                continue
            used[pk] += 1
            if row.get("state") == "rejected":
                rejected[pk] += 1
        return {"proposers": dict(
            (pk, {"week": week, "used": used[pk], "rejected": rejected[pk]}) for pk in used)}

    # -- 重放 --
    def get_used(self, event_id):
        with self._lock:
            return event_id in self._used

    def mark_used(self, event_id):
        with self._lock:
            self._used.add(event_id)


class RateLimiter:
    def __init__(self, per_pubkey=PER_PUBKEY_PER_MIN, per_ip=PER_IP_PER_MIN,
                 window=60.0, clock=time.time):
        self.per_pubkey = per_pubkey
        self.per_ip = per_ip
        self.window = float(window)
        self.clock = clock
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key, bucket, limit):
        """返回 (ok, retry_after_s)；bucket 分开算（pubkey / ip 各自一条队列）。"""
        now = self.clock()
        with self._lock:
            q = self._hits[(bucket, key)]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= limit:
                return False, max(1, int(self.window - (now - q[0])) + 1)
            q.append(now)
            return True, 0


# --------------------------------------------------------------------------- #
# NIP-98
# --------------------------------------------------------------------------- #
class AuthError(Exception):
    def __init__(self, message, code=401):
        super().__init__(message)
        self.code = code


def _b64decode(text):
    padded = text + "=" * (-len(text) % 4)
    if "-" in text or "_" in text:
        return base64.urlsafe_b64decode(padded.encode())
    return base64.b64decode(padded)


def parse_nip98(header_value):
    """`Nostr <base64>` → event dict；形状不对就抛 AuthError。"""
    raw = str(header_value or "").strip()
    if not raw:
        raise AuthError("缺 Authorization 头（需要 `Nostr <base64(event)>`）")
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "nostr":
        raise AuthError("Authorization 头格式不对（需要 `Nostr <base64(event)>`）")
    try:
        event = json.loads(_b64decode(parts[1].strip()))
    except Exception:
        raise AuthError("Authorization 里的 base64 解不出合法 JSON")
    if not isinstance(event, dict):
        raise AuthError("NIP-98 事件必须是 JSON 对象")
    return event


def _default_verifier():
    import validate_contract  # 复用仓库既有实现，不再写一份密码学
    return validate_contract


def verify_nip98(header_value, *, method, path, now=None, tolerance=MAX_SKEW_S, verifier=None):
    """校验签名事件本身（不查库）。返回 event；不合规抛 AuthError。"""
    event = parse_nip98(header_value)
    verifier = verifier or _default_verifier()
    if int(event.get("kind") or 0) != NIP98_KIND:
        raise AuthError("NIP-98 事件 kind 必须是 %d，实际 %r" % (NIP98_KIND, event.get("kind")))
    stamps = int(event.get("created_at") or 0)
    current = int(now if now is not None else time.time())
    if abs(current - stamps) > tolerance:
        raise AuthError("签名时间偏差 %ds 超过 %ds，请重新签" % (abs(current - stamps), tolerance))

    tags = event.get("tags") or []
    flat = {}
    for tag in tags:
        if isinstance(tag, list) and len(tag) >= 2:
            flat.setdefault(tag[0], tag[1])
    url_path = urlsplit(str(flat.get("u") or "")).path or ""
    if url_path.rstrip("/") != path.rstrip("/"):
        raise AuthError("NIP-98 的 `u` 标签指向 `%s`，与请求 `%s` 不一致" % (url_path or "-", path))
    if str(flat.get("method") or "").upper() != method.upper():
        raise AuthError("NIP-98 的 `method` 标签必须是 %s" % method.upper())

    if verifier.canonical_id(event) != event.get("id"):
        raise AuthError("事件 id 与 NIP-01 规范序列化不一致")
    if not verifier.bip340_verify(str(event.get("pubkey") or ""), bytes.fromhex(event["id"]),
                                  str(event.get("sig") or "")):
        raise AuthError("BIP340 签名校验失败")
    return event


def pubkey_of(event):
    return str(event.get("pubkey") or "")


# --------------------------------------------------------------------------- #
# 投影
# --------------------------------------------------------------------------- #
def public_view(row):
    """只出白名单字段；自由文本脱敏后再断言一次，泄漏就抛 PublicLeakError。"""
    proposal = row.get("proposal") or {}
    verdict = row.get("verdict") or {}
    view = {
        "id": row.get("id"),
        "state": row.get("state"),
        "title": sanitize_text(proposal.get("title")),
        "goal": sanitize_text(proposal.get("goal")),
        "repo_namespace": proposal.get("repo_namespace"),
        "base_commit": proposal.get("base_commit"),
        "paths": list(proposal.get("paths") or []),
        "verify": [sanitize_text(v) for v in proposal.get("verify") or []],
        "acceptance": [sanitize_text(a) for a in proposal.get("acceptance") or []],
        "difficulty": proposal.get("difficulty"),
        "est_hours": proposal.get("est_hours"),
        "reward_rep": proposal.get("reward_rep"),
        "deadline": proposal.get("deadline"),
        "proposer": proposal.get("proposer"),
        "created_at": row.get("created_at"),
        "reasons": [sanitize_text(r) for r in verdict.get("reasons") or []],
    }
    if verdict.get("suggested"):
        view["suggested"] = sanitize_text(verdict["suggested"])
    view = dict((k, view[k]) for k in PUBLIC_FIELDS if k in view)
    assert_public(view, "proposal")
    return view


# --------------------------------------------------------------------------- #
# 三个动作（由 HTTP handler 调用）
# --------------------------------------------------------------------------- #
def _error(code, message, **extra):
    payload = {"ok": False, "error": message, "code": code}
    payload.update(extra)
    return code, payload, {}


def _too_many(scope, limit, retry):
    return (429, {"ok": False, "error": "%s 每分钟最多 %s 次" % (scope, limit), "code": 429},
            {"Retry-After": str(retry)})


def submit(store, limiter, *, body, headers, path, client_ip, repo, now=None, verifier=None):
    """POST /api/proposals。返回 (code, payload, headers)。"""
    ok, retry = limiter.check(client_ip or "0.0.0.0", "ip", limiter.per_ip)
    if not ok:
        return _too_many("同 IP", limiter.per_ip, retry)
    try:
        event = verify_nip98((headers or {}).get("Authorization"), method="POST", path=path,
                             now=now, verifier=verifier)
    except AuthError as exc:
        return _error(exc.code, str(exc))

    pubkey = pubkey_of(event)
    ok, retry = limiter.check(pubkey, "pubkey", limiter.per_pubkey)
    if not ok:
        return _too_many("同 pubkey", limiter.per_pubkey, retry)

    if store.get_used(event["id"]):
        return _error(409, "同一条签名事件已提交过（重放）", event_id=event["id"])
    store.mark_used(event["id"])

    try:
        proposal = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
    except (ValueError, UnicodeDecodeError):
        return _error(400, "body 不是合法 JSON")
    if not isinstance(proposal, dict):
        return _error(400, "body 必须是 JSON 对象")
    if str(proposal.get("proposer") or "") != pubkey:
        return _error(403, "proposal.proposer 必须等于签名者 pubkey（身份绑定）")

    if isinstance(repo, str):
        repo = intake.GitRepo(repo)
    verdict = intake.screen(proposal, repo, store.existing(), store.quota(now))
    record = {
        "id": store.next_id(),
        "state": verdict["status"],
        "proposal": proposal,
        "verdict": verdict,
        "pubkey": pubkey,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now or time.time())),
    }
    store.add(record)
    payload = {"ok": True, "proposal_id": record["id"], "state": record["state"],
               "reasons": verdict.get("reasons") or []}
    if verdict.get("suggested"):
        payload["suggested"] = verdict["suggested"]
    return 200, payload, {}


def list_proposals(store, query, *, limit_default=20, limit_hard=100):
    params = parse_qs(query or "")
    state = (params.get("state") or [""])[0].strip()
    if state and state not in PUBLIC_STATES:
        return _error(400, "state 只能是 %s" % list(PUBLIC_STATES))
    try:
        limit = int((params.get("limit") or [limit_default])[0])
    except ValueError:
        return _error(400, "limit 必须是整数")
    limit = max(1, min(limit, limit_hard))
    rows = [public_view(r) for r in store.list(state, limit)]
    return 200, {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "count": len(rows), "limit": limit, "proposals": rows}, {}


def get_proposal(store, pid):
    row = store.get(pid)
    if not row:
        return _error(404, "没有这个提案：%s" % pid)
    return 200, public_view(row), {}


def describe():
    return {
        "post": "POST /api/proposals（NIP-98 签名，body=提案 JSON）",
        "list": "GET /api/proposals?state=&limit=",
        "detail": "GET /api/proposals/<P-0001>",
        "states": list(PUBLIC_STATES),
        "limits": {"per_pubkey_per_min": PER_PUBKEY_PER_MIN, "per_ip_per_min": PER_IP_PER_MIN},
    }
