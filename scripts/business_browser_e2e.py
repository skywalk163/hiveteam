#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务视图真实浏览器 E2E 走查（T-1432，可选依赖，缺 playwright 如实 skip）。

启动本地 dashboard_api（临时夹具 + 127.0.0.1 随机端口），用无头 chromium 走查：
  * 内部只读视图 `?view=business&series=alpha`：三问标题、明确不做、复制摘要按钮、指标条；
  * 客户 share 只读页 `?view=business&share=<token>`：无工程字段文本、只读提示、复制/导出不报错。

CLI
    python scripts/business_browser_e2e.py [--allow-skip] [--json] [--timeout 30] [--port 0]

纯标准库为主；playwright 仅在运行时可选导入，不写入项目依赖，不假装通过。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

SCHEMA = "hiveteam.business-browser-e2e/v1"
PAGE_TEXT_CHECKS = ("正在验证什么", "已经能用什么", "卡在等谁", "本阶段明确不做", "复制摘要")
METRIC_CHECKS = ("demo 覆盖率", "平均交付")
SHARE_FORBIDDEN = ("blocked_reason", "card_title", "business_reason", "owner", "priority")
SHARE_HINT_CHECKS = ("只读",)


def _load_sync_playwright():
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
        return sync_playwright, None
    except Exception:  # noqa: BLE001 - 缺依赖/无法导入都如实 skip
        return None, "playwright_missing"


def _fixture_cards(now="2026-12-29T10:00:00+08:00"):
    base = {
        "owner": "doubao-mac", "priority": "P0", "repo": "hiveteam", "series": "alpha",
        "updated_at": now, "created": "2026-12-29T09:00:00+08:00",
        "finished_at": "2026-12-29T09:30:00+08:00", "paths": ["scripts"], "needs": ["code"],
        "verify": ["pytest -q"],
    }
    cards = []
    c1 = dict(base, id="T-E2E-1", title="试测结果一", state="done",
              business_outcome="业务方可以一屏看到本周进展",
              demo_ref="https://example.com/demo/1")
    c2 = dict(base, id="T-E2E-2", title="试测结果二", state="verified",
              business_outcome="阻塞项可追踪", demo_ref="docs/demo.md")
    c3 = dict(base, id="T-E2E-3", title="待确认项", state="blocked",
              blocked_reason="等待业务负责人确认口径", priority="P1")
    cards.extend([c1, c2, c3])
    return cards


def _start_local_server(tmp_root: Path, port: int = 0, timeout: float = 30.0):
    import dashboard_api as api  # noqa: WPS433 - 延迟导入便于测试替换
    import business_share as bs

    secret = "e2e-local-secret-0123456789abcdef0123456789abcdef"
    os.environ.setdefault("HIVE_BUSINESS_SHARE_SECRET", secret)
    if not os.environ.get("HIVE_BUSINESS_SHARE_SECRET"):
        os.environ["HIVE_BUSINESS_SHARE_SECRET"] = secret
    os.environ["HIVE_BUSINESS_SHARE_LEDGER"] = str(tmp_root / "shares.json")
    os.environ["HIVE_BUSINESS_SHARE_AUDIT"] = str(tmp_root / "audit.jsonl")

    coord = tmp_root / "coord"
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    sign_rec = {"schema": "fde.sign/v1", "series": "alpha",
                "doc": "discovery/alpha.md",
                "events": [{"seq": 1, "action": "sign", "signer": "e2e",
                            "role": "项目负责人", "at": "2026-12-29T09:00:00+08:00"}]}
    (coord / "discovery" / "alpha.sign.json").write_text(
        json.dumps(sign_rec, ensure_ascii=False), encoding="utf-8")

    cards = _fixture_cards()
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None,
                              source_label="e2e")
    dashboard.refresh(force=True)
    web_dir = Path(__file__).resolve().parents[1] / "web"
    srv = api.make_server(dashboard, host="127.0.0.1", port=port,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0,
                          web_dir=str(web_dir),
                          hive_dir=str(coord), business_map="")
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    token = bs.mint("alpha", minutes=30)["token"]
    host, bound_port = srv.server_address
    return {
        "srv": srv, "thread": thread, "base": f"http://{host}:{bound_port}",
        "token": token, "tmp_root": tmp_root,
    }


def _stop_local_server(ctx) -> None:
    if not ctx:
        return
    srv = ctx.get("srv")
    thread = ctx.get("thread")
    try:
        if srv is not None:
            srv.shutdown()
            srv.server_close()
    except Exception:  # noqa: BLE001
        pass
    try:
        if thread is not None:
            thread.join(timeout=3)
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(ctx.get("tmp_root", ""), ignore_errors=True)


def _visible_text(page) -> str:
    for method, args in (("inner_text", ("body",)), ("text_content", ("body",)),
                         ("content", ())):
        fn = getattr(page, method, None)
        if not callable(fn):
            continue
        try:
            text = fn(*args)
            if text:
                return str(text)
        except Exception:  # noqa: BLE001
            continue
    return ""


def _wait(page, selector: str, timeout_ms: int, state: str | None = None):
    fn = getattr(page, "wait_for_selector", None)
    if not callable(fn):
        return
    kwargs = {"timeout": timeout_ms}
    if state:
        kwargs["state"] = state
    try:
        fn(selector, **kwargs)
    except TypeError:
        fn(selector)


def _goto(page, url: str, timeout_ms: int):
    fn = getattr(page, "goto", None)
    if callable(fn):
        try:
            fn(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except TypeError:
            fn(url)


def _check_text(text: str, checks) -> tuple[bool, str]:
    missing = [c for c in checks if c not in text]
    if missing:
        return False, "缺少：" + "、".join(missing)
    return True, "通过"


def run_walkthrough(base_url: str, share_token: str, timeout: float = 30.0,
                    sync_playwright=None) -> dict:
    """用真实/注入的 playwright 走查本地服务，返回 {ok, skipped, reason, steps}。"""
    steps: list[dict] = []
    timeout_ms = max(1, int(float(timeout) * 1000))

    def add(name: str, ok: bool, detail: str = ""):
        steps.append({"name": name, "ok": bool(ok), "detail": str(detail)[:300]})

    browser = None
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            try:
                page.set_default_timeout(timeout_ms)
            except Exception:  # noqa: BLE001
                pass

            # ---- 内部业务视图 ----
            internal_url = f"{base_url}/dashboard.html?view=business&series=alpha"
            try:
                _goto(page, internal_url, timeout_ms)
                add("internal_open", True, internal_url)
            except Exception as exc:  # noqa: BLE001
                add("internal_open", False, f"打开内部视图失败：{exc}")
            try:
                _wait(page, "#bizQValidating", timeout_ms, state="visible")
                text = _visible_text(page)
                ok, detail = _check_text(text, PAGE_TEXT_CHECKS)
                add("internal_three_questions", ok, detail)
            except Exception as exc:  # noqa: BLE001
                add("internal_three_questions", False, f"读取三问失败：{exc}")
            try:
                text = _visible_text(page)
                ok, detail = _check_text(text, METRIC_CHECKS)
                add("internal_metrics", ok, detail)
            except Exception as exc:  # noqa: BLE001
                add("internal_metrics", False, f"读取指标条失败：{exc}")
            try:
                if hasattr(page, "click"):
                    page.click("#bizCopyBtn")
                    add("internal_copy", True, "点击复制摘要未报错")
                else:
                    add("internal_copy", False, "页面不支持 click")
            except Exception as exc:  # noqa: BLE001
                add("internal_copy", False, f"点击复制摘要报错：{exc}")

            # ---- 客户 share 只读页 ----
            share_url = f"{base_url}/dashboard.html?view=business&share={share_token}"
            try:
                _goto(page, share_url, timeout_ms)
                add("share_open", True, share_url.replace(share_token, "<token>"))
            except Exception as exc:  # noqa: BLE001
                add("share_open", False, f"打开只读页失败：{exc}")
            try:
                _wait(page, "#bizQValidating", timeout_ms, state="visible")
                text = _visible_text(page)
                ok, detail = _check_text(text, ("正在验证什么", "已经能用什么", "卡在等谁", "本阶段明确不做"))
                if ok:
                    leaks = [tok for tok in SHARE_FORBIDDEN if tok in text]
                    if leaks:
                        ok, detail = False, "只读页出现工程字段：" + "、".join(leaks)
                add("share_readonly_no_internal_fields", ok, detail)
            except Exception as exc:  # noqa: BLE001
                add("share_readonly_no_internal_fields", False, f"只读页内容检查失败：{exc}")
            try:
                text = _visible_text(page)
                ok, detail = _check_text(text, SHARE_HINT_CHECKS)
                add("share_readonly_hint", ok, detail)
            except Exception as exc:  # noqa: BLE001
                add("share_readonly_hint", False, f"只读提示检查失败：{exc}")
            try:
                if hasattr(page, "click"):
                    page.click("#bizCopyBtn")
                    add("share_copy", True, "点击复制摘要未报错")
                else:
                    add("share_copy", False, "页面不支持 click")
            except Exception as exc:  # noqa: BLE001
                add("share_copy", False, f"只读页点击复制摘要报错：{exc}")
            try:
                _wait(page, "#bizExportLink", timeout_ms, state="visible")
                if hasattr(page, "click"):
                    page.click("#bizExportLink")
                    add("share_export", True, "点击导出周报未报错")
                else:
                    add("share_export", False, "页面不支持 click")
            except Exception as exc:  # noqa: BLE001
                add("share_export", False, f"只读页点击导出周报报错：{exc}")
            try:
                if hasattr(page, "close"):
                    page.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 - 浏览器启动/运行失败
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        browser = None
        return {"ok": False, "skipped": False, "reason": f"browser_error: {exc}",
                "steps": steps}
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass

    ok = bool(steps) and all(s.get("ok") for s in steps)
    first_bad = next((s for s in steps if not s.get("ok")), None)
    reason = "" if ok else (f"step_failed: {first_bad['name']}" if first_bad
                            else "no_steps_executed")
    return {"ok": ok, "skipped": False, "reason": reason, "steps": steps}


def _skip_result(allow_skip: bool) -> tuple[dict, int]:
    if allow_skip:
        return {"ok": True, "skipped": True, "reason": "playwright_missing", "steps": []}, 0
    return {"ok": False, "skipped": True, "reason": "playwright_missing", "steps": []}, 1


def run(allow_skip: bool = False, timeout: float = 30.0, port: int = 0,
        sync_playwright=None) -> tuple[dict, int]:
    if sync_playwright is None:
        sync_playwright, missing = _load_sync_playwright()
        if sync_playwright is None:
            return _skip_result(allow_skip)

    saved_env = {k: os.environ.get(k) for k in (
        "HIVE_BUSINESS_SHARE_SECRET", "HIVE_BUSINESS_SHARE_LEDGER",
        "HIVE_BUSINESS_SHARE_AUDIT")}
    tmp_root = Path(tempfile.mkdtemp(prefix="biz-e2e-"))
    ctx = None
    try:
        ctx = _start_local_server(tmp_root, port=port, timeout=timeout)
        result = run_walkthrough(ctx["base"], ctx["token"], timeout=timeout,
                                 sync_playwright=sync_playwright)
        return result, (0 if result.get("ok") else 1)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "skipped": False, "reason": f"e2e_error: {exc}", "steps": []}, 1
    finally:
        _stop_local_server(ctx)
        if ctx is None:
            shutil.rmtree(tmp_root, ignore_errors=True)
        for key, val in saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def _print_result(result: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    status = "SKIP" if result.get("skipped") else ("PASS" if result.get("ok") else "FAIL")
    print(f"[business-browser-e2e] {status} reason={result.get('reason') or '-'}")
    for s in result.get("steps") or []:
        print(f"  - {'OK' if s.get('ok') else 'FAIL'} {s.get('name')}: {s.get('detail')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="业务视图真实浏览器 E2E 走查（缺 playwright 如实 skip）")
    parser.add_argument("--allow-skip", action="store_true", help="缺 playwright 时按 skip 退出 0")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出结构化 JSON")
    parser.add_argument("--timeout", type=float, default=30.0, help="单步超时秒数（默认 30）")
    parser.add_argument("--port", type=int, default=0, help="本地服务端口（默认 0=随机端口）")
    args = parser.parse_args(argv)
    result, code = run(allow_skip=args.allow_skip, timeout=args.timeout, port=args.port)
    if result.get("skipped"):
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_result(result, args.as_json)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
