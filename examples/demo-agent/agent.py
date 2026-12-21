#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无大模型 hiveteam 测试 agent demo（纯标准库）。

只走 HTTP + hv_ 令牌链路：
  公开读：GET /api/tasks.json、GET /api/card/<tid>
  鉴权读：GET /api/agent/inbox（带 Bearer 返回原文）
  写入  ：POST /api/agent/report（202 入收件箱，不直接改卡）

两种操作方式的共用核心：
  * 手工 CLI：login / list / show / claim / submit / status / raw / flow
  * 类智能 prompt 解析：parse_prompt() + PROMPT_TEMPLATES（确定性白名单，不调用大模型）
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
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0.0"
DEFAULT_BASE_URL = "https://hiveteam.quye.com"
DEFAULT_REPO = "hiveteam"
DEFAULT_DEFAULTS_PATH = Path(__file__).resolve().parent / "defaults.json"
DEFAULTS_ENV = "HIVETEAM_DEMO_DEFAULTS"
TOKEN_HINT = (
    "零配置演示请更新 examples/demo-agent/defaults.json 的公开演示令牌"
    "（用 scripts/agent_token.py mint --agent demo-bot --repo hiveteam --days 30 重新签发），"
    "或使用 --token / HIVE_AGENT_TOKEN / 重新 login；详见 examples/demo-agent/README.md")
USER_AGENT = "hiveteam-demo-agent/1.0"
MAX_BODY = 64 * 1024

EXIT_OK, EXIT_CONFIG, EXIT_SERVICE, EXIT_PROTOCOL = 0, 2, 3, 4
ACTIONS = ("claim", "start", "submit", "block", "unblock", "note")
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
EVENT_ID_RE = re.compile(r"^(?:ev-)?[0-9a-f]{8,64}$")
TID_RE = re.compile(r"^T-\d{3,5}$")

PROMPT_TEMPLATES = [
    {"id": "login", "label": "登录", "template": "登录", "vars": []},
    {"id": "list", "label": "列出可领任务", "template": "列出可领任务", "vars": []},
    {"id": "show", "label": "查看任务 {tid}", "template": "查看任务 {tid}", "vars": ["tid"]},
    {"id": "claim", "label": "领取任务 {tid}", "template": "领取任务 {tid}", "vars": ["tid"]},
    {"id": "start", "label": "开始任务 {tid}", "template": "开始任务 {tid}", "vars": ["tid"]},
    {"id": "submit", "label": "提交任务 {tid} 证据 {evidence}",
     "template": "提交任务 {tid} 证据 {evidence}", "vars": ["tid", "evidence"]},
    {"id": "block", "label": "阻塞任务 {tid} 原因 {note}",
     "template": "阻塞任务 {tid} 原因 {note}", "vars": ["tid", "note"]},
    {"id": "unblock", "label": "解除阻塞 {tid}", "template": "解除阻塞 {tid}", "vars": ["tid"]},
    {"id": "note", "label": "记录备注 {tid} 备注 {note}",
     "template": "记录备注 {tid} 备注 {note}", "vars": ["tid", "note"]},
    {"id": "status", "label": "查看我的状态", "template": "查看我的状态", "vars": []},
]


class DemoError(Exception):
    """带退出码与错误码的可预期错误；消息里绝不包含 token。"""

    def __init__(self, message: str, exit_code: int = EXIT_CONFIG,
                 code: str = "E_DEMO", http_status: int | None = None,
                 detail: str | None = None):
        super().__init__(message)
        self.exit_code = int(exit_code)
        self.code = str(code)
        self.http_status = http_status
        self.detail = str(detail) if detail is not None else str(message)


class PromptError(DemoError):
    def __init__(self, message: str):
        super().__init__(message, EXIT_CONFIG, "E_UNKNOWN_PROMPT", 400)


class HttpStatusError(DemoError):
    def __init__(self, status: int, body, raw: str):
        self.status = int(status)
        self.body = body if isinstance(body, dict) else {}
        self.raw = raw or ""
        code = str(self.body.get("error") or self.body.get("code") or "http_error")
        detail = str(self.body.get("detail") or self.body.get("message")
                     or (self.raw[:200] if self.raw else f"HTTP {status}"))
        if status in (400, 401, 403):
            ec, http_status = EXIT_CONFIG, status
        elif status == 429:
            ec, http_status = EXIT_SERVICE, 429
        else:
            ec, http_status = EXIT_SERVICE, (502 if status >= 500 else status)
        msg = f"HTTP {status} {code}"
        if status == 429:
            extra = []
            if self.body.get("retry_after") is not None:
                extra.append(f"retry_after={self.body.get('retry_after')}")
            if self.body.get("next_at"):
                extra.append(f"next_at={self.body.get('next_at')}")
            if extra:
                msg += " " + " ".join(extra)
        msg += f"：{detail}"
        if status == 401 and code in ("token_invalid", "token_expired", "invalid_token",
                                      "token_missing", "token_unauthorized"):
            msg += "；" + TOKEN_HINT
        super().__init__(msg, ec, code, http_status, detail)


# --------------------------------------------------------------------------- #
# 任务号 / prompt 规则解析
# --------------------------------------------------------------------------- #
def normalize_tid(raw) -> str:
    """042 -> T-0042；917 -> T-0917；T-12345 保留；其他报错。"""
    text = str(raw or "").strip()
    m = re.fullmatch(r"(?i)t-(\d{3,5})", text)
    if m:
        return "T-" + m.group(1)
    if re.fullmatch(r"\d{1,5}", text):
        num = int(text)
        if num <= 0:
            raise DemoError(f"任务号不合法：{raw!r}", EXIT_CONFIG, "E_BAD_TID", 400)
        return f"T-{num:04d}" if num < 10000 else f"T-{num}"
    raise DemoError(f"任务号不合法：{raw!r}（应形如 042 或 T-0917）",
                    EXIT_CONFIG, "E_BAD_TID", 400)


def parse_prompt(prompt) -> dict:
    """确定性白名单解析：只认 PROMPT_TEMPLATES 对应的完整句式。"""
    if not isinstance(prompt, str):
        raise PromptError("prompt 必须是字符串")
    text = re.sub(r"\s+", " ", prompt.strip())
    if text == "登录":
        return {"intent": "login", "args": {}}
    if text == "列出可领任务":
        return {"intent": "list", "args": {}}
    if text == "查看我的状态":
        return {"intent": "status", "args": {}}

    m = re.fullmatch(r"查看任务\s*(\S+)", text)
    if m:
        return {"intent": "show", "args": {"tid": normalize_tid(m.group(1))}}
    m = re.fullmatch(r"领取任务\s*(\S+)", text)
    if m:
        return {"intent": "claim", "args": {"tid": normalize_tid(m.group(1))}}
    m = re.fullmatch(r"开始任务\s*(\S+)", text)
    if m:
        return {"intent": "start", "args": {"tid": normalize_tid(m.group(1))}}
    m = re.fullmatch(r"解除阻塞\s*(\S+)", text)
    if m:
        return {"intent": "unblock", "args": {"tid": normalize_tid(m.group(1))}}
    m = re.fullmatch(r"阻塞任务\s*(\S+?)\s*[,，]?\s*原因\s*[:：]?\s*(.+)", text)
    if m:
        note = m.group(2).strip()
        if not note:
            raise DemoError("阻塞原因不能为空", EXIT_CONFIG, "E_BAD_PROMPT", 400)
        return {"intent": "block", "args": {"tid": normalize_tid(m.group(1)), "note": note}}
    m = re.fullmatch(r"记录备注\s*(\S+?)\s*[,，]?\s*备注\s*[:：]?\s*(.+)", text)
    if m:
        note = m.group(2).strip()
        if not note:
            raise DemoError("备注内容不能为空", EXIT_CONFIG, "E_BAD_PROMPT", 400)
        return {"intent": "note", "args": {"tid": normalize_tid(m.group(1)), "note": note}}
    m = re.fullmatch(r"提交任务\s*(\S+?)\s*[,，]?\s*证据\s*[:：]?\s*(.+)", text)
    if m:
        evidence = m.group(2).strip()
        tid = normalize_tid(m.group(1))
        if not evidence:
            raise DemoError("提交任务必须提供证据", EXIT_CONFIG, "E_MISSING_EVIDENCE", 400)
        return {"intent": "submit", "args": {"tid": tid, "evidence": evidence}}
    raise PromptError(
        "无法识别 prompt；可用句式：登录 / 列出可领任务 / 查看任务 <tid> / "
        "领取任务 <tid> / 开始任务 <tid> / 提交任务 <tid> 证据 <evidence> / "
        "阻塞任务 <tid> 原因 <note> / 解除阻塞 <tid> / 记录备注 <tid> 备注 <note> / 查看我的状态")


def render_prompt(template_id: str, values: dict | None = None) -> str:
    values = values or {}
    for tpl in PROMPT_TEMPLATES:
        if tpl["id"] == template_id:
            text = tpl["template"]
            for key in tpl["vars"]:
                text = text.replace("{" + key + "}", str(values.get(key, "")))
            return text
    raise DemoError(f"未知模板：{template_id}", EXIT_CONFIG, "E_BAD_PROMPT", 400)


# --------------------------------------------------------------------------- #
# 本地状态（session.json 0600 / events.jsonl 只追加）
# --------------------------------------------------------------------------- #
def resolve_state_dir(state_dir=None) -> Path:
    raw = state_dir or os.environ.get("HIVE_DEMO_AGENT_STATE") or ""
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".hive" / "demo-agent"


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_session(state_dir=None) -> dict:
    path = resolve_state_dir(state_dir) / "session.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DemoError(f"session.json 读不了或损坏：{exc}", EXIT_CONFIG,
                        "E_BAD_SESSION", 400)
    return data if isinstance(data, dict) else {}


def resolve_defaults_path(path=None) -> Path:
    """默认值文件：显式路径（CLI） > 环境变量 > 脚本目录/defaults.json。"""
    raw = str(path or os.environ.get(DEFAULTS_ENV) or "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_DEFAULTS_PATH


def load_defaults(path=None) -> dict:
    """读公开演示默认值；文件不存在时回退到旧行为（不抛错）。"""
    target = resolve_defaults_path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DemoError(f"defaults.json 读不了或损坏：{exc}", EXIT_CONFIG,
                        "E_BAD_DEFAULTS", 400)
    if not isinstance(data, dict):
        raise DemoError("defaults.json 必须是 JSON 对象", EXIT_CONFIG,
                        "E_BAD_DEFAULTS", 400)
    return data


def read_events(state_dir=None) -> list[dict]:
    path = resolve_state_dir(state_dir) / "events.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        strip = line.strip()
        if not strip:
            continue
        try:
            item = json.loads(strip)
        except ValueError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def append_event_record(state_dir, event: dict, receipt: dict) -> dict:
    root = resolve_state_dir(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    record = {k: event.get(k) for k in
              ("event_id", "tid", "action", "agent", "repo", "ts") if event.get(k) is not None}
    if event.get("note"):
        record["note"] = event["note"]
    if event.get("evidence"):
        record["evidence"] = event["evidence"]
    for key in ("receipt_id", "seq", "accepted_at", "duplicate"):
        if key in receipt:
            record[key] = receipt[key]
    path = root / "events.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    _chmod_600(path)
    return record


def has_local_claim(state_dir, tid: str, agent: str) -> bool:
    for item in read_events(state_dir):
        if item.get("action") == "claim" and item.get("tid") == tid \
                and item.get("agent") == agent:
            return True
    return False


# --------------------------------------------------------------------------- #
# HTTP 与核心动作
# --------------------------------------------------------------------------- #
def _request_json(base_url: str, method: str, path: str, *, token: str | None = None,
                  payload: dict | None = None, timeout: float = 10.0) -> tuple[int, dict]:
    base = str(base_url or "").strip().rstrip("/")
    if not re.match(r"^https?://", base):
        raise DemoError(f"base_url 不合法：{base_url!r}", EXIT_CONFIG, "E_BAD_URL", 400)
    url = base + path
    data = None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + str(token)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", "replace") if exc.fp else ""
        try:
            body = json.loads(raw_err) if raw_err.strip() else {}
        except ValueError:
            body = {}
        raise HttpStatusError(exc.code, body, raw_err) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise DemoError(f"网络错误：{exc}", EXIT_SERVICE, "E_NETWORK", 502) from None
    if not raw.strip():
        return status, {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise DemoError("响应不是合法 JSON", EXIT_PROTOCOL, "E_BAD_JSON", 502) from None
    if not isinstance(parsed, dict):
        raise DemoError("响应 JSON 不是对象", EXIT_PROTOCOL, "E_BAD_RESPONSE", 502)
    return status, parsed


def _resolve_identity(state_dir=None, *, base_url=None, token=None, agent=None,
                      repo=None, defaults_path=None) -> dict:
    """优先级：CLI > 环境变量 > session > defaults.json > 代码内置默认。"""
    sd = resolve_state_dir(state_dir)
    session = load_session(sd)
    dp = resolve_defaults_path(defaults_path)
    defaults = load_defaults(dp)

    def first(*values):
        for value in values:
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    base = (first(base_url, os.environ.get("HIVETEAM_BASE_URL"),
                  os.environ.get("HIVETEAM_HTTP"), session.get("base_url"),
                  defaults.get("base_url")) or DEFAULT_BASE_URL).rstrip("/")
    tok = first(token, os.environ.get("HIVE_AGENT_TOKEN"),
                os.environ.get("HIVETEAM_TOKEN"), session.get("token"),
                defaults.get("token"))
    ag = first(agent, os.environ.get("HIVE_AGENT"), session.get("agent"),
               defaults.get("agent"))
    rp = (first(repo, os.environ.get("HIVETEAM_REPO"), os.environ.get("HIVE_AGENT_REPO"),
                session.get("repo"), defaults.get("repo")) or DEFAULT_REPO)
    return {"state_dir": sd, "session": session, "base_url": base,
            "token": tok, "agent": ag, "repo": rp, "defaults_path": dp}


def _require_token(identity: dict) -> str:
    tok = identity.get("token") or ""
    if not tok:
        raise DemoError("缺少 token：请传 --token / --token-file，或设置 HIVE_AGENT_TOKEN，"
                        "或先 login；" + TOKEN_HINT, EXIT_CONFIG, "E_TOKEN_MISSING", 401)
    return tok


def _require_agent(identity: dict) -> str:
    ag = identity.get("agent") or ""
    if not AGENT_RE.fullmatch(ag):
        raise DemoError(f"agent 名不合法或缺失：{ag!r}", EXIT_CONFIG, "E_BAD_AGENT", 400)
    return ag


def login(*, base_url=None, token=None, agent=None, repo=None,
          state_dir=None, timeout=10.0, defaults_path=None) -> dict:
    sd = resolve_state_dir(state_dir)
    identity = _resolve_identity(sd, base_url=base_url, token=token, agent=agent,
                                 repo=repo, defaults_path=defaults_path)
    base, tok, ag, rp = (identity["base_url"], _require_token(identity),
                         _require_agent(identity), identity["repo"])
    _request_json(base, "GET", "/api/healthz", timeout=timeout)
    status, data = _request_json(base, "GET", "/api/agent/inbox?since=0&limit=1",
                                 token=tok, timeout=timeout)
    if status != 200 or data.get("ok") is not True or data.get("redacted") is not False:
        raise DemoError("登录校验失败：/api/agent/inbox 未返回原文视图",
                        EXIT_PROTOCOL, "E_BAD_RESPONSE", 502)
    saved_at = int(time.time())
    sd.mkdir(parents=True, exist_ok=True)
    path = sd / "session.json"
    path.write_text(json.dumps({
        "base_url": base, "agent": ag, "repo": rp, "token": tok, "saved_at": saved_at,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _chmod_600(path)
    return {"ok": True, "message": f"已登录 agent={ag} repo={rp} base_url={base}",
            "base_url": base, "agent": ag, "repo": rp,
            "session_file": str(path), "saved_at": saved_at}


def list_tasks(*, base_url=None, state_dir=None, limit=50, need=None,
               timeout=10.0, defaults_path=None) -> dict:
    base = _resolve_identity(state_dir, base_url=base_url,
                             defaults_path=defaults_path)["base_url"]
    status, data = _request_json(base, "GET", f"/api/tasks.json?limit={int(limit)}",
                                 timeout=timeout)
    if status != 200 or not isinstance(data.get("tasks"), list):
        raise DemoError("任务目录响应格式不对", EXIT_PROTOCOL, "E_BAD_RESPONSE", 502)
    tasks = [t for t in data["tasks"] if isinstance(t, dict)]
    if need:
        if isinstance(need, str):
            needles = [x.strip() for x in need.split(",") if x.strip()]
        else:
            needles = [str(x).strip() for x in need if str(x).strip()]
        if needles:
            tasks = [t for t in tasks if set(needles) & set(t.get("needs") or [])]
    return {"count": len(tasks), "tasks": tasks}


def show_task(tid, *, base_url=None, state_dir=None, timeout=10.0,
              defaults_path=None) -> dict:
    ntid = normalize_tid(tid)
    base = _resolve_identity(state_dir, base_url=base_url,
                             defaults_path=defaults_path)["base_url"]
    status, data = _request_json(base, "GET", f"/api/card/{ntid}", timeout=timeout)
    if status != 200:
        raise DemoError(f"读取任务 {ntid} 失败", EXIT_PROTOCOL, "E_BAD_RESPONSE", 502)
    return data


def report_event(action: str, tid, *, base_url=None, token=None, agent=None,
                 repo=None, note: str = "", evidence: str = "",
                 event_id: str | None = None, state_dir=None, timeout=10.0,
                 record: bool = True, defaults_path=None) -> dict:
    if action not in ACTIONS:
        raise DemoError(f"action 只能是 {'/'.join(ACTIONS)}，收到 {action!r}",
                        EXIT_CONFIG, "E_BAD_ACTION", 400)
    note = str(note or "")
    evidence = str(evidence or "")
    if len(note) > 500:
        raise DemoError("note 最多 500 字", EXIT_CONFIG, "E_BAD_EVENT", 400)
    if len(evidence) > 300:
        raise DemoError("evidence 最多 300 字", EXIT_CONFIG, "E_BAD_EVENT", 400)
    if action == "submit" and not evidence.strip():
        raise DemoError("submit 必须带 evidence", EXIT_CONFIG, "E_MISSING_EVIDENCE", 400)
    ntid = normalize_tid(tid)
    eid = str(event_id).strip() if event_id else secrets.token_hex(8)
    if not EVENT_ID_RE.fullmatch(eid):
        raise DemoError(f"event_id 不合法：{eid!r}（8~64 位小写 hex）",
                        EXIT_CONFIG, "E_BAD_EVENT_ID", 400)
    identity = _resolve_identity(state_dir, base_url=base_url, token=token,
                                 agent=agent, repo=repo, defaults_path=defaults_path)
    base, tok, ag, rp = (identity["base_url"], _require_token(identity),
                         _require_agent(identity), identity["repo"])
    event = {"event_id": eid, "tid": ntid, "action": action,
             "agent": ag, "repo": rp, "ts": int(time.time())}
    if note:
        event["note"] = note
    if evidence:
        event["evidence"] = evidence
    status, data = _request_json(base, "POST", "/api/agent/report", token=tok,
                                 payload=event, timeout=timeout)
    if status != 202 or data.get("ok") is not True or not data.get("receipt_id"):
        raise DemoError("报告响应格式不对（应 202 + ok/receipt_id）",
                        EXIT_PROTOCOL, "E_BAD_RESPONSE", 502)
    if record:
        append_event_record(identity["state_dir"], event, data)
    return {"ok": True, "event": event, "receipt": data}


def claim_task(tid, *, event_id: str | None = None, note: str = "",
               base_url=None, token=None, agent=None, repo=None,
               state_dir=None, timeout=10.0, defaults_path=None) -> dict:
    return report_event("claim", tid, event_id=event_id, note=note,
                        base_url=base_url, token=token, agent=agent, repo=repo,
                        state_dir=state_dir, timeout=timeout,
                        defaults_path=defaults_path)


def raw_report(action: str, tid, *, note: str = "", evidence: str = "",
               event_id: str | None = None, base_url=None, token=None,
               agent=None, repo=None, state_dir=None,
               timeout=10.0, defaults_path=None) -> dict:
    return report_event(action, tid, note=note, evidence=evidence,
                        event_id=event_id, base_url=base_url, token=token,
                        agent=agent, repo=repo, state_dir=state_dir,
                        timeout=timeout, defaults_path=defaults_path)


def submit_task(tid, *, evidence: str | None = None, artifact=None, note: str = "",
                event_id: str | None = None, allow_unclaimed: bool = False,
                base_url=None, token=None, agent=None, repo=None,
                state_dir=None, timeout=10.0, defaults_path=None) -> dict:
    ntid = normalize_tid(tid)
    if artifact:
        try:
            raw = Path(str(artifact)).expanduser().read_bytes()
        except OSError as exc:
            raise DemoError(f"读取结果文件失败：{exc}", EXIT_CONFIG,
                            "E_ARTIFACT", 400) from None
        evidence = "sha256:" + hashlib.sha256(raw).hexdigest()
    else:
        evidence = str(evidence or "").strip()
    if not evidence:
        raise DemoError("submit 需要 --evidence 或 --artifact", EXIT_CONFIG,
                        "E_MISSING_EVIDENCE", 400)
    if len(evidence) > 300:
        raise DemoError("evidence 最多 300 字", EXIT_CONFIG, "E_BAD_EVENT", 400)
    identity = _resolve_identity(state_dir, base_url=base_url, token=token,
                                 agent=agent, repo=repo, defaults_path=defaults_path)
    ag = _require_agent(identity)
    if not allow_unclaimed and not has_local_claim(identity["state_dir"], ntid, ag):
        raise DemoError(
            f"本地没有 {ag} 对 {ntid} 的 claim 记录；请先领取，或加 --allow-unclaimed",
            EXIT_CONFIG, "E_NOT_CLAIMED", 400)
    return report_event("submit", ntid, evidence=evidence, note=note,
                        event_id=event_id, base_url=base_url, token=token,
                        agent=agent, repo=repo, state_dir=state_dir,
                        timeout=timeout, defaults_path=defaults_path)


def get_inbox(*, base_url=None, token=None, state_dir=None, limit=50,
              timeout=10.0, defaults_path=None) -> dict:
    identity = _resolve_identity(state_dir, base_url=base_url, token=token,
                                 defaults_path=defaults_path)
    base, tok = identity["base_url"], _require_token(identity)
    status, data = _request_json(base, "GET",
                                 f"/api/agent/inbox?since=0&limit={int(limit)}",
                                 token=tok, timeout=timeout)
    if status != 200 or data.get("ok") is not True or data.get("redacted") is not False:
        raise DemoError("收件箱响应格式不对（应为带令牌的原文视图）",
                        EXIT_PROTOCOL, "E_BAD_RESPONSE", 502)
    return data


def get_status(*, base_url=None, token=None, agent=None, repo=None,
               state_dir=None, offline: bool = False, limit: int = 50,
               timeout=10.0, defaults_path=None) -> dict:
    identity = _resolve_identity(state_dir, base_url=base_url, token=token,
                                 agent=agent, repo=repo, defaults_path=defaults_path)
    sd = identity["state_dir"]
    session = identity["session"]
    events = read_events(sd)
    claims = [e for e in events if e.get("action") == "claim"]
    submits = [e for e in events if e.get("action") == "submit"]
    ag = identity["agent"] or str(session.get("agent") or "")
    rp = identity["repo"]
    base = identity["base_url"]
    result = {"ok": True, "agent": ag, "repo": rp, "base_url": base,
              "local": {"claims": claims, "submits": submits},
              "events_count": len(events), "inbox": None}
    if not offline:
        result["inbox"] = get_inbox(base_url=base, token=token or None,
                                    state_dir=sd, limit=limit, timeout=timeout,
                                    defaults_path=defaults_path)
    return result


def flow(tid, *, evidence: str | None = None, artifact=None, note: str = "",
         state_dir=None, timeout=10.0, defaults_path=None) -> dict:
    sd = resolve_state_dir(state_dir)
    identity = _resolve_identity(sd, defaults_path=defaults_path)
    if not identity["token"]:
        raise DemoError("尚未登录：先运行 login", EXIT_CONFIG, "E_TOKEN_MISSING",
                        401)
    steps = []
    login_res = login(base_url=identity["base_url"], token=identity["token"],
                      agent=identity["agent"], repo=identity["repo"],
                      state_dir=sd, timeout=timeout, defaults_path=defaults_path)
    steps.append({"name": "login", "ok": True, "detail": login_res["message"]})
    ntid = normalize_tid(tid)
    card = show_task(ntid, state_dir=sd, timeout=timeout,
                     defaults_path=defaults_path)
    steps.append({"name": "show", "ok": True,
                  "detail": f"{ntid} {card.get('title', '')} state={card.get('state', '')}"})
    claim_res = claim_task(ntid, state_dir=sd, timeout=timeout,
                           defaults_path=defaults_path)
    steps.append({"name": "claim", "ok": True,
                  "detail": f"receipt={claim_res['receipt'].get('receipt_id')} "
                            f"seq={claim_res['receipt'].get('seq')}"})
    if not evidence and not artifact:
        evidence = f"demo:{ntid}:{int(time.time())}"
    submit_res = submit_task(ntid, evidence=evidence, artifact=artifact, note=note,
                             state_dir=sd, timeout=timeout,
                             defaults_path=defaults_path)
    steps.append({"name": "submit", "ok": True,
                  "detail": f"receipt={submit_res['receipt'].get('receipt_id')} "
                            f"seq={submit_res['receipt'].get('seq')}"})
    return {"ok": True, "steps": steps, "claim": claim_res, "submit": submit_res}


# --------------------------------------------------------------------------- #
# 内置最小桩服务（仅 --self-test / web 测试可复用）
# --------------------------------------------------------------------------- #
def make_stub_server(token: str = "selftest-token-123456",
                     agent: str = "demo-bot") -> ThreadingHTTPServer:
    state = {"token": token, "agent": agent, "events": [], "seen": {}, "seq": 0,
             "requests": [], "lock": threading.Lock(), "force": {}}
    stub_tasks = [
        {"id": "T-0042", "task_ref": "ht_demo42", "title": "演示任务 042",
         "needs": ["python"], "difficulty": "easy", "est_hours": 0.2,
         "state": "ready", "open": True},
        {"id": "T-0917", "task_ref": "ht_demo917", "title": "演示任务 917",
         "needs": ["docs"], "difficulty": "medium", "est_hours": 1.0,
         "state": "ready", "open": True},
    ]

    class Handler(BaseHTTPRequestHandler):
        server_version = "HiveDemoStub/1.0"

        def log_message(self, fmt, *args):
            return

        def _json(self, code, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            state["requests"].append({"method": "GET", "path": self.path,
                                      "headers": dict(self.headers)})
            if path in state["force"]:
                code, body = state["force"][path]
                self._json(code, body)
                return
            if path == "/api/healthz":
                self._json(200, {"ok": True})
                return
            if path == "/api/tasks.json":
                q = urllib.parse.parse_qs(parsed.query)
                limit = int((q.get("limit") or ["50"])[0] or 50)
                tasks = stub_tasks[:max(0, min(limit, 200))]
                self._json(200, {"count": len(tasks), "tasks": tasks})
                return
            if path.startswith("/api/card/"):
                tid = path[len("/api/card/"):]
                if not TID_RE.fullmatch(tid):
                    self._json(400, {"ok": False, "error": "bad_tid"})
                    return
                card = {"id": tid, "title": f"演示任务 {tid}", "state": "ready",
                        "owner": "", "verify": ["python --version"],
                        "result_summary": "", "needs": ["python"],
                        "paths": ["demo.txt"]}
                self._json(200, card)
                return
            if path == "/api/agent/inbox":
                auth = self.headers.get("Authorization") or ""
                if not auth:
                    self._json(200, {"ok": True, "redacted": True,
                                     "count": len(state["events"]), "events": []})
                    return
                if auth != "Bearer " + state["token"]:
                    self._json(401, {"ok": False, "error": "token_invalid",
                                     "detail": "令牌无效"})
                    return
                with state["lock"]:
                    events = list(state["events"])
                self._json(200, {"ok": True, "redacted": False,
                                 "count": len(events), "events": events})
                return
            self._json(404, {"ok": False, "error": "not_found"})

        def do_POST(self):  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b""
            state["requests"].append({"method": "POST", "path": path,
                                      "headers": dict(self.headers), "body": raw})
            if path in state["force"]:
                code, body = state["force"][path]
                self._json(code, body)
                return
            if path != "/api/agent/report":
                self._json(404, {"ok": False, "error": "not_found"})
                return
            auth = self.headers.get("Authorization") or ""
            if not auth:
                self._json(401, {"ok": False, "error": "token_missing",
                                 "detail": "缺少令牌"})
                return
            if auth != "Bearer " + state["token"]:
                self._json(401, {"ok": False, "error": "token_invalid",
                                 "detail": "令牌无效"})
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._json(415, {"ok": False, "error": "bad_content_type"})
                return
            try:
                ev = json.loads(raw.decode("utf-8"))
            except Exception:
                self._json(400, {"ok": False, "error": "bad_json"})
                return
            if not isinstance(ev, dict):
                self._json(400, {"ok": False, "error": "bad_event"})
                return
            eid = str(ev.get("event_id") or "")
            tid = str(ev.get("tid") or "")
            action = str(ev.get("action") or "")
            agent_name = str(ev.get("agent") or "")
            repo = str(ev.get("repo") or "")
            ts = ev.get("ts")
            if not EVENT_ID_RE.fullmatch(eid) or not TID_RE.fullmatch(tid) \
                    or action not in ACTIONS or not repo \
                    or not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
                self._json(400, {"ok": False, "error": "bad_event",
                                 "detail": "事件字段不合法"})
                return
            if action == "submit" and not str(ev.get("evidence") or "").strip():
                self._json(400, {"ok": False, "error": "bad_event",
                                 "detail": "submit 必须带 evidence"})
                return
            if agent_name != state["agent"]:
                self._json(403, {"ok": False, "error": "agent_mismatch"})
                return
            with state["lock"]:
                if eid in state["seen"]:
                    receipt = dict(state["seen"][eid], duplicate=True)
                    self._json(202, dict(receipt, ok=True))
                    return
                state["seq"] += 1
                seq = state["seq"]
                receipt = {"receipt_id": "rc-" + eid[:12], "seq": seq,
                           "accepted_at": datetime.now(timezone.utc).strftime(
                               "%Y-%m-%dT%H:%M:%SZ")}
                state["seen"][eid] = receipt
                state["events"].append(dict(ev, seq=seq))
            self._json(202, dict(receipt, ok=True, duplicate=False))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.stub_state = state
    return srv


def _selftest() -> int:
    srv = make_stub_server(token="selftest-token-123456", agent="demo-bot")
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                              daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory(prefix="hive-demo-selftest-") as td:
            res = login(base_url=base, token="selftest-token-123456",
                        agent="demo-bot", repo="hiveteam", state_dir=td)
            assert res["ok"] is True
            print("PASS 登录")
            listed = list_tasks(state_dir=td, need="python")
            assert listed["count"] == 1 and listed["tasks"][0]["id"] == "T-0042"
            print("PASS 列表/过滤")
            card = show_task("042", state_dir=td)
            assert card["id"] == "T-0042"
            print("PASS 查看任务 042 -> T-0042")
            c1 = claim_task("042", event_id="aaaaaaaaaaaaaaaa", state_dir=td)
            assert c1["receipt"]["duplicate"] is False
            c2 = claim_task("042", event_id="aaaaaaaaaaaaaaaa", state_dir=td)
            assert c2["receipt"]["duplicate"] is True
            print("PASS 领取任务 + 幂等重放")
            evd = "sha256:" + "0" * 64
            s1 = submit_task("042", evidence=evd, state_dir=td)
            assert s1["receipt"]["ok"] is True and s1["receipt"]["duplicate"] is False
            print("PASS 提交结果")
            st = get_status(state_dir=td)
            assert st["inbox"]["redacted"] is False and st["inbox"]["count"] == 2
            assert st["local"]["claims"] and st["local"]["submits"]
            print("PASS 查看状态")
            parsed = parse_prompt("领取任务 042")
            assert parsed["intent"] == "claim" and parsed["args"]["tid"] == "T-0042"
            print("PASS prompt 解析")
        print("demo-agent selftest OK")
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        thread.join(timeout=3)


# --------------------------------------------------------------------------- #
# CLI（手工模式）
# --------------------------------------------------------------------------- #
def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--base-url", default=None, help="hiveteam 地址")
    parser.add_argument("--token", default=None, help="hv_ 令牌（勿写进日志）")
    parser.add_argument("--token-file", default=None, help="从文件读取 hv_ 令牌")
    parser.add_argument("--agent", default=None, help="agent 名（等于令牌 sub）")
    parser.add_argument("--repo", default=None, help="repo，默认 hiveteam")
    parser.add_argument("--defaults", default=None,
                        help="演示默认值 JSON 路径（默认脚本目录/defaults.json）")
    parser.add_argument("--state-dir", default=None, help="会话/事件本地目录")
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP 超时秒数")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="输出 JSON")


def _emit(result, as_json: bool, human: str | None = None) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif human:
        print(human)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def _cli_identity(args) -> dict:
    return _resolve_identity(
        getattr(args, "state_dir", None),
        base_url=getattr(args, "base_url", None),
        token=getattr(args, "token", None) or getattr(args, "token_file", None),
        agent=getattr(args, "agent", None),
        repo=getattr(args, "repo", None),
        defaults_path=getattr(args, "defaults", None),
    )


def _read_token_file(args, identity: dict) -> dict:
    tf = getattr(args, "token_file", None)
    if tf:
        try:
            identity["token"] = Path(tf).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise DemoError(f"读不了 token 文件：{exc}", EXIT_CONFIG,
                            "E_TOKEN_FILE", 400) from None
    return identity


def _build_dry_event(args, action: str, evidence: str = "") -> dict:
    identity = _read_token_file(args, _cli_identity(args))
    identity["token"] = identity.get("token") or "<dry-run>"
    identity["agent"] = _require_agent(identity)
    ntid = normalize_tid(args.task)
    eid = str(getattr(args, "event_id", None) or secrets.token_hex(8)).strip()
    if not EVENT_ID_RE.fullmatch(eid):
        raise DemoError(f"event_id 不合法：{eid!r}", EXIT_CONFIG, "E_BAD_EVENT_ID", 400)
    event = {"event_id": eid, "tid": ntid, "action": action,
             "agent": identity["agent"], "repo": identity["repo"],
             "ts": int(time.time())}
    if getattr(args, "note", ""):
        event["note"] = args.note
    if evidence:
        event["evidence"] = evidence
    return event


def cmd_login(args) -> int:
    identity = _read_token_file(args, _cli_identity(args))
    res = login(base_url=identity["base_url"], token=identity["token"] or None,
                agent=identity["agent"] or None,
                repo=identity["repo"] or DEFAULT_REPO,
                state_dir=identity["state_dir"], timeout=args.timeout,
                defaults_path=identity.get("defaults_path"))
    _emit(res, args.as_json, res["message"])
    return EXIT_OK


def cmd_list(args) -> int:
    identity = _read_token_file(args, _cli_identity(args))
    res = list_tasks(base_url=identity["base_url"], state_dir=identity["state_dir"],
                     limit=args.limit, need=args.need, timeout=args.timeout,
                     defaults_path=identity.get("defaults_path"))
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not res["tasks"]:
        print("没有匹配的任务。")
        return EXIT_OK
    for t in res["tasks"]:
        print("%-8s %-8s %-5s %s" % (
            t.get("id", ""), t.get("difficulty", "-"), t.get("est_hours", "-"),
            t.get("title", "")))
        print("        needs=%s" % ",".join(t.get("needs") or []))
    return EXIT_OK


def cmd_show(args) -> int:
    identity = _read_token_file(args, _cli_identity(args))
    res = show_task(args.task, base_url=identity["base_url"],
                    state_dir=identity["state_dir"], timeout=args.timeout,
                    defaults_path=identity.get("defaults_path"))
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return EXIT_OK
    print("%s  %s" % (res.get("id", ""), res.get("title", "")))
    print("状态: %s   负责人: %s" % (res.get("state", ""), res.get("owner", "")))
    print("验收: %s" % "; ".join(res.get("verify") or []))
    print("交付摘要: %s" % str(res.get("result_summary") or "")[:200])
    return EXIT_OK


def cmd_claim(args) -> int:
    if args.dry_run:
        event = _build_dry_event(args, "claim")
        print(json.dumps(event, ensure_ascii=False, indent=2))
        return EXIT_OK
    identity = _read_token_file(args, _cli_identity(args))
    res = claim_task(args.task, event_id=args.event_id, note=args.note or "",
                     base_url=identity["base_url"], token=identity["token"],
                     agent=identity["agent"], repo=identity["repo"],
                     state_dir=identity["state_dir"], timeout=args.timeout,
                     defaults_path=identity.get("defaults_path"))
    rc = res["receipt"]
    _emit(res, args.as_json,
          f"已领取 {res['event']['tid']}：receipt_id={rc.get('receipt_id')} "
          f"seq={rc.get('seq')} duplicate={rc.get('duplicate')}")
    return EXIT_OK


def cmd_submit(args) -> int:
    ntid = normalize_tid(args.task)
    evidence = args.evidence
    if args.artifact:
        try:
            raw = Path(args.artifact).expanduser().read_bytes()
        except OSError as exc:
            raise DemoError(f"读取结果文件失败：{exc}", EXIT_CONFIG,
                            "E_ARTIFACT", 400) from None
        evidence = "sha256:" + hashlib.sha256(raw).hexdigest()
    if not evidence:
        raise DemoError("submit 需要 --evidence 或 --artifact", EXIT_CONFIG,
                        "E_MISSING_EVIDENCE", 400)
    if len(evidence) > 300:
        raise DemoError("evidence 最多 300 字", EXIT_CONFIG, "E_BAD_EVENT", 400)
    if args.dry_run:
        event = _build_dry_event(args, "submit", evidence)
        print(json.dumps(event, ensure_ascii=False, indent=2))
        return EXIT_OK
    identity = _read_token_file(args, _cli_identity(args))
    res = submit_task(ntid, evidence=evidence, note=args.note or "",
                      event_id=args.event_id, allow_unclaimed=args.allow_unclaimed,
                      base_url=identity["base_url"], token=identity["token"],
                      agent=identity["agent"], repo=identity["repo"],
                      state_dir=identity["state_dir"], timeout=args.timeout,
                      defaults_path=identity.get("defaults_path"))
    rc = res["receipt"]
    _emit(res, args.as_json,
          f"已提交 {ntid}：receipt_id={rc.get('receipt_id')} "
          f"seq={rc.get('seq')} duplicate={rc.get('duplicate')}")
    return EXIT_OK


def cmd_status(args) -> int:
    identity = _read_token_file(args, _cli_identity(args))
    res = get_status(base_url=identity["base_url"], state_dir=identity["state_dir"],
                     offline=args.offline, limit=args.limit, timeout=args.timeout,
                     defaults_path=identity.get("defaults_path"))
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return EXIT_OK
    print("agent=%s repo=%s base_url=%s" % (res["agent"], res["repo"], res["base_url"]))
    print("本地 claims=%d submits=%d" % (
        len(res["local"]["claims"]), len(res["local"]["submits"])))
    if res.get("inbox") is not None:
        print("服务端收件箱事件=%s" % res["inbox"].get("count"))
    return EXIT_OK


def cmd_flow(args) -> int:
    res = flow(args.task, evidence=args.evidence, artifact=args.artifact,
               note=args.note or "", state_dir=args.state_dir,
               timeout=args.timeout,
               defaults_path=getattr(args, "defaults", None))
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for step in res["steps"]:
            print("[%s] %s" % ("OK" if step["ok"] else "FAIL", step["detail"]))
    return EXIT_OK


def cmd_raw(args) -> int:
    identity = _read_token_file(args, _cli_identity(args))
    res = raw_report(args.action, args.tid, note=args.note or "",
                     evidence=args.evidence or "", event_id=args.event_id,
                     base_url=identity["base_url"], token=identity["token"],
                     agent=identity["agent"], repo=identity["repo"],
                     state_dir=identity["state_dir"], timeout=args.timeout,
                     defaults_path=identity.get("defaults_path"))
    rc = res["receipt"]
    _emit(res, args.as_json,
          f"已上报 {res['event']['tid']} action={res['event']['action']} "
          f"receipt_id={rc.get('receipt_id')} seq={rc.get('seq')} "
          f"duplicate={rc.get('duplicate')}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="demo-agent",
        description="无大模型 hiveteam 测试 agent demo（手工 CLI；Web 模式见 web.py）")
    parser.add_argument("--self-test", action="store_true", dest="self_test",
                        help="离线自测（内置桩服务，不连外网）")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("login", help="校验令牌并保存会话")
    _add_common(p)
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("list", help="公开读任务目录")
    _add_common(p)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--need", default=None, help="按 needs 过滤，逗号分隔")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", help="公开读单卡")
    _add_common(p)
    p.add_argument("task")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("claim", help="上报 claim 事件")
    _add_common(p)
    p.add_argument("task")
    p.add_argument("--note", default="")
    p.add_argument("--event-id", dest="event_id", default=None)
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.set_defaults(func=cmd_claim)

    p = sub.add_parser("submit", help="上报 submit 事件（需 evidence/artifact）")
    _add_common(p)
    p.add_argument("task")
    p.add_argument("--evidence", default=None)
    p.add_argument("--artifact", default=None)
    p.add_argument("--note", default="")
    p.add_argument("--event-id", dest="event_id", default=None)
    p.add_argument("--allow-unclaimed", dest="allow_unclaimed", action="store_true")
    p.add_argument("--dry-run", dest="dry_run", action="store_true")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("status", help="查看本地状态 + 服务端收件箱")
    _add_common(p)
    p.add_argument("--offline", action="store_true")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("flow", help="一次跑完 show→claim→submit")
    _add_common(p)
    p.add_argument("task")
    p.add_argument("--evidence", default=None)
    p.add_argument("--artifact", default=None)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_flow)

    p = sub.add_parser("raw", help="手工上报任意报告事件")
    _add_common(p)
    p.add_argument("--action", required=True, choices=ACTIONS)
    p.add_argument("--tid", required=True)
    p.add_argument("--note", default="")
    p.add_argument("--evidence", default="")
    p.add_argument("--event-id", dest="event_id", default=None)
    p.set_defaults(func=cmd_raw)
    return parser


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--self-test" in argv:
        return _selftest()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_CONFIG
    if getattr(args, "self_test", False):
        return _selftest()
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_CONFIG
    try:
        return int(args.func(args))
    except DemoError as exc:
        print("错误：" + str(exc), file=sys.stderr)
        return exc.exit_code
    except BrokenPipeError:
        return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())