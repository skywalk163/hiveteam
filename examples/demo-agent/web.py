#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""demo-agent 本地 Web UI：类智能 prompt 按钮模式 + 手工模式（纯标准库）。

启动：
    python examples/demo-agent/web.py --port 8765 --state-dir ~/.hive/demo-agent

默认只监听 127.0.0.1。类智能模式的按钮只是把固定句式的 prompt 发给 /api/prompt，
后端用 agent.parse_prompt() 的白名单规则解析并调用同一套核心函数；不调用大模型。
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import agent as core  # noqa: E402

MAX_BODY = 64 * 1024


def html_escape(text) -> str:
    return html.escape(str(text), quote=True)


INDEX_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HiveTeam Demo Agent</title>
<style>
body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 18px; color: #222; }
h1 { font-size: 20px; margin: 0 0 12px; }
h2 { font-size: 16px; margin: 12px 0 8px; }
.panel { border: 1px solid #ddd; border-radius: 8px; padding: 12px; margin-bottom: 12px; }
label { display: inline-block; margin: 4px 10px 4px 0; font-size: 13px; }
input, select { padding: 5px 7px; border: 1px solid #bbb; border-radius: 4px; font-size: 13px; }
button { padding: 6px 10px; margin: 4px 6px 4px 0; border: 1px solid #888; border-radius: 5px;
         background: #f6f6f6; cursor: pointer; font-size: 13px; }
button:hover { background: #e9e9e9; }
#prompt-buttons button { background: #eef5ff; border-color: #7aa7d9; }
pre { background: #f7f7f7; border: 1px solid #e2e2e2; border-radius: 6px; padding: 10px;
      min-height: 60px; max-height: 320px; overflow: auto; font-size: 12px; white-space: pre-wrap; }
.tabs button.active { background: #333; color: #fff; }
.hint { color: #666; font-size: 12px; }
</style>
</head>
<body>
<h1>HiveTeam Demo Agent（无大模型）</h1>

<div class="panel" id="login-panel">
  <strong>登录 / 连接</strong>
  <div>
    <label>base_url <input id="login-base-url" size="30" value="__DEFAULT_BASE_URL__" placeholder="如 127.0.0.1:8099"></label>
    <label>token <input id="login-token" type="password" size="28" value="__DEFAULT_TOKEN__" placeholder="hv_..."></label>
  </div>
  <div>
    <label>agent <input id="login-agent" size="12" value="__DEFAULT_AGENT__" placeholder="demo-bot"></label>
    <label>repo <input id="login-repo" size="10" value="__DEFAULT_REPO__"></label>
    <button type="button" onclick="doLogin()">校验登录</button>
    <span class="hint">默认值为公开演示凭据（仅 demo-bot / 仅 hiveteam，30 天轮换，勿用于生产）；token 只提交给本地后端，不会回显在页面上</span>
  </div>
</div>

<div class="tabs">
  <button type="button" id="tab-btn-smart" class="active" onclick="showTab('smart')">类智能模式</button>
  <button type="button" id="tab-btn-manual" onclick="showTab('manual')">手工模式</button>
</div>

<section id="tab-smart" class="panel">
  <h2>类智能模式：按钮里就是一句 prompt</h2>
  <div>
    <label>任务号 <input id="tid-input" size="12" placeholder="如 042 或 T-0917"></label>
    <label>证据 <input id="evidence-input" size="28" placeholder="提交结果证据"></label>
    <label>备注/原因 <input id="note-input" size="24" placeholder="阻塞原因或备注"></label>
  </div>
  <div id="prompt-buttons"></div>
  <div>
    <label>自由 prompt <input id="free-prompt" size="36" placeholder="领取任务 042"></label>
    <button type="button" onclick="sendFreePrompt()">发送自由 prompt</button>
  </div>
  <pre id="smart-output">等待操作…</pre>
</section>

<section id="tab-manual" class="panel" style="display:none">
  <h2>手工模式：逐步填字段，看原始请求/响应</h2>
  <div>
    <label>任务号 <input id="m-tid" size="12" placeholder="042 或 T-0917"></label>
    <label>动作
      <select id="m-action">
        <option value="claim">claim</option>
        <option value="start">start</option>
        <option value="submit">submit</option>
        <option value="block">block</option>
        <option value="unblock">unblock</option>
        <option value="note">note</option>
      </select>
    </label>
    <label>备注 <input id="m-note" size="20" placeholder="note / 原因"></label>
    <label>证据 <input id="m-evidence" size="24" placeholder="submit 必填"></label>
    <label>事件ID <input id="m-event-id" size="18" placeholder="可选 hex"></label>
  </div>
  <div>
    <button type="button" onclick="sendReport()">发送事件</button>
    <button type="button" onclick="manualOp('list')">读取任务列表</button>
    <button type="button" onclick="manualOp('show')">读取单张卡</button>
    <button type="button" onclick="manualOp('inbox')">读取收件箱</button>
    <button type="button" onclick="manualOp('status')">读取本地状态</button>
  </div>
  <pre id="manual-output">等待操作…</pre>
</section>

<script>
const PROMPT_TEMPLATES = __TEMPLATES__;
const TID_RE = /^(?:T-\\d{3,5}|\\d{1,5})$/i;

function byId(id) { return document.getElementById(id); }

function showTab(name) {
  byId('tab-smart').style.display = name === 'smart' ? '' : 'none';
  byId('tab-manual').style.display = name === 'manual' ? '' : 'none';
  byId('tab-btn-smart').className = name === 'smart' ? 'active' : '';
  byId('tab-btn-manual').className = name === 'manual' ? 'active' : '';
}

function values() {
  return {
    tid: byId('tid-input').value.trim(),
    evidence: byId('evidence-input').value.trim(),
    note: byId('note-input').value.trim()
  };
}

function fillTemplate(tpl, vals) {
  let out = tpl.template;
  for (const key of tpl.vars) {
    const value = vals[key] || '';
    out = out.split('{' + key + '}').join(value || ('{' + key + '}'));
  }
  return out;
}

function showSmart(obj) {
  byId('smart-output').textContent = JSON.stringify(obj, null, 2);
}

function showManual(obj) {
  byId('manual-output').textContent = JSON.stringify(obj, null, 2);
}

function renderButtons() {
  const box = byId('prompt-buttons');
  box.textContent = '';
  const vals = values();
  for (const tpl of PROMPT_TEMPLATES) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = fillTemplate(tpl, vals);
    btn.dataset.template = tpl.template;
    btn.dataset.id = tpl.id;
    btn.onclick = () => {
      const cur = values();
      const missing = tpl.vars.filter(k => !cur[k]);
      if (missing.length) {
        showSmart({ok: false, error: 'E_MISSING_VAR', detail: '请先填写：' + missing.join(', ')});
        return;
      }
      sendPrompt(fillTemplate(tpl, cur));
    };
    box.appendChild(btn);
  }
}

function loginCreds() {
  return {
    base_url: byId('login-base-url').value.trim(),
    token: byId('login-token').value.trim(),
    agent: byId('login-agent').value.trim(),
    repo: byId('login-repo').value.trim() || 'hiveteam'
  };
}

async function postJson(path, payload) {
  const resp = await fetch(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  let data;
  try { data = await resp.json(); }
  catch (e) { data = {ok: false, error: 'E_BAD_RESPONSE', detail: '响应不是 JSON'}; }
  return {status: resp.status, data: data};
}

async function doLogin() {
  const creds = loginCreds();
  const out = await postJson('/api/manual', Object.assign({op: 'login'}, creds));
  byId('manual-output').textContent = JSON.stringify(out, null, 2);
  byId('smart-output').textContent = JSON.stringify(out, null, 2);
  showTab('manual');
}

async function sendPrompt(prompt) {
  const creds = loginCreds();
  const out = await postJson('/api/prompt', Object.assign({prompt: prompt}, creds));
  showSmart({status: out.status, prompt: prompt, response: out.data});
}

function sendFreePrompt() {
  const text = byId('free-prompt').value.trim();
  if (!text) {
    showSmart({ok: false, error: 'E_EMPTY_PROMPT', detail: '请输入 prompt'});
    return;
  }
  sendPrompt(text);
}

async function sendReport() {
  const creds = loginCreds();
  const out = await postJson('/api/manual', Object.assign({
    op: 'report',
    tid: byId('m-tid').value.trim(),
    action: byId('m-action').value,
    note: byId('m-note').value.trim(),
    evidence: byId('m-evidence').value.trim(),
    event_id: byId('m-event-id').value.trim()
  }, creds));
  showManual(out);
}

async function manualOp(op) {
  const creds = loginCreds();
  const payload = Object.assign({op: op}, creds);
  if (op === 'show') payload.tid = byId('m-tid').value.trim();
  if (op === 'list') { payload.limit = 50; }
  if (op === 'status') { payload.offline = false; }
  const out = await postJson('/api/manual', payload);
  showManual(out);
}

for (const id of ['tid-input', 'evidence-input', 'note-input']) {
  byId(id).addEventListener('input', renderButtons);
}
renderButtons();
</script>
</body>
</html>
"""


def render_index_html(*, defaults_path=None, state_dir=None) -> str:
    """登录区四项预填：session 的 base_url/agent/repo 优先，其余取 defaults.json。"""
    defaults = core.load_defaults(defaults_path)
    session = core.load_session(state_dir)

    def first(*values):
        for value in values:
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    values = {
        "__TEMPLATES__": json.dumps(core.PROMPT_TEMPLATES, ensure_ascii=False),
        "__DEFAULT_BASE_URL__": html_escape(first(
            session.get("base_url"), defaults.get("base_url"), core.DEFAULT_BASE_URL)),
        "__DEFAULT_TOKEN__": html_escape(first(defaults.get("token"))),
        "__DEFAULT_AGENT__": html_escape(first(
            session.get("agent"), defaults.get("agent"), "demo-bot")),
        "__DEFAULT_REPO__": html_escape(first(
            session.get("repo"), defaults.get("repo"), core.DEFAULT_REPO)),
    }
    out = INDEX_HTML_TEMPLATE
    for key, value in values.items():
        out = out.replace(key, value)
    return out


def _mask_token(value) -> str:
    if not value:
        return ""
    s = str(value)
    if len(s) <= 6:
        return "<redacted>"
    return s[:3] + "***<redacted>"


def dispatch_prompt(prompt: str, *, state_dir=None, timeout: float = 10.0,
                    credentials: dict | None = None, default_base_url=None,
                    defaults_path=None) -> dict:
    """类智能模式：固定规则解析 prompt -> 核心函数；返回步骤与结果。"""
    parsed = core.parse_prompt(prompt)
    intent = parsed["intent"]
    args = dict(parsed.get("args") or {})
    creds = credentials or {}
    base_url = creds.get("base_url") or default_base_url or None
    tok = creds.get("token") or None
    ag_name = creds.get("agent") or None
    rp_name = creds.get("repo") or None
    sd = core.resolve_state_dir(state_dir)
    steps = []

    if intent == "login":
        res = core.login(
            base_url=base_url,
            token=tok,
            agent=ag_name,
            repo=rp_name,
            state_dir=sd, timeout=timeout, defaults_path=defaults_path)
        steps.append({"name": "login", "ok": True, "detail": res.get("message", "")})
        return {"ok": True, "prompt": prompt, "intent": intent, "args": args,
                "steps": steps, "result": res}

    if intent == "list":
        res = core.list_tasks(base_url=base_url, state_dir=sd, timeout=timeout,
                              defaults_path=defaults_path)
        steps.append({"name": "list", "ok": True,
                      "detail": f"返回 {res.get('count', 0)} 张任务"})
    elif intent == "show":
        res = core.show_task(args["tid"], base_url=base_url, state_dir=sd,
                             timeout=timeout, defaults_path=defaults_path)
        steps.append({"name": "show", "ok": True,
                      "detail": f"{args['tid']} state={res.get('state', '')}"})
    elif intent == "status":
        res = core.get_status(base_url=base_url, token=tok, agent=ag_name,
                              repo=rp_name, state_dir=sd, timeout=timeout,
                              defaults_path=defaults_path)
        steps.append({"name": "status", "ok": True,
                      "detail": f"本地事件 {res.get('events_count', 0)} 条"})
    elif intent == "submit":
        res = core.submit_task(args["tid"], evidence=args.get("evidence"),
                               note=args.get("note", ""), allow_unclaimed=False,
                               base_url=base_url, token=tok, agent=ag_name,
                               repo=rp_name, state_dir=sd, timeout=timeout,
                               defaults_path=defaults_path)
        rc = res.get("receipt") or {}
        steps.append({"name": "submit", "ok": True,
                      "detail": f"{args['tid']} receipt={rc.get('receipt_id')}"})
    elif intent in ("claim", "start", "block", "unblock", "note"):
        res = core.raw_report(intent, args["tid"], note=args.get("note", ""),
                              evidence=args.get("evidence", ""),
                              base_url=base_url, token=tok, agent=ag_name,
                              repo=rp_name, state_dir=sd, timeout=timeout,
                              defaults_path=defaults_path)
        rc = res.get("receipt") or {}
        steps.append({"name": intent, "ok": True,
                      "detail": f"{args['tid']} receipt={rc.get('receipt_id')}"})
    else:  # pragma: no cover - parse_prompt 已限定
        raise core.DemoError(f"不支持的 intent：{intent}", core.EXIT_CONFIG,
                             "E_UNKNOWN_PROMPT", 400)
    return {"ok": True, "prompt": prompt, "intent": intent, "args": args,
            "steps": steps, "result": res}


def handle_manual(payload: dict, *, state_dir=None, timeout: float = 10.0,
                  default_base_url=None, defaults_path=None) -> dict:
    """手工模式：每个 op 只做一步，返回脱敏请求与原始响应。"""
    if not isinstance(payload, dict):
        raise core.DemoError("请求体必须是 JSON 对象", core.EXIT_CONFIG,
                             "E_BAD_REQUEST", 400)
    op = str(payload.get("op") or "").strip()
    sd = core.resolve_state_dir(state_dir)
    base_url = payload.get("base_url") or default_base_url or None
    tok = payload.get("token") or None
    ag_name = payload.get("agent") or None
    rp_name = payload.get("repo") or None
    if op == "login":
        res = core.login(
            base_url=payload.get("base_url") or default_base_url or None,
            token=tok,
            agent=ag_name,
            repo=rp_name,
            state_dir=sd, timeout=timeout, defaults_path=defaults_path)
        req = {"op": "login", "base_url": payload.get("base_url") or "",
               "token": "<redacted>", "agent": payload.get("agent") or "",
               "repo": rp_name or core.DEFAULT_REPO}
        return {"ok": True, "op": op, "request": req, "response": res}
    if op == "list":
        limit = int(payload.get("limit") or 50)
        need = payload.get("need")
        res = core.list_tasks(base_url=base_url, state_dir=sd, limit=limit,
                              need=need, timeout=timeout,
                              defaults_path=defaults_path)
        return {"ok": True, "op": op,
                "request": {"op": op, "limit": limit, "need": need}, "response": res}
    if op == "show":
        tid = payload.get("tid")
        res = core.show_task(tid, base_url=base_url, state_dir=sd, timeout=timeout,
                             defaults_path=defaults_path)
        return {"ok": True, "op": op, "request": {"op": op, "tid": tid},
                "response": res}
    if op == "report":
        action = payload.get("action")
        tid = payload.get("tid")
        note = payload.get("note") or ""
        evidence = payload.get("evidence") or ""
        event_id = payload.get("event_id") or None
        res = core.raw_report(action, tid, note=note, evidence=evidence,
                              event_id=event_id, base_url=base_url,
                              token=tok, agent=ag_name, repo=rp_name,
                              state_dir=sd, timeout=timeout,
                              defaults_path=defaults_path)
        req = {"op": op, "tid": res["event"].get("tid"),
               "action": res["event"].get("action"),
               "note": note, "evidence": evidence, "event_id": event_id or "",
               "authorization": "<redacted>"}
        return {"ok": True, "op": op, "request": req, "response": res}
    if op == "status":
        res = core.get_status(base_url=base_url, token=tok, agent=ag_name,
                              repo=rp_name, state_dir=sd,
                              offline=bool(payload.get("offline")),
                              timeout=timeout, defaults_path=defaults_path)
        return {"ok": True, "op": op,
                "request": {"op": op, "offline": bool(payload.get("offline"))},
                "response": res}
    if op == "inbox":
        res = core.get_inbox(base_url=base_url, token=tok, state_dir=sd,
                             timeout=timeout, defaults_path=defaults_path)
        return {"ok": True, "op": op, "request": {"op": op}, "response": res}
    raise core.DemoError(f"未知 op：{op!r}", core.EXIT_CONFIG, "E_BAD_OP", 400)


class DemoHandler(BaseHTTPRequestHandler):
    server_version = "HiveDemoAgent/1.0"

    def log_message(self, fmt, *args):
        # 不打访问日志，避免任何请求头/令牌进入日志
        return

    def _send_bytes(self, code: int, data: bytes, ctype: str) -> None:
        self.send_response(int(code))
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code: int, obj) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, raw, "application/json; charset=utf-8")

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            page = render_index_html(
                state_dir=getattr(self.server, "state_dir", None),
                defaults_path=getattr(self.server, "defaults_path", None))
            self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self._send_json(404, {"ok": False, "error": "not_found",
                              "detail": "没有这个路径"})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/api/prompt", "/api/manual"):
            self._send_json(404, {"ok": False, "error": "not_found",
                                  "detail": "没有这个接口"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._send_json(415, {"ok": False, "error": "bad_content_type",
                                  "detail": "Content-Type 必须是 application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "bad_request",
                                  "detail": "缺少请求体"})
            return
        if length > MAX_BODY:
            self._send_json(413, {"ok": False, "error": "body_too_large",
                                  "detail": "body 超过 64KB"})
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"ok": False, "error": "bad_json",
                                  "detail": "body 不是合法 JSON"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "bad_request",
                                  "detail": "body 必须是 JSON 对象"})
            return
        try:
            if path == "/api/prompt":
                prompt = payload.get("prompt")
                if not isinstance(prompt, str) or not prompt.strip():
                    raise core.DemoError("缺少 prompt", core.EXIT_CONFIG,
                                         "E_BAD_PROMPT", 400)
                creds = {k: payload.get(k) for k in
                         ("base_url", "token", "agent", "repo") if payload.get(k)}
                result = dispatch_prompt(
                    prompt, state_dir=getattr(self.server, "state_dir", None),
                    timeout=getattr(self.server, "timeout", 10.0),
                    credentials=creds,
                    default_base_url=getattr(self.server, "base_url", None),
                    defaults_path=getattr(self.server, "defaults_path", None))
            else:
                result = handle_manual(
                    payload, state_dir=getattr(self.server, "state_dir", None),
                    timeout=getattr(self.server, "timeout", 10.0),
                    default_base_url=getattr(self.server, "base_url", None),
                    defaults_path=getattr(self.server, "defaults_path", None))
            self._send_json(200, result)
        except core.DemoError as exc:
            status = exc.http_status
            if not status:
                if exc.exit_code == core.EXIT_CONFIG:
                    status = 400
                elif exc.exit_code == core.EXIT_SERVICE:
                    status = 502
                else:
                    status = 500
            self._send_json(int(status), {"ok": False, "error": exc.code,
                                          "detail": str(exc)})
        except Exception:  # noqa: BLE001
            self._send_json(500, {"ok": False, "error": "internal_error",
                                  "detail": "服务内部错误"})


class DemoServer(ThreadingHTTPServer):
    daemon_threads = True


def make_server(*, host: str = "127.0.0.1", port: int = 8765,
                state_dir=None, timeout: float = 10.0, base_url=None,
                defaults_path=None):
    if str(host) not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Web UI 只允许绑定回环地址（127.0.0.1 / localhost / ::1）")
    srv = DemoServer((host, int(port)), DemoHandler)
    srv.state_dir = str(core.resolve_state_dir(state_dir))
    srv.timeout = float(timeout)
    srv.base_url = base_url or None
    srv.defaults_path = defaults_path or None
    return srv


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="demo-agent Web UI（类智能 prompt 按钮 + 手工模式）")
    parser.add_argument("--host", default="127.0.0.1", help="仅允许回环地址")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--base-url", default=None,
                        help="默认 hiveteam 地址（页面登录后以会话为准）")
    parser.add_argument("--defaults", default=None,
                        help="演示默认值 JSON 路径（默认脚本目录/defaults.json）")
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    try:
        srv = make_server(host=args.host, port=args.port, state_dir=args.state_dir,
                          timeout=args.timeout, base_url=args.base_url,
                          defaults_path=args.defaults)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    host, port = srv.server_address[0], srv.server_address[1]
    print(f"demo-agent Web UI: http://{host}:{port}/  (state_dir={srv.state_dir})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())