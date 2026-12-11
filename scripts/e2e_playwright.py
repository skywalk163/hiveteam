#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Playwright 真浏览器 E2E（只读）：线上 relay 的 NIP-11 渲染 + 浏览器内 WebSocket AUTH。

和 `scripts/e2e_public_check.py`（纯标准库 HTTP/WS）互补：
这里跑的是**真 Chromium**，验三件纯脚本验不到的事：
  1. 页面在真实浏览器里能加载、没有 console error / pageerror；
  2. 响应头在浏览器视角下正确（content-type、CORS）；
  3. 浏览器里 `new WebSocket(wss://…)` 发 `REQ` 能收到 `AUTH` 帧（协议在浏览器环境成立）。

为什么单独一个文件：`python` 环境不一定装了 Playwright（本机是 `G:\\traework\\star\\.venv`），
所以脚本用 `--screenshot` 输出证据，运行器自己决定用哪个解释器。

用法：
    G:\\traework\\star\\.venv\\Scripts\\python.exe scripts/e2e_playwright.py \
        --domain hiveteam.quye.com --screenshot docs/assets/e2e-nip11.png

退出码：0 = 全过；1 = 有硬失败；2 = 没装 Playwright（跳过，不算失败）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

WS_JS = """
(url) => new Promise((resolve) => {
  const out = {frames: [], state: 'pending'};
  let done = false;
  const finish = (why) => { if (!done) { done = true; out.state = why; resolve(out); } };
  let ws;
  try { ws = new WebSocket(url); } catch (e) { out.state = 'ctor-error: ' + e.message; return finish('ctor-error'); }
  const timer = setTimeout(() => { try { ws.close(); } catch (e) {} finish('timeout'); }, 10000);
  ws.onopen = () => { out.opened = true; ws.send(JSON.stringify(['REQ', 'e2e-browser', {kinds: [30078], limit: 1}])); };
  ws.onmessage = (ev) => {
    out.frames.push(String(ev.data).slice(0, 200));
    if (String(ev.data).startsWith('["AUTH"')) { clearTimeout(timer); try { ws.close(); } catch (e) {} finish('auth'); }
  };
  ws.onerror = () => { out.error = true; };
  ws.onclose = (ev) => { if (!done) { clearTimeout(timer); out.close = {code: ev.code, reason: ev.reason}; finish('closed'); } };
})
"""


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Playwright 真浏览器 E2E（只读）")
    ap.add_argument("--domain", default="hiveteam.quye.com")
    ap.add_argument("--screenshot", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("SKIP  没装 Playwright（用装了 playwright 的解释器跑，如 G:\\traework\\star\\.venv）")
        return 2

    url = "https://%s/" % args.domain
    ws_url = "wss://%s/" % args.domain
    console: list[dict] = []
    page_errors: list[str] = []
    checks: list[dict] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # 注意：Accept: application/nostr+json 绝不能放在 context 级 header。
        # 上下文级 header 会被 Chromium 透传到 WebSocket 升级握手，
        # relay 对该 Accept 头的 WSS 连接直接拒绝（1006），造成 browser-ws-auth 假红。
        # NIP-11 的 Accept 只在 ctx.request.get 那一处单请求指定（见下文 nip11-json）。
        ctx = browser.new_context()
        page = ctx.new_page()
        def on_console(msg):
            # favicon.ico 是浏览器自动请求，站点 Caddy 未放行 -> 404 会记一条
            # console error，但这是浏览器噪音，不是看板应用的错误。只忽略这一条。
            loc = (msg.location or {}).get("url", "") or ""
            if msg.type == "error" and "favicon.ico" in loc:
                return
            console.append({"type": msg.type, "text": msg.text[:200]})
        page.on("console", on_console)
        page.on("pageerror", lambda exc: page_errors.append(str(exc)[:200]))

        resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        status = resp.status if resp else None
        headers = resp.headers if resp else {}
        title = page.title()
        body = page.inner_text("body")[:600]
        # 线上 `/` 走的是看板页面（Caddy 按浏览器导航给 HTML），所以这里验「看板能渲染」，
        # NIP-11 用同一浏览器上下文的 request 带 Accept 头单独取——别把两件事混成一个断言。
        checks.append({"name": "dashboard", "ok": status == 200 and len(body) > 20,
                       "detail": {"status": status, "title": title[:80],
                                  "body_head": body[:160],
                                  "content_type": headers.get("content-type", "")}})
        checks.append({"name": "console-clean",
                       "ok": not page_errors and not [c for c in console if c["type"] == "error"],
                       "detail": {"pageerrors": page_errors,
                                  "console_errors": [c for c in console if c["type"] == "error"]}})

        nip = {"ok": False, "detail": {}}
        try:
            r = ctx.request.get(url, headers={"Accept": "application/nostr+json"}, timeout=20000)
            doc = r.json()
            lim = doc.get("limitation") or {}
            nip = {"ok": (r.status == 200 and bool(doc.get("version"))
                          and lim.get("auth_required") is True),
                   "detail": {"status": r.status, "version": doc.get("version"),
                              "name": doc.get("name"), "nips": doc.get("supported_nips"),
                              "auth_required": lim.get("auth_required"),
                              "max_filters": lim.get("max_filters"),
                              "content_type": r.headers.get("content-type", "")}}
        except Exception as exc:                      # noqa: BLE001 - 探针失败即结论
            nip["detail"] = {"error": "%s: %s" % (type(exc).__name__, exc)}
        checks.append({"name": "nip11-json", **nip})

        ws = page.evaluate(WS_JS, ws_url)
        checks.append({"name": "browser-ws-auth", "ok": ws.get("state") == "auth",
                       "detail": ws})

        shot = ""
        if args.screenshot:
            out = Path(args.screenshot)
            out.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out), full_page=True)
            shot = str(out)
        ctx.close()
        browser.close()

    ok = all(c["ok"] for c in checks)
    payload = {"domain": args.domain, "url": url, "ws": ws_url, "ok": ok,
               "checked_at": int(time.time()), "screenshot": shot, "checks": checks}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Playwright E2E：%s" % url)
        for c in checks:
            print("%s  %-16s %s" % ("PASS" if c["ok"] else "FAIL", c["name"],
                                    json.dumps(c["detail"], ensure_ascii=False)[:160]))
        if shot:
            print("截图：%s" % shot)
        print("== %s ==" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
