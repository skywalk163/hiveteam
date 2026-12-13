#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP 房间层的工具实现（T-0828 / G3-T01b）。

分工：
  * `room_core.py`（本文件）：搞懂「建 / 领 / 交 / 阻塞 / 证据 / 读」，落审计与签名事件；
  * `room_server.py`：只管 transport（stdio / http）与 JSON-RPC 外壳；
  * 内核：`hive_store.Store`（import，不复制、不子进程）。

一条硬线：**每个进程 = 一个 agent 身份**，身份在构造时固定，任何请求都改不动它。
写操作必须带 `lease_id`，且租约必须属于本进程的 agent；否则 `E_NO_LEASE` / `E_LEASE_HELD`。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "mcp" / "room_tools.json"

# 错误码 → HTTP。以清单位准，代码里不再另抄一份文案。
ERROR_HTTP = {
    "E_AUTH_MISSING": 401, "E_TOKEN_INVALID": 401, "E_SCOPE_DENIED": 403,
    "E_ROOM_DENIED": 403, "E_AGENT_MISMATCH": 409, "E_NOT_FOUND": 404,
    "E_LEASE_HELD": 409, "E_NO_LEASE": 409, "E_CONFLICT": 409,
    "E_QUOTA_EXCEEDED": 429, "E_RELAY_UNAVAILABLE": 503,
    "E_CONTRACT_VIOLATION": 422, "E_BAD_INPUT": 400, "E_HUMAN_ONLY": 403,
}

SECRET_KEYS = ("token", "nsec", "sk", "secret", "password", "key_file", "privkey")


class ToolError(Exception):
    """工具层错误：带机器可读 code + 给人看的 hint。"""

    def __init__(self, code: str, message: str, hint: str = "", **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.extra = extra

    def to_dict(self) -> dict:
        out = {"ok": False, "code": self.code, "http": ERROR_HTTP.get(self.code, 400),
               "message": self.message, "hint": self.hint}
        out.update(self.extra)
        return out


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + "+08:00"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def redact(params: dict) -> dict:
    """审计里参数只留「键 + 哈希」，敏感键连值都不碰。"""
    out = {}
    for key, value in (params or {}).items():
        if any(s in str(key).lower() for s in SECRET_KEYS):
            out[key] = "***"
        else:
            out[key] = "sha256:" + sha256_text(str(value))[:16]
    return out


def load_spec() -> dict:
    return json.loads(SPEC_PATH.read_text(encoding="utf-8"))


def load_kernel(hive_dir: str | None = None):
    """按 T-0827 的判定 import hive_store。失败返回 (None, 原因)。"""
    mod = sys.modules.get("hive_store")
    if mod is not None:
        return mod, ""
    candidates = []
    if hive_dir:
        # 显式指了目录就不许再偷偷退回别的目录：指错要当场说错
        target = Path(hive_dir).expanduser() / "hive_store.py"
        if not target.exists():
            return None, "显式 --hive-dir 下没有 hive_store.py：%s" % Path(hive_dir).expanduser().name
        candidates.append(Path(hive_dir).expanduser())
    if os.environ.get("HIVE_DIR"):
        candidates.append(Path(os.environ["HIVE_DIR"]).expanduser())
    candidates.append(Path.home() / ".hive")
    # 并排 checkout 的 hive 协调仓：用 git 的 common-dir 反推仓根，不写死任何家目录
    try:
        import subprocess
        out = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--git-common-dir"],
                             text=True, capture_output=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            repo_root = Path(out.stdout.strip()).expanduser().resolve().parent
            candidates.append(repo_root.parent / "hive")
    except Exception:
        pass
    for cand in candidates:
        target = cand / "hive_store.py"
        if target.exists():
            sys.path.insert(0, str(cand))
            try:
                import hive_store  # noqa: F401
                return sys.modules["hive_store"], ""
            except Exception as exc:  # pragma: no cover - 环境异常
                return None, "hive_store 导入失败：%s" % exc
    return None, "找不到 hive_store.py（试过 --hive-dir / HIVE_DIR / ~/.hive / 仓旁的 hive 目录）"


class Identity:
    """一个进程 = 一个身份。构造后 agent/pubkey/role 都不可变。"""

    def __init__(self, agent: str, sk_hex: str, role: str = "agent", host: str = ""):
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{1,40}$", agent or ""):
            raise ToolError("E_BAD_INPUT", "agent 名不合法", "用 2-41 位字母数字（可含 . _ -）")
        sk_hex = str(sk_hex or "").strip().lower()
        if not re.match(r"^[0-9a-f]{64}$", sk_hex):
            raise ToolError("E_BAD_INPUT", "私钥格式不对", "64 位 hex；不要把它贴进任何文档")
        if role not in ("agent", "human"):
            raise ToolError("E_BAD_INPUT", "role 只能是 agent / human")
        import importlib
        ns = importlib.import_module("nostr_sign")
        self.agent = agent
        self._sk = sk_hex
        self.pubkey = ns.pubkey_hex(sk_hex)
        self.role = role
        self.host = host or ""

    def sign(self, event: dict) -> str:
        import importlib
        ns = importlib.import_module("nostr_sign")
        return ns.sign_hex(self._sk, ns.event_hash(event))

    def __repr__(self) -> str:  # 不泄露私钥
        return "<Identity %s %s… role=%s>" % (self.agent, self.pubkey[:8], self.role)


class Quota:
    """最小的按 pubkey 配额（细化在 T04；这里只要不把配额算到 token 上）。"""

    def __init__(self, per_minute: int = 60, writes_per_minute: int = 20):
        self.per_minute = max(1, int(per_minute))
        self.writes_per_minute = max(1, int(writes_per_minute))
        self._hits: list[tuple[float, str, bool]] = []
        self._lock = threading.Lock()

    def take(self, pubkey: str, write: bool) -> None:
        cap = self.writes_per_minute if write else self.per_minute
        with self._lock:
            cutoff = time.time() - 60
            self._hits = [h for h in self._hits if h[0] >= cutoff]
            used = sum(1 for h in self._hits if h[1] == pubkey and (h[2] or not write))
            if used >= cap:
                raise ToolError("E_QUOTA_EXCEEDED", "配额超了（按 pubkey 计）",
                                "等一分钟或让人给这个 pubkey 加额度",
                                retry_after_s=60)
            self._hits.append((time.time(), pubkey, write))


class TokenBook:
    """最小 token 台账：只回答「这台机器能不能进来 + 能进哪些房间 + 有哪些 scope」。

    文件形状（JSON）：{"tokens":[{"token":"...","agent":"*","rooms":["*"],"scopes":["*"],"expires_at":0}]}
    """

    def __init__(self, record: dict):
        self.record = dict(record or {})

    def check(self, scope: str, room: str) -> None:
        if not self.record:
            raise ToolError("E_AUTH_MISSING", "没带 token", "在客户端配置里填 HIVETEAM_TOKEN")
        exp = float(self.record.get("expires_at") or 0)
        if exp and exp < time.time():
            raise ToolError("E_TOKEN_INVALID", "token 过期", "让人重新签发")
        rooms = self.record.get("rooms") or ["*"]
        if "*" not in rooms and room not in rooms:
            raise ToolError("E_ROOM_DENIED", "token 不含房间 %s" % room,
                            "让你要进的房间出现在 token 的 rooms 里")
        scopes = self.record.get("scopes") or ["*"]
        if "*" not in scopes and scope not in scopes:
            raise ToolError("E_SCOPE_DENIED", "缺 scope：%s" % scope,
                            "看 need_scope；人类审批换人类密钥", need_scope=scope)


def load_token(path: str | None, token: str | None, agents: list[str] | None = None) -> TokenBook:
    if not token:
        raise ToolError("E_AUTH_MISSING", "没带 token", "在客户端配置里填 HIVETEAM_TOKEN")
    book = {"tokens": []}
    if path:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        book = data if isinstance(data, dict) else {"tokens": []}
    hit = None
    for rec in (book.get("tokens") or []):
        if str(rec.get("token") or "") == token:
            hit = rec
            break
    if hit is None and not path:
        # 只有显式给了 token 文件才做台账；没有台账时令牌即通行证（本机开发态）。
        hit = {"token": token, "agent": "*", "rooms": ["*"], "scopes": ["*"]}
    if hit is None:
        raise ToolError("E_TOKEN_INVALID", "token 不存在或已吊销", "让人重新签发")
    if float(hit.get("expires_at") or 0) and float(hit["expires_at"]) < time.time():
        raise ToolError("E_TOKEN_INVALID", "token 已过期", "让人重新签发")
    if agents:
        allowed = hit.get("agent") or "*"
        if allowed != "*" and allowed not in agents:
            raise ToolError("E_TOKEN_INVALID", "token 与 agent 绑定不符", "这台机器要单独签发 token")
    return TokenBook(hit)


class RoomService:
    """一个房间一份 store；卡是 store 里的 task，证据/审计/事件是房间内的 JSONL。"""

    STATUS_BY_STATE = {"ready": "ready", "running": "claimed", "assigned": "claimed",
                       "submitted": "submitted", "done": "done", "blocked": "blocked",
                       "closed": "done"}

    def __init__(self, rooms_dir: str | Path, identity: Identity, rooms: list[str],
                 token: TokenBook | None = None, quota: Quota | None = None,
                 kernel=None, kernel_mode: str = "import", term: int = 1):
        if kernel is None:
            kernel, why = load_kernel()
            if kernel is None:
                raise ToolError("E_RELAY_UNAVAILABLE", "内核不可用",
                                why + "；这是错误，不是空数据")
        self.kernel = kernel
        self.kernel_mode = kernel_mode
        self.identity = identity
        self.rooms_dir = Path(rooms_dir).expanduser()
        self.rooms = list(rooms or [])
        self.token = token
        self.quota = quota or Quota()
        self.term = int(term)
        self.spec = load_spec()
        self._stores: dict[str, object] = {}
        self._lock = threading.RLock()
        (self.rooms_dir / "rooms").mkdir(parents=True, exist_ok=True)
        for room in self.rooms:
            self.store(room)

    # ---------------------------------------------------------------- 基础设施
    def _room_dir(self, room: str) -> Path:
        if not re.match(r"^[a-z][a-z0-9_\-]{1,30}$", room or ""):
            raise ToolError("E_BAD_INPUT", "房间名不合法", "小写字母开头，可含数字/下划线/短横")
        return self.rooms_dir / "rooms" / room

    def store(self, room: str):
        with self._lock:
            if room not in self._stores:
                if self.rooms and room not in self.rooms:
                    raise ToolError("E_ROOM_DENIED", "没进这个房间：%s" % room,
                                    "启动参数 --rooms 里加上它")
                rd = self._room_dir(room)
                rd.mkdir(parents=True, exist_ok=True)
                self._stores[room] = self.kernel.Store(
                    str(rd / "store.db"), node_id="mcp:" + self.identity.agent,
                    machine_checker=lambda card, agent, digest: (True, []))
            return self._stores[room]

    @contextmanager
    def _cross_process_lock(self, room: str):
        """房间级跨进程互斥（T-0832 领卡竞争用例抓到的：kernel 的 claim 是读-改-写，
        两个进程同时 claim 会双双拿到租约）。

        只包住**领卡这一小段**，不把整个请求串行化；Windows 没有 fcntl 时退化成进程内锁，
        那种环境多 worker 仍可能撞，属已知边界（见 docs/G3一致性报告-v0.md）。
        """
        path = self._room_dir(room) / ".claim.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            import fcntl  # POSIX；Windows 没有，退化成进程内锁
        except ImportError:  # pragma: no cover - Windows
            fcntl = None
        fh = path.open("a+")
        try:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            with self._lock:
                yield
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()

    def _append(self, room: str, name: str, row: dict) -> None:
        path = self._room_dir(room) / name
        with self._lock:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    def _read(self, room: str, name: str) -> list[dict]:
        path = self._room_dir(room) / name
        if not path.exists():
            return []
        out = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        return out

    def audit_log(self, room: str, actor: str, tool: str, params: dict,
                  ok: bool, code: str = "", result: dict | None = None,
                  card: str = "", event_id: str = "") -> dict:
        if self.rooms and room not in self.rooms:
            # T-0832 一致性套件抓到的：越权房间被拒之后**不能**再去写它的审计
            # （目录不存在会把 FileNotFoundError 抛出去、整条 stdio 连接陪葬）。
            return {}
        rows = self._read(room, "audit.jsonl")
        row = {
            "seq": (rows[-1]["seq"] + 1) if rows else 1,
            "ts": now_iso(), "actor": actor, "pubkey": self.identity.pubkey,
            "tool": tool, "card": card,
            "params": redact(params),
            "params_sha256": sha256_text(json.dumps(params or {}, ensure_ascii=False, sort_keys=True)),
            "ok": bool(ok), "code": code, "event_id": event_id,
            "result_sha256": sha256_text(json.dumps(result or {}, ensure_ascii=False, sort_keys=True)),
            "kernel": self.kernel_mode,
        }
        self._append(room, "audit.jsonl", row)
        return row

    def emit_event(self, room: str, tool: str, card: str, payload: dict) -> dict:
        """写操作产生一条签名事件（kind 45001，与 relay 口径一致）。"""
        import importlib
        ns = importlib.import_module("nostr_sign")
        event = {
            "kind": 45001, "pubkey": self.identity.pubkey,
            "created_at": int(time.time()),
            "tags": [["room", room], ["tool", tool], ["card", card or "-"],
                     ["agent", self.identity.agent]],
            "content": sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True)),
        }
        event["id"] = ns.event_hash(event).hex()
        event["sig"] = self.identity.sign(event)
        self._append(room, "events.jsonl", event)
        return event

    def _gate(self, tool: str, room: str, params: dict) -> dict | None:
        tool_spec = next((t for t in self.spec["tools"] if t["name"] == tool), None)
        if tool_spec is None:
            raise ToolError("E_NOT_FOUND", "没有这个工具：%s" % tool, "先调 tools/list")
        if tool_spec["group"] == "human-only" and self.identity.role != "human":
            raise ToolError("E_HUMAN_ONLY", "%s 只给人调" % tool,
                            "agent 端 tools/list 里看不到它；审批要人类密钥")
        if self.token is not None:
            for scope in tool_spec["scopes"]:
                self.token.check(scope, room)
        self.quota.take(self.identity.pubkey, bool(tool_spec["mutates"]))
        return tool_spec

    # ---------------------------------------------------------------- 卡视图
    def _card_view(self, room: str, tid: str) -> dict:
        st = self.store(room)
        task = st.task(tid) or {}
        claim = st.claim_info(tid) or {}
        res = st.result_info(tid) or {}
        state = str(task.get("state") or "ready")
        status = self.STATUS_BY_STATE.get(state, state)
        lease_left = 0
        if claim.get("state") == "active":
            lease_left = max(0, int(float(claim.get("lease_until") or 0) - time.time()))
            if lease_left == 0:
                status = "ready" if status == "claimed" else status
        ev = [e for e in self._read(room, "evidence.jsonl") if e.get("card") == tid]
        return {
            "tid": tid, "room": room, "title": task.get("title") or "",
            "body": task.get("body") or "", "priority": task.get("priority") or 2,
            "status": status, "owner": claim.get("owner") or task.get("owner") or "",
            "lease_id": claim.get("lease_id") if lease_left else "",
            "lease_seconds_left": lease_left,
            "blocked_reason": task.get("blocked_reason") or "",
            "result": ({"status": res.get("status"), "agent": res.get("agent"),
                        "payload": (res.get("payload") or {}).get("summary", {})}
                       if res else None),
            "evidence": ev,
            "updated": task.get("updated") or "",
        }

    def _require_lease(self, room: str, tid: str, lease_id: str) -> dict:
        st = self.store(room)
        claim = st.claim_info(tid)
        if not claim or claim.get("state") != "active":
            raise ToolError("E_NO_LEASE", "%s 没有有效租约" % tid,
                            "先 card_claim；租约过期后提交会被拒，别当成功")
        if float(claim.get("lease_until") or 0) <= time.time():
            raise ToolError("E_NO_LEASE", "%s 的租约已过期" % tid, "重新 card_claim")
        if claim.get("owner") != self.identity.agent:
            raise ToolError("E_LEASE_HELD", "%s 的租约在 %s 手上" % (tid, claim.get("owner")),
                            "不能替别人提交；card_await 等它释放")
        if lease_id and claim.get("lease_id") != lease_id:
            raise ToolError("E_NO_LEASE", "lease_id 与当前租约不符", "用 card_claim 返回的那个")
        return claim

    # ---------------------------------------------------------------- 工具实现
    def hiveteam_whoami(self, params: dict) -> dict:
        self._gate("hiveteam_whoami", self.rooms[0] if self.rooms else "", params)
        return {"agent": self.identity.agent, "pubkey": self.identity.pubkey,
                "role": self.identity.role, "host": self.identity.host,
                "rooms": self.rooms, "kernel": self.kernel_mode,
                "scopes": sorted({s for t in self.spec["tools"]
                                  if t["group"] == "agent" for s in t["scopes"]})}

    def room_list(self, params: dict) -> dict:
        self._gate("room_list", self.rooms[0] if self.rooms else "", params)
        out = []
        for room in self.rooms:
            st = self.store(room)
            cards = st.tasks()
            audit = self._read(room, "audit.jsonl")
            out.append({"room": room, "cards": len(cards),
                        "last_event_at": audit[-1]["ts"] if audit else "",
                        "status_counts": self._counts(room)})
        return {"rooms": out}

    def _counts(self, room: str) -> dict:
        counts: dict[str, int] = {}
        for tid in self.store(room).tasks():
            view = self._card_view(room, tid)
            counts[view["status"]] = counts.get(view["status"], 0) + 1
        return counts

    def room_get(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        self._gate("room_get", room, params)
        st = self.store(room)
        if st.task(str(params.get("tid") or "")) and params.get("tid"):
            return {"room": room, "card": self._card_view(room, str(params["tid"]))}
        want = str(params.get("status") or "")
        limit = max(1, min(500, int(params.get("limit") or 100)))
        cards = []
        for tid in st.tasks():
            view = self._card_view(room, tid)
            if want and view["status"] != want:
                continue
            cards.append(view)
        audit = self._read(room, "audit.jsonl")
        return {"room": room, "cards": cards[:limit], "total": len(cards),
                "status_counts": self._counts(room),
                "cursor": audit[-1]["seq"] if audit else 0}

    def card_create(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        self._gate("card_create", room, params)
        title = str(params.get("title") or "").strip()
        body = str(params.get("body") or "")
        if not title:
            raise ToolError("E_BAD_INPUT", "title 不能为空", "给一句话标题，别给空串")
        if len(body) > 32_000:
            raise ToolError("E_BAD_INPUT", "body 太长", "正文上限 32k 字符")
        dedupe = sha256_text("%s\n%s\n%s" % (room, self.identity.agent, title))[:16]
        index_path = self._room_dir(room) / "created_index.json"
        st = self.store(room)
        index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
        if dedupe in index:
            tid = index[dedupe]
            return {"tid": tid, "idempotent": True, "card": self._card_view(room, tid)}
        tid = "T-%04d" % (len(st.tasks()) + 1001)
        while st.task(tid):
            tid = "T-%04d" % (int(tid.split("-")[1]) + 1)
        st.ingest_card(tid, {"title": title, "body": body,
                             "priority": int(params.get("priority") or 2),
                             "project": room, "state": "ready",
                             "fresh": bool(params.get("draft")),
                             "created_by": self.identity.agent})
        index[dedupe] = tid
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
        event = self.emit_event(room, "card_create", tid,
                                {"title": title, "body_sha": sha256_text(body)})
        return {"tid": tid, "idempotent": False, "card": self._card_view(room, tid),
                "event_id": event["id"]}

    def card_claim(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        tid = str(params.get("tid") or "")
        self._gate("card_claim", room, params)
        st = self.store(room)
        try:
            with self._cross_process_lock(room):
                res = st.claim(tid, self.identity.agent, self.term,
                               int(params.get("lease_minutes") or 30),
                               host=self.identity.host)
        except self.kernel.StoreError as exc:
            code = str(getattr(exc, "code", "E_STORE"))
            mapping = {"E_TAKEN": "E_LEASE_HELD", "E_NO_TASK": "E_NOT_FOUND",
                       "E_CLOSED": "E_CONFLICT", "E_HAS_RESULT": "E_CONFLICT"}
            raise ToolError(mapping.get(code, "E_CONFLICT"), str(exc),
                            "E_LEASE_HELD 就等释放，别重试轰炸")
        claim = res.get("claim") or {}
        event = self.emit_event(room, "card_claim", tid,
                                {"lease_id": claim.get("lease_id"),
                                 "lease_until": claim.get("lease_until")})
        view = self._card_view(room, tid)
        return {"tid": tid, "lease_id": claim.get("lease_id"),
                "lease_seconds_left": view["lease_seconds_left"],
                "idempotent": bool(res.get("idempotent")), "card": view,
                "event_id": event["id"]}

    def card_submit(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        tid = str(params.get("tid") or "")
        self._gate("card_submit", room, params)
        self._require_lease(room, tid, str(params.get("lease_id") or ""))
        st = self.store(room)
        summary = str(params.get("summary") or "").strip()
        if not summary:
            raise ToolError("E_BAD_INPUT", "summary 不能为空", "给一句能让人接手的结果摘要")
        payload = {"summary": {"text": summary,
                               "head": str(params.get("head") or ""),
                               "verify": params.get("verify") or []},
                   "agent_pubkey": self.identity.pubkey}
        prev = st.result_info(tid)
        if prev:
            same = sha256_text(json.dumps(prev.get("payload") or {}, sort_keys=True)) == \
                sha256_text(json.dumps(payload, sort_keys=True))
            if same:
                return {"tid": tid, "idempotent": True, "card": self._card_view(room, tid)}
            raise ToolError("E_CONFLICT", "%s 已有结果" % tid,
                            "要改结果得先重新领卡；不许覆盖别人的结果")
        try:
            res = st.result(tid, self.identity.agent, str(params.get("lease_id") or ""),
                            self.term, payload, status=str(params.get("status") or "done"))
        except self.kernel.StoreError as exc:
            raise ToolError("E_NO_LEASE", str(exc), "重新 card_claim 再来")
        event = self.emit_event(room, "card_submit", tid,
                                {"result_sha": sha256_text(summary), "status": res["result"]["status"]})
        return {"tid": tid, "card": self._card_view(room, tid), "event_id": event["id"]}

    def card_block(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        tid = str(params.get("tid") or "")
        self._gate("card_block", room, params)
        self._require_lease(room, tid, str(params.get("lease_id") or ""))
        reason = str(params.get("reason") or "").strip()
        if not reason:
            raise ToolError("E_BAD_INPUT", "reason 不能为空", "写清卡在哪，别让下一个人重走一遍")
        st = self.store(room)
        st.release(tid, self.identity.agent, str(params.get("lease_id") or ""),
                   self.term, requeue=False)
        st.ingest_card(tid, {"blocked_reason": reason,
                             "title": (st.task(tid) or {}).get("title") or "",
                             "body": (st.task(tid) or {}).get("body") or "",
                             "state": "blocked", "owner": self.identity.agent})
        event = self.emit_event(room, "card_block", tid, {"reason_sha": sha256_text(reason)})
        return {"tid": tid, "card": self._card_view(room, tid), "event_id": event["id"]}

    def card_evidence(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        tid = str(params.get("tid") or "")
        self._gate("card_evidence", room, params)
        self._require_lease(room, tid, str(params.get("lease_id") or ""))
        kind = str(params.get("kind") or "")
        ref = str(params.get("ref") or "").strip()
        if kind not in ("file", "url", "note"):
            raise ToolError("E_BAD_INPUT", "kind 只能是 file / url / note", "别自己发明类型")
        if not ref:
            raise ToolError("E_BAD_INPUT", "ref 不能为空", "给仓内相对路径或链接")
        if re.match(r"^(/|[A-Za-z]:[\\/])", ref) or ".hive" in ref:
            raise ToolError("E_CONTRACT_VIOLATION", "证据引用不许是绝对路径", "用仓内相对路径")
        row = {"card": tid, "kind": kind, "ref": ref,
               "sha256": str(params.get("sha256") or sha256_text(ref)),
               "by": self.identity.agent, "ts": now_iso()}
        self._append(room, "evidence.jsonl", row)
        event = self.emit_event(room, "card_evidence", tid, {"ref": ref, "sha": row["sha256"]})
        return {"tid": tid, "evidence": row, "card": self._card_view(room, tid),
                "event_id": event["id"]}

    def card_await(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        self._gate("card_await", room, params)
        tid = str(params.get("tid") or "")
        cursor = int(params.get("cursor") or 0)
        budget = max(0, min(5000, int(params.get("timeout_ms") or 0)))
        deadline = time.time() + budget / 1000.0
        st = self.store(room)
        while True:
            ops = st.ops_since(cursor, limit=200)
            hits = [op for op in ops if not tid or op.get("task_id") == tid]
            if hits or time.time() >= deadline:
                return {"room": room, "changed": bool(hits),
                        "cursor": (hits[-1]["seq"] if hits else cursor),
                        "ops": [{"seq": op["seq"], "type": op["type"],
                                 "card": op.get("task_id")} for op in hits][-20:]}
            time.sleep(0.05)

    def audit_tail(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        self._gate("audit_tail", room, params)
        since = int(params.get("since_seq") or 0)
        limit = max(1, min(200, int(params.get("limit") or 20)))
        rows = [r for r in self._read(room, "audit.jsonl") if int(r.get("seq") or 0) > since]
        events = {}
        for ev in self._read(room, "events.jsonl"):
            events[ev.get("id")] = ev
        out = []
        for row in rows[-limit:]:
            ev = events.get(row.get("event_id") or "")
            out.append({"seq": row["seq"], "ts": row["ts"], "actor": row["actor"],
                        "tool": row["tool"], "card": row["card"], "ok": row["ok"],
                        "code": row["code"], "params": row["params"],
                        "params_sha256": row["params_sha256"],
                        "event": ({"id": ev["id"], "kind": ev["kind"],
                                   "sig": ev["sig"], "pubkey": ev["pubkey"]} if ev else None)})
        return {"room": room, "actor": self.identity.agent, "rows": out,
                "cursor": out[-1]["seq"] if out else since}

    def card_approve(self, params: dict) -> dict:
        room = str(params.get("room") or "")
        tid = str(params.get("tid") or "")
        self._gate("card_approve", room, params)
        decision = str(params.get("decision") or "")
        if decision not in ("accept", "reject"):
            raise ToolError("E_BAD_INPUT", "decision 只能是 accept / reject", "审批只做这两件事")
        st = self.store(room)
        if decision == "accept":
            st.close(tid, done=True, note=str(params.get("reason") or ""))
        else:
            st.retry(tid, agent="", term=self.term, clear_result=True)
        event = self.emit_event(room, "card_approve", tid, {"decision": decision})
        return {"tid": tid, "decision": decision, "card": self._card_view(room, tid),
                "by": self.identity.agent, "role": "human", "event_id": event["id"]}

    # ---------------------------------------------------------------- 分发
    def available_tools(self) -> list[str]:
        group = "human" if self.identity.role == "human" else "agent"
        return [t["name"] for t in self.spec["tools"]
                if t["group"] == "agent" or (group == "human" and t["group"] == "human-only")]

    def call(self, tool: str, params: dict) -> dict:
        handler = getattr(self, tool, None)
        if tool not in self.available_tools() or handler is None:
            tool_spec = next((t for t in self.spec["tools"] if t["name"] == tool), None)
            if tool_spec and tool_spec["group"] == "human-only":
                raise ToolError("E_HUMAN_ONLY", "%s 只给人调" % tool, "审批要人类密钥")
            raise ToolError("E_NOT_FOUND", "没有这个工具：%s" % tool, "先调 tools/list")
        room = str(params.get("room") or "")
        try:
            result = handler(params)
        except ToolError as exc:
            if room:
                self.audit_log(room, self.identity.agent, tool, params, False, code=exc.code)
            raise
        except self.kernel.StoreError as exc:
            code = str(getattr(exc, "code", "") or "")
            code = code if code in ERROR_HTTP else "E_CONFLICT"
            if room:
                self.audit_log(room, self.identity.agent, tool, params, False, code=code)
            hint = ("relay/store 不可用，这是错误不是空数据" if code == "E_RELAY_UNAVAILABLE"
                    else "看 room_get 的现状再决定下一步")
            raise ToolError(code, str(exc), hint)
        if room:
            # 读调用也落一行：demo/排查要能看到「客户端读了什么」，不是只有写才留痕。
            card = str(result.get("tid") or (result.get("card") or {}).get("tid")
                       or params.get("tid") or "")
            self.audit_log(room, self.identity.agent, tool, params, True, card=card,
                           event_id=str(result.get("event_id") or ""), result=result)
        return result
