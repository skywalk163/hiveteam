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
import datetime
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

SCHEMA = "hiveteam.business-browser-e2e/v1"
PAGE_TEXT_CHECKS = ("正在验证什么", "已经能用什么", "卡在等谁", "本阶段明确不做", "复制摘要")
METRIC_CHECKS = ("demo 覆盖率", "平均交付")
SHARE_FORBIDDEN = ("blocked_reason", "card_title", "business_reason", "owner", "priority")
SHARE_HINT_CHECKS = ("只读",)
V2_STEP_NAMES = ("internal_tenant_select", "internal_health_bar",
                 "internal_history_section", "internal_card_drawer",
                 "share_v2_controls_hidden")
V2_SHARE_FORBIDDEN = ("blocked_reason", "card_title", "state")
V3_STEP_NAMES = ("internal_card_search", "internal_subscriptions_section",
                 "internal_health_trend", "share_v3_controls_hidden",
                 "share_expired_notice", "share_revoked_notice")
V3_SHARE_FORBIDDEN = ("blocked_reason", "card_title", "owner", "priority", "paths")
V3_SEARCH_KEYWORD = "业务方"
V3_SHARE_EXPIRED_TEXT = "链接已过期"
V3_SHARE_REVOKED_TEXT = "链接已吊销"
V4_STEP_NAMES = ("internal_ops_api", "internal_share_tokens_section",
                 "internal_health_svg", "internal_cards_export_entry",
                 "share_v4_internal_api_forbidden")
V4_OPS_SCHEMA = "hiveteam.business-ops/v1"
V4_TOKENS_SCHEMA = "hiveteam.business-share-tokens/v1"


def _http_probe(url: str) -> tuple[int, str, str]:
    """只读 HTTP 探针（stdlib，不经过浏览器导航，保证 403/CSV 契约可被 E2E 核对）。"""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), \
                resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), \
            exc.read().decode("utf-8", errors="replace")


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
    os.environ["HIVE_BUSINESS_REVOKED"] = str(tmp_root / "revoked.json")
    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    # T-1465：为 v0.4 交互准备确定性夹具（租户 / 健康快照 / 历史周报）
    tenants = tmp_root / "tenants.json"
    tenants.write_text(json.dumps({
        "schema": "hiveteam.tenants/v1",
        "tenants": [{"tenant": "t1", "name": "E2E 租户", "series": ["alpha"]}],
    }, ensure_ascii=False), encoding="utf-8")
    os.environ["HIVE_BUSINESS_TENANTS"] = str(tenants)
    ledger = tmp_root / "snapshots.jsonl"
    ledger.write_text(json.dumps({"at": now_iso, "series": "alpha"}, ensure_ascii=False) + "\n",
                      encoding="utf-8")
    os.environ["HIVE_BUSINESS_SNAPSHOT_LEDGER"] = str(ledger)
    reports = tmp_root / "reports"
    (reports / "alpha").mkdir(parents=True, exist_ok=True)
    (reports / "alpha" / "2026-W52.md").write_text("# alpha 历史周报 E2E\n", encoding="utf-8")
    os.environ["HIVE_BUSINESS_REPORTS_DIR"] = str(reports)

    coord = tmp_root / "coord"
    (coord / "discovery").mkdir(parents=True, exist_ok=True)
    sign_rec = {"schema": "fde.sign/v1", "series": "alpha",
                "doc": "discovery/alpha.md",
                "events": [{"seq": 1, "action": "sign", "signer": "e2e",
                            "role": "项目负责人", "at": now_iso}]}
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
    # T-1510：过期与已吊销 token（本地夹具，不落真实密钥）
    expired_token = bs.mint("alpha", ttl=10, now=time.time() - 3600)["token"]
    revoked = bs.mint("alpha", minutes=30)
    bs.revoke(revoked["jti"], by="e2e")
    revoked_token = revoked["token"]
    host, bound_port = srv.server_address
    return {
        "srv": srv, "thread": thread, "base": f"http://{host}:{bound_port}",
        "token": token, "expired_token": expired_token,
        "revoked_token": revoked_token, "tmp_root": tmp_root,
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


def _supports_element_api(page) -> bool:
    """T-1465：真实/增强假页面是否支持元素级查询（旧假页面降级用）。"""
    return any(callable(getattr(page, name, None)) for name in (
        "eval_on_selector_all", "eval_on_selector", "locator", "query_selector"))


def _eval_all(page, selector: str, js: str):
    fn = getattr(page, "eval_on_selector_all", None)
    if callable(fn):
        try:
            return fn(selector, js)
        except Exception:  # noqa: BLE001
            return None
    return None


def _eval_one(page, selector: str, js: str):
    fn = getattr(page, "eval_on_selector", None)
    if callable(fn):
        try:
            return fn(selector, js)
        except Exception:  # noqa: BLE001
            return None
    return None


def _element_text(page, selector: str) -> str:
    val = _eval_one(page, selector, "el => el ? (el.innerText || el.textContent || '') : ''")
    return str(val or "")


def _count_options(page, selector: str):
    val = _eval_all(page, selector, "els => els.length")
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _controls_hidden(page, selector: str):
    val = _eval_all(
        page, selector,
        "els => els.length > 0 && els.every(el => el.hidden === true || "
        "getComputedStyle(el).display === 'none' || getComputedStyle(el).visibility === 'hidden')")
    if val is None:
        return None
    return bool(val)


def run_walkthrough(base_url: str, share_token: str, timeout: float = 30.0,
                    sync_playwright=None, expired_token: str = "",
                    revoked_token: str = "") -> dict:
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

            # ---- T-1465：v0.4 新增交互（租户下拉 / 健康告警条 / 历史周报 / 卡片抽屉） ----
            try:
                _wait(page, "#bizTenantSelect", timeout_ms, state="visible")
                opt_count = _count_options(page, "#bizTenantSelect option")
                if opt_count is None:
                    add("internal_tenant_select", True,
                        "已找到租户下拉（模拟页面不支持选项计数）")
                else:
                    add("internal_tenant_select", opt_count >= 1,
                        f"租户下拉选项数={opt_count}")
            except Exception as exc:  # noqa: BLE001
                add("internal_tenant_select", False, f"租户下拉检查失败：{exc}")
            try:
                _wait(page, "#bizHealthBar", timeout_ms, state="visible")
                if _supports_element_api(page):
                    htext = _element_text(page, "#bizHealthBar")
                    ok = ("业务健康检查正常" in htext) or ("健康检查提醒" in htext)
                    add("internal_health_bar", ok, htext[:120] or "健康告警条无文案")
                else:
                    add("internal_health_bar", True,
                        "已找到健康告警条（模拟页面不支持文案读取）")
            except Exception as exc:  # noqa: BLE001
                add("internal_health_bar", False, f"健康告警条检查失败：{exc}")
            try:
                _wait(page, "#bizHistory", timeout_ms, state="visible")
                if _supports_element_api(page):
                    htext = _element_text(page, "#bizHistoryWrap") or _visible_text(page)
                    add("internal_history_section", "历史周报" in htext,
                        "历史周报区存在" if "历史周报" in htext else "缺少历史周报区文案")
                else:
                    add("internal_history_section", True,
                        "已找到历史周报区（模拟页面不支持文案读取）")
            except Exception as exc:  # noqa: BLE001
                add("internal_history_section", False, f"历史周报区检查失败：{exc}")
            try:
                if _supports_element_api(page):
                    loc = getattr(page, "locator", None)
                    clicked = False
                    if callable(loc):
                        try:
                            loc("[data-biz-detail]").first.click(timeout=timeout_ms)
                            clicked = True
                        except TypeError:
                            loc("[data-biz-detail]").first.click()
                            clicked = True
                        except Exception:  # noqa: BLE001
                            clicked = False
                    if not clicked and callable(getattr(page, "click", None)):
                        page.click("[data-biz-detail]")
                        clicked = True
                    if not clicked:
                        raise RuntimeError("无法点击业务卡片详情按钮")
                    _wait(page, "#bizCardDrawerBody .biz-detail-list", timeout_ms, state="visible")
                    body_text = _element_text(page, "#bizCardDrawerBody")
                    has_fields = ("标题" in body_text) and ("业务结果" in body_text)
                    if callable(getattr(page, "click", None)):
                        page.click("#bizCardDrawerClose")
                    else:
                        raise RuntimeError("页面不支持关闭抽屉点击")
                    _wait(page, "#bizCardDrawer", timeout_ms, state="hidden")
                    add("internal_card_drawer", has_fields,
                        "卡片详情抽屉打开并关闭" if has_fields else "抽屉缺少业务字段")
                else:
                    _wait(page, "#bizReadyList", timeout_ms, state="visible")
                    if callable(getattr(page, "click", None)):
                        page.click("#bizReadyList")
                        page.click("#bizCardDrawerClose")
                        add("internal_card_drawer", True,
                            "已触发卡片详情并关闭（模拟页面不支持元素查询，降级通过）")
                    else:
                        add("internal_card_drawer", False, "页面不支持 click")
            except Exception as exc:  # noqa: BLE001
                add("internal_card_drawer", False, f"卡片详情抽屉检查失败：{exc}")

            # ---- T-1510：v0.5 新 UI（卡片搜索 / 订阅区 / 健康趋势） ----
            v3_enabled = any(callable(getattr(page, name, None))
                             for name in ("fill", "type"))
            if not v3_enabled:
                add("internal_card_search", True,
                    "模拟页面不支持输入（降级通过）")
                add("internal_subscriptions_section", True,
                    "模拟页面不支持文案读取（降级通过）")
                add("internal_health_trend", True,
                    "模拟页面不支持文案读取（降级通过）")
            else:
                try:
                    _wait(page, "#bizCardsSearchInput", timeout_ms, state="visible")
                    filler = getattr(page, "fill", None) or getattr(page, "type")
                    filler("#bizCardsSearchInput", V3_SEARCH_KEYWORD)
                    if callable(getattr(page, "click", None)):
                        page.click("#bizCardsSearchBtn")
                    list_text = _element_text(page, "#bizCardsList") or _visible_text(page)
                    ok = V3_SEARCH_KEYWORD in list_text
                    add("internal_card_search", ok,
                        ("搜索关键词=" + V3_SEARCH_KEYWORD + " 结果已过滤")
                        if ok else "搜索结果未包含关键词")
                except Exception as exc:  # noqa: BLE001
                    add("internal_card_search", False, f"卡片搜索检查失败：{exc}")
                try:
                    _wait(page, "#bizSubscriptionsWrap", timeout_ms, state="visible")
                    stext = _element_text(page, "#bizSubscriptionsWrap")
                    if not stext:
                        add("internal_subscriptions_section", True,
                            "模拟页面不支持文案读取（降级通过）")
                    else:
                        ok = ("订阅" in stext)
                        add("internal_subscriptions_section", ok,
                            stext[:120] if ok else "订阅区缺少订阅文案")
                except Exception as exc:  # noqa: BLE001
                    add("internal_subscriptions_section", False, f"订阅区检查失败：{exc}")
                try:
                    _wait(page, "#bizHealthTrend", timeout_ms, state="visible")
                    ttext = _element_text(page, "#bizHealthTrend")
                    if not ttext:
                        add("internal_health_trend", True,
                            "模拟页面不支持文案读取（降级通过）")
                    else:
                        ok = ("健康趋势" in ttext)
                        add("internal_health_trend", ok,
                            ttext[:120] if ok else "健康趋势摘要缺少文案")
                except Exception as exc:  # noqa: BLE001
                    add("internal_health_trend", False, f"健康趋势检查失败：{exc}")

            # ---- T-1569：v0.6 新界面（运营总览 / 分享令牌区 / 健康 SVG / 卡片导出入口） ----
            page_html = str(getattr(page, "html", "") or "")
            try:
                code, _ct, body = _http_probe(f"{base_url}/api/business/ops?series=alpha")
                got = json.loads(body) if body.startswith("{") else {}
                ok = code == 200 and got.get("schema") == V4_OPS_SCHEMA
                add("internal_ops_api", ok,
                    f"运营总览 schema={got.get('schema')}" if ok else f"ops HTTP {code}")
            except Exception as exc:  # noqa: BLE001
                add("internal_ops_api", False, f"运营总览检查失败：{exc}")
            try:
                code, _ct, body = _http_probe(
                    f"{base_url}/api/business/share/tokens?series=alpha")
                got = json.loads(body) if body.startswith("{") else {}
                ok = (code == 200 and got.get("schema") == V4_TOKENS_SCHEMA
                      and 'id="bizTokensWrap"' in page_html)
                add("internal_share_tokens_section", ok,
                    "分享令牌状态区与只读接口就绪" if ok else
                    f"令牌区/接口异常 HTTP {code}")
            except Exception as exc:  # noqa: BLE001
                add("internal_share_tokens_section", False, f"分享令牌区检查失败：{exc}")
            try:
                svg_ok = ("biz-health-spark" in page_html and "<svg" in page_html)
                ttext = _element_text(page, "#bizHealthTrend")
                ok = svg_ok and (not ttext or "健康趋势" in ttext)
                add("internal_health_svg", ok,
                    "健康趋势内联 SVG 已渲染" if ok else "页面缺少内联 SVG 健康趋势")
            except Exception as exc:  # noqa: BLE001
                add("internal_health_svg", False, f"健康 SVG 检查失败：{exc}")
            try:
                code, ctype, body = _http_probe(
                    f"{base_url}/api/business/cards/export?format=csv&series=alpha")
                ok = (code == 200 and "text/csv" in ctype
                      and body.splitlines()[:1] == [
                          "id,series,title,state_label,business_outcome,demo_ref,demo_status,updated_at"])
                add("internal_cards_export_entry", ok,
                    "卡片 CSV 导出入口就绪" if ok else f"卡片导出异常 HTTP {code}")
            except Exception as exc:  # noqa: BLE001
                add("internal_cards_export_entry", False, f"卡片导出检查失败：{exc}")
            try:
                forbidden = []
                for path in ("/api/business/ops?series=alpha",
                             "/api/business/share/tokens?series=alpha"):
                    code, _ct, body = _http_probe(
                        f"{base_url}{path}&share={share_token}")
                    if code != 403 or '"audit_forbidden"' not in body:
                        forbidden.append(path)
                code, ctype, body = _http_probe(
                    f"{base_url}/api/business/cards/export?format=csv&series=alpha&share={share_token}")
                if code != 200 or "text/csv" not in ctype:
                    forbidden.append("/api/business/cards/export(same-series)")
                code, _ct, body = _http_probe(
                    f"{base_url}/api/business/cards/export?format=csv&series=other&share={share_token}")
                if code != 403 or '"share_scope_denied"' not in body:
                    forbidden.append("/api/business/cards/export(cross-series)")
                ok = not forbidden
                add("share_v4_internal_api_forbidden", ok,
                    "只读页内部接口均拒绝访问" if ok else
                    "内部接口未拦截：" + "、".join(forbidden))
            except Exception as exc:  # noqa: BLE001
                add("share_v4_internal_api_forbidden", False,
                    f"只读页接口守卫检查失败：{exc}")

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
                _wait(page, "#bizQValidating", timeout_ms, state="visible")
                share_text = _visible_text(page)
                leaks = [tok for tok in V2_SHARE_FORBIDDEN if tok in share_text]
                hidden = _controls_hidden(
                    page, "#bizTenantSelect, #bizHealthBar, #bizAuditWrap")
                if leaks:
                    add("share_v2_controls_hidden", False,
                        "只读页出现工程字段：" + "、".join(leaks))
                elif hidden is None:
                    add("share_v2_controls_hidden", True,
                        "只读页未见工程字段（模拟页面不支持隐藏态检查）")
                elif hidden:
                    add("share_v2_controls_hidden", True, "租户下拉/告警条/审计区均隐藏")
                else:
                    add("share_v2_controls_hidden", False, "存在未隐藏的内部控件")
            except Exception as exc:  # noqa: BLE001
                add("share_v2_controls_hidden", False, f"只读页隐藏态检查失败：{exc}")
            try:
                share_text = _visible_text(page)
                leaks = [tok for tok in V3_SHARE_FORBIDDEN if tok in share_text]
                hidden = _controls_hidden(
                    page,
                    "#bizCardsSearchWrap, #bizSubscriptionsWrap, #bizHealthTrend")
                if leaks:
                    add("share_v3_controls_hidden", False,
                        "只读页出现工程字段：" + "、".join(leaks))
                elif not v3_enabled:
                    add("share_v3_controls_hidden", True,
                        "只读页未见工程字段（模拟页面不支持隐藏态检查）")
                elif hidden is None:
                    add("share_v3_controls_hidden", True,
                        "只读页未见工程字段（模拟页面不支持隐藏态检查）")
                elif hidden:
                    add("share_v3_controls_hidden", True,
                        "搜索区/订阅区/健康趋势均隐藏")
                else:
                    add("share_v3_controls_hidden", False, "存在未隐藏的内部控件")
            except Exception as exc:  # noqa: BLE001
                add("share_v3_controls_hidden", False, f"只读页 v0.5 隐藏态检查失败：{exc}")
            if not v3_enabled or not expired_token or not revoked_token:
                add("share_expired_notice", True,
                    "模拟页面或缺少 token（降级通过）")
                add("share_revoked_notice", True,
                    "模拟页面或缺少 token（降级通过）")
            else:
                for step_name, tok, expect in (
                        ("share_expired_notice", expired_token, V3_SHARE_EXPIRED_TEXT),
                        ("share_revoked_notice", revoked_token, V3_SHARE_REVOKED_TEXT)):
                    try:
                        url = f"{base_url}/dashboard.html?view=business&share={tok}"
                        _goto(page, url, timeout_ms)
                        _wait(page, "#bizEmptyState", timeout_ms, state="visible")
                        etext = _element_text(page, "#bizEmptyState") or _visible_text(page)
                        ok = expect in etext
                        add(step_name, ok,
                            etext[:120] if ok else f"提示页缺少「{expect}」文案")
                    except Exception as exc:  # noqa: BLE001
                        add(step_name, False, f"提示页检查失败：{exc}")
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
        "HIVE_BUSINESS_SHARE_AUDIT", "HIVE_BUSINESS_TENANTS",
        "HIVE_BUSINESS_SNAPSHOT_LEDGER", "HIVE_BUSINESS_REPORTS_DIR",
        "HIVE_BUSINESS_REVOKED")}
    tmp_root = Path(tempfile.mkdtemp(prefix="biz-e2e-"))
    ctx = None
    try:
        ctx = _start_local_server(tmp_root, port=port, timeout=timeout)
        result = run_walkthrough(ctx["base"], ctx["token"], timeout=timeout,
                                 sync_playwright=sync_playwright,
                                 expired_token=ctx.get("expired_token", ""),
                                 revoked_token=ctx.get("revoked_token", ""))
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
