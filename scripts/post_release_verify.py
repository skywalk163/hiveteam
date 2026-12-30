#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-1022 发布后核验：版本戳/在线检查（复用 release_verify.sh）+ 数据新鲜度。

为什么要有这层：
  `release_verify.sh`（T-0807）只回答「线上是不是这版代码」的 7 项；
  `deploy/incremental.sh` 的 verify() 只验页面/接口形状，不验版本戳、不验数据新鲜度。
  发布后到底算不算成功，需要一条命令同时回答：**代码是这版 + 数据是新鲜的**。

用法：
  python3 scripts/post_release_verify.py --base https://hiveteam.quye.com \\
      --expect-commit <sha> [--tid T-0890] [--max-age-min 60] [--json report.json]
  python3 scripts/post_release_verify.py --selftest

判据：
  1) release_verify.sh 7 项全绿（版本戳 == 期望 commit、/api/version 与页面一致、
     healthz、根域内容协商、zh-stack、单卡接口）——子进程调用，单一来源；
  2) `/api/summary` 的 `generated_at`（缺失回落 `meta.data_generated_at`）距现在
     不超过 `--max-age-min` 分钟（默认 60），且 `meta.data_level` 不是 `critical`；
     `unknown` / 取不到 / 解析失败一律 FAIL，不默认绿灯。

退出码：0 全绿；1 有 FAIL；2 用法/环境错误。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, request

HERE = Path(__file__).resolve().parent
RELEASE_VERIFY = HERE / "release_verify.sh"
SCHEMA = "hiveteam.post_release_verify.v1"
DEFAULT_TID = "T-0890"
DEFAULT_MAX_AGE_MIN = 60.0
DEFAULT_BUSINESS_SERIES = "fde-v03"


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class _NoRedirect(request.HTTPRedirectHandler):
    """不跟随跳转：根域内容协商要看原始 302/308。"""

    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


def http_get(url: str, accept: str | None = None, timeout: float = 20.0) -> tuple[int, str]:
    headers = {"User-Agent": "hiveteam-post-release-verify/1"}
    if accept:
        headers["Accept"] = accept
    req = request.Request(url, headers=headers)
    opener = request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return exc.code, body
    except Exception as exc:  # 连接失败 / 超时，都算未通过
        return 0, "ERROR: %s" % exc


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------- #
# 两项判据
# --------------------------------------------------------------------------- #
def _shell_command(script: str, *args) -> list[str]:
    """定位 POSIX sh：非 Windows 直接 sh；Windows 优先 Git for Windows 的 sh.exe。"""
    if os.name == "nt":
        for cand in (r"C:\Program Files\Git\bin\sh.exe",
                     r"C:\Program Files\Git\usr\bin\sh.exe"):
            if Path(cand).is_file():
                return [cand, script, *args]
        found = shutil.which("sh")
        if found:
            if found.lower().endswith((".cmd", ".bat")):
                return ["cmd", "/c", found, script, *args]
            return [found, script, *args]
    return ["sh", script, *args]


def run_release_verify(base: str, expect: str, tid: str) -> tuple[bool, str, list[str]]:
    """子进程调用 release_verify.sh（保持 7 项检查的单一来源）。"""
    if not RELEASE_VERIFY.is_file():
        return False, "缺 %s" % RELEASE_VERIFY, []
    cmd = _shell_command(str(RELEASE_VERIFY), "--base", base,
                         "--expect-commit", expect, "--tid", tid)
    env = dict(os.environ)
    if os.name == "nt":
        # release_verify.sh 默认找 python3；Windows 上通常是 python
        env["PYTHON"] = "python" if shutil.which("python") else sys.executable
    # 落临时文件而不是 PIPE：release_verify.sh --selftest 会留一个后台 stub，
    # 用 PIPE 时 capture_output 要等 fd 全关，可能被后台进程拖到超时。
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as fh:
            proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, timeout=180,
                                  env=env)
            fh.seek(0)
            output = fh.read()
    except Exception as exc:  # noqa: BLE001
        return False, "release_verify.sh 执行失败：%s" % exc, []
    lines = [ln for ln in output.splitlines() if ln.strip()]
    return proc.returncode == 0, "rc=%d" % proc.returncode, lines


def check_freshness(base: str, max_age_min: float) -> tuple[dict, dict]:
    """读 /api/summary 的新鲜度。返回 (check, info)。"""
    url = base.rstrip("/") + "/api/summary"
    max_age_s = float(max_age_min) * 60.0
    info = {"generated_at": "", "age_s": None, "data_level": "", "max_age_s": max_age_s}
    name = "freshness"
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/summary 返回 %s（期望 200）" % status}, info
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False, "detail": "/api/summary 不是 JSON：%s" % exc}, info
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "detail": "/api/summary 顶层不是对象"}, info

    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    generated_at = data.get("generated_at") or meta.get("data_generated_at") or ""
    level = str(meta.get("data_level") or "").strip().lower()
    info["generated_at"] = str(generated_at)
    info["data_level"] = level

    dt = _parse_iso(generated_at)
    if dt is None:
        return {"name": name, "ok": False,
                "detail": "generated_at 缺失/不可解析（unknown 不算绿）：%r" % (generated_at,)}, info

    age_s = max(0.0, time.time() - dt.timestamp())
    info["age_s"] = round(age_s, 1)
    detail = "generated_at=%s age=%.1fs（阈值 %.0fs） data_level=%s" % (
        generated_at, age_s, max_age_s, level or "unknown")
    if level == "critical":
        return {"name": name, "ok": False, "detail": detail + " —— data_level=critical"}, info
    if age_s > max_age_s:
        return {"name": name, "ok": False, "detail": detail + " —— 数据过期"}, info
    return {"name": name, "ok": True, "detail": detail}, info


def check_business_api(base: str) -> dict:
    """T-1406：GET /api/business → 200 且 JSON 含 groups(list) 与 group 键。"""
    url = base.rstrip("/") + "/api/business"
    name = "business_api"
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/business 返回 %s（期望 200）" % status}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "/api/business 不是 JSON：%s" % exc}
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "detail": "/api/business 顶层不是对象"}
    groups = data.get("groups")
    if not isinstance(groups, list):
        return {"name": name, "ok": False,
                "detail": "/api/business 缺少 groups 列表（实际：%r）" % (groups,)}
    if "group" not in data:
        return {"name": name, "ok": False, "detail": "/api/business 缺少 group 键"}
    return {"name": name, "ok": True,
            "detail": "/api/business 200：groups=%d 条，group=%r" % (
                len(groups), data.get("group"))}


def check_business_page(base: str) -> dict:
    """T-1406：GET /dashboard?view=business → 200 且 HTML 含业务视图标识。"""
    url = base.rstrip("/") + "/dashboard?view=business"
    name = "business_page"
    status, body = http_get(url, accept="text/html")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/dashboard?view=business 返回 %s（期望 200）" % status}
    missing = [mark for mark in ("businessApp", "bizQValidating") if mark not in body]
    if missing:
        return {"name": name, "ok": False,
                "detail": "业务视图页面缺少标识：%s" % ", ".join(missing)}
    return {"name": name, "ok": True, "detail": "业务视图页面 200，含 businessApp / bizQValidating"}


def check_business_diff(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1433：GET /api/business/diff?series=<组> → 200 且 JSON 含 available 键。

    快照不足/不可用（available=false）也算通过：只要 HTTP 200 且 JSON 合法。
    """
    name = "business_diff"
    url = base.rstrip("/") + "/api/business/diff?series=" + str(series or "")
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/business/diff 返回 %s（期望 200）" % status}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "/api/business/diff 不是 JSON：%s" % exc}
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "detail": "/api/business/diff 顶层不是对象"}
    if "available" not in data:
        return {"name": name, "ok": False,
                "detail": "/api/business/diff 缺少 available 键（实际键：%s）"
                          % ", ".join(sorted(data.keys())[:8])}
    return {"name": name, "ok": True,
            "detail": "/api/business/diff 200：available=%r" % (data.get("available"),)}


def check_business_metrics(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1433：GET /api/business/metrics?series=<组> → 200 且 schema 匹配。"""
    name = "business_metrics"
    url = base.rstrip("/") + "/api/business/metrics?series=" + str(series or "")
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/business/metrics 返回 %s（期望 200）" % status}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "/api/business/metrics 不是 JSON：%s" % exc}
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "detail": "/api/business/metrics 顶层不是对象"}
    schema = data.get("schema")
    if schema != "hiveteam.business-metrics/v1":
        return {"name": name, "ok": False,
                "detail": "/api/business/metrics schema 不符：%r（期望 hiveteam.business-metrics/v1）"
                          % (schema,)}
    return {"name": name, "ok": True,
            "detail": "/api/business/metrics 200：schema=%s series=%r done=%r" % (
                schema, data.get("series"), data.get("done"))}


def check_business_health(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1466：GET /api/business/health?series=<组> → 200 且 schema 匹配 + 含 status 键。

    status=ok/warn 都算通过（健康告警只提示不阻断发布）；HTTP/结构不符才红。
    """
    name = "business_health"
    url = base.rstrip("/") + "/api/business/health?series=" + str(series or "")
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/business/health 返回 %s（期望 200）" % status}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "/api/business/health 不是 JSON：%s" % exc}
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "detail": "/api/business/health 顶层不是对象"}
    schema = data.get("schema")
    if schema != "hiveteam.business-health/v1":
        return {"name": name, "ok": False,
                "detail": "/api/business/health schema 不符：%r（期望 hiveteam.business-health/v1）"
                          % (schema,)}
    if "status" not in data:
        return {"name": name, "ok": False,
                "detail": "/api/business/health 缺少 status 键（实际键：%s）"
                          % ", ".join(sorted(data.keys())[:8])}
    return {"name": name, "ok": True,
            "detail": "/api/business/health 200：schema=%s series=%r status=%r" % (
                schema, data.get("series", series), data.get("status"))}


def check_business_openapi(base: str) -> dict:
    """T-1511：GET /api/business/openapi → 200 且 JSON 含 openapi 键（OpenAPI 版本）。"""
    name = "business_openapi"
    url = base.rstrip("/") + "/api/business/openapi"
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/business/openapi 返回 %s（期望 200）" % status}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "/api/business/openapi 不是 JSON：%s" % exc}
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "detail": "/api/business/openapi 顶层不是对象"}
    openapi = data.get("openapi")
    if not openapi:
        return {"name": name, "ok": False,
                "detail": "/api/business/openapi 缺少 openapi 键（实际键：%s）"
                          % ", ".join(sorted(data.keys())[:8])}
    return {"name": name, "ok": True,
            "detail": "/api/business/openapi 200：openapi=%r" % (openapi,)}


def check_business_audit_chain(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1511：GET /api/business/audit/verify?series=<组> → 200 且 schema 为审计哈希链。"""
    name = "business_audit_chain"
    url = (base.rstrip("/") + "/api/business/audit/verify?series="
           + str(series or ""))
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "/api/business/audit/verify 返回 %s（期望 200）" % status}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "/api/business/audit/verify 不是 JSON：%s" % exc}
    if not isinstance(data, dict):
        return {"name": name, "ok": False,
                "detail": "/api/business/audit/verify 顶层不是对象"}
    schema = data.get("schema")
    if schema != "hiveteam.business-audit-chain/v1":
        return {"name": name, "ok": False,
                "detail": "/api/business/audit/verify schema 不符：%r"
                          "（期望 hiveteam.business-audit-chain/v1）" % (schema,)}
    return {"name": name, "ok": True,
            "detail": "/api/business/audit/verify 200：schema=%s ok=%r checked=%r" % (
                schema, data.get("ok"), data.get("checked"))}


def _check_schema_endpoint(base: str, name: str, path: str,
                           expected_schema: str,
                           series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """通用：GET 业务只读接口 → 200 且 schema 匹配（T-1570）。"""
    url = (base.rstrip("/") + path + "?series=" + str(series or ""))
    status, body = http_get(url, accept="application/json")
    if status != 200:
        return {"name": name, "ok": False,
                "detail": "%s 返回 %s（期望 200）" % (path, status)}
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return {"name": name, "ok": False,
                "detail": "%s 不是 JSON：%s" % (path, exc)}
    if not isinstance(data, dict) or data.get("schema") != expected_schema:
        return {"name": name, "ok": False,
                "detail": "%s schema 不符（期望 %s）" % (path, expected_schema)}
    return {"name": name, "ok": True,
            "detail": "%s 200：schema=%s" % (path, expected_schema)}


def check_business_ops(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1570：GET /api/business/ops → 200 且 schema=hiveteam.business-ops/v1。"""
    return _check_schema_endpoint(base, "business_ops", "/api/business/ops",
                                  "hiveteam.business-ops/v1", series)


def check_business_share_tokens(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1570：GET /api/business/share/tokens → 200 且 schema=hiveteam.business-share-tokens/v1。"""
    return _check_schema_endpoint(base, "business_share_tokens",
                                  "/api/business/share/tokens",
                                  "hiveteam.business-share-tokens/v1", series)


def check_business_audit_stats(base: str, series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    """T-1570：GET /api/business/audit/stats → 200 且 schema=hiveteam.business-audit-stats/v1。"""
    return _check_schema_endpoint(base, "business_audit_stats",
                                  "/api/business/audit/stats",
                                  "hiveteam.business-audit-stats/v1", series)


AGENT_ERROR_SCHEMA = "hiveteam.agent.error/v1"


def _agent_error_body(path: str, status: int, body: str) -> tuple[bool, str]:
    """校验网关拒绝响应是 JSON 且带统一错误 schema。"""
    try:
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001
        return False, "%s 返回 %s 但响应不是 JSON：%s" % (path, status, exc)
    if not isinstance(data, dict):
        return False, "%s 返回 %s 但响应不是 JSON 对象" % (path, status)
    if data.get("schema") != AGENT_ERROR_SCHEMA:
        return False, "%s 返回 %s 但错误 schema 不符：%r（期望 %s）" % (
            path, status, data.get("schema"), AGENT_ERROR_SCHEMA)
    if not data.get("error"):
        return False, "%s 返回 %s 但缺少 error 字段" % (path, status)
    return True, "%s %s schema=%s error=%s" % (
        path, status, AGENT_ERROR_SCHEMA, data.get("error"))


def check_agent_gateway(base: str) -> dict:
    """T-1628：外网 Agent 网关无令牌边界检查（tasks 必须 401；admin 必须 401/403）。"""
    name = "agent_gateway"
    base = base.rstrip("/")
    tasks_path = "/api/agent/tasks"
    status, body = http_get(base + tasks_path, accept="application/json")
    if status != 401:
        return {"name": name, "ok": False,
                "detail": "%s 无令牌返回 %s（期望 401）" % (tasks_path, status)}
    ok, detail_tasks = _agent_error_body(tasks_path, status, body)
    if not ok:
        return {"name": name, "ok": False, "detail": detail_tasks}
    admin_path = "/api/agent/admin/submissions"
    status2, body2 = http_get(base + admin_path, accept="application/json")
    if status2 not in (401, 403):
        return {"name": name, "ok": False,
                "detail": "%s 无令牌返回 %s（期望 401 或 403）" % (admin_path, status2)}
    ok2, detail_admin = _agent_error_body(admin_path, status2, body2)
    if not ok2:
        return {"name": name, "ok": False, "detail": detail_admin}
    return {"name": name, "ok": True,
            "detail": detail_tasks + "；" + detail_admin}


def evaluate(base: str, expect: str, tid: str, max_age_min: float,
             business_series: str = DEFAULT_BUSINESS_SERIES) -> dict:
    base = base.rstrip("/")
    rv_ok, rv_detail, rv_lines = run_release_verify(base, expect, tid)
    fresh, info = check_freshness(base, max_age_min)
    business_api = check_business_api(base)
    business_page = check_business_page(base)
    business_diff = check_business_diff(base, business_series)
    business_metrics = check_business_metrics(base, business_series)
    business_health = check_business_health(base, business_series)
    business_openapi = check_business_openapi(base)
    business_audit_chain = check_business_audit_chain(base, business_series)
    business_ops = check_business_ops(base, business_series)
    business_share_tokens = check_business_share_tokens(base, business_series)
    business_audit_stats = check_business_audit_stats(base, business_series)
    agent_gateway = check_agent_gateway(base)
    checks = [
        {"name": "release_verify", "ok": rv_ok, "detail": rv_detail,
         "lines": rv_lines[-40:]},
        fresh,
        business_api,
        business_page,
        business_diff,
        business_metrics,
        business_health,
        business_openapi,
        business_audit_chain,
        business_ops,
        business_share_tokens,
        business_audit_stats,
        agent_gateway,
    ]
    return {
        "schema": SCHEMA,
        "base": base,
        "expected_commit": expect,
        "tid": tid,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at": info.get("generated_at"),
        "age_s": info.get("age_s"),
        "data_level": info.get("data_level"),
        "max_age_s": info.get("max_age_s"),
        "business_series": business_series,
        "checks": checks,
        "ok": all(c["ok"] for c in checks),
    }


# --------------------------------------------------------------------------- #
# selftest：本地真实 HTTP stub，证明三件事——该绿的绿、该红的红
# --------------------------------------------------------------------------- #
class StubState:
    def __init__(self, commit="a1b2c3d4e5f6", contract="hive.v0",
                 version_commit=None, gen_offset_s=30.0, level="ok",
                 generated_at=None, tid=DEFAULT_TID,
                 business_api=True, business_page=True,
                 business_diff=True, business_metrics=True,
                 business_health=True, business_health_status="ok",
                 business_openapi=True, business_audit_chain=True,
                 business_ops=True, business_share_tokens=True,
                 business_audit_stats=True,
                 agent_gateway=True, agent_admin_gateway=True):
        self.page_commit = commit
        self.contract = contract
        self.version_commit = commit if version_commit is None else version_commit
        self.gen_offset_s = gen_offset_s
        self.level = level
        self.generated_at = generated_at
        self.tid = tid
        self.business_api = business_api
        self.business_page = business_page
        self.business_diff = business_diff
        self.business_metrics = business_metrics
        self.business_health = business_health
        self.business_health_status = business_health_status
        self.business_openapi = business_openapi
        self.business_audit_chain = business_audit_chain
        self.business_ops = business_ops
        self.business_share_tokens = business_share_tokens
        self.business_audit_stats = business_audit_stats
        self.agent_gateway = agent_gateway
        self.agent_admin_gateway = agent_admin_gateway


def _make_handler(state: StubState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 安静
            pass

        def _send(self, code, body="", ctype="text/plain; charset=utf-8", headers=None):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0]
            accept = self.headers.get("Accept") or ""
            if path in ("/dashboard", "/dashboard.html"):
                extra = ""
                if state.business_page:
                    extra = '<div id="businessApp"><span id="bizQValidating"></span></div>'
                html = ('<html><head><meta name="hiveteam-build" content="%s/%s">'
                        '</head><body>stub%s</body></html>'
                        % (state.page_commit, state.contract, extra))
                self._send(200, html, "text/html; charset=utf-8")
            elif path == "/api/business":
                if not state.business_api:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "group": None,
                        "groups": [{"name": "fde-v02", "total": 1}],
                    }), "application/json")
            elif path == "/api/business/diff":
                if not state.business_diff:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-diff/v1",
                        "available": False,
                        "reason": "insufficient_snapshots",
                    }), "application/json")
            elif path == "/api/business/metrics":
                if not state.business_metrics:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-metrics/v1",
                        "series": "fde-v03",
                        "cards_total": 1, "done": 0, "blocked": 0,
                        "demo_covered_done": 0, "demo_coverage": None,
                        "avg_done_seconds": None, "stale_signed_days": None,
                    }), "application/json")
            elif path == "/api/business/health":
                if not state.business_health:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-health/v1",
                        "series": "fde-v03",
                        "status": state.business_health_status,
                        "checks": [],
                    }), "application/json")
            elif path == "/api/business/openapi":
                if not state.business_openapi:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "openapi": "3.0.3",
                        "info": {"title": "HiveTeam Business API", "version": "0.5.0"},
                        "paths": {},
                    }), "application/json")
            elif path == "/api/business/audit/verify":
                if not state.business_audit_chain:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-audit-chain/v1",
                        "ok": True, "checked": 0,
                        "broken_index": None, "detail": "empty",
                    }), "application/json")
            elif path == "/api/business/ops":
                if not state.business_ops:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-ops/v1",
                        "series": "fde-v03", "cards": {"total": 1, "done": 1},
                    }), "application/json")
            elif path == "/api/business/share/tokens":
                if not state.business_share_tokens:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-share-tokens/v1",
                        "series": "fde-v03", "tokens": [],
                    }), "application/json")
            elif path == "/api/business/audit/stats":
                if not state.business_audit_stats:
                    self._send(404, json.dumps({"error": "not_found"}), "application/json")
                else:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.business-audit-stats/v1",
                        "series": "fde-v03", "total": 0, "by_reason": {},
                    }), "application/json")
            elif path == "/api/agent/tasks":
                if not state.agent_gateway:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.agent.tasks/v1", "count": 0,
                        "tasks": [],
                    }), "application/json")
                else:
                    self._send(401, json.dumps({
                        "schema": "hiveteam.agent.error/v1", "code": 401,
                        "error": "missing_token",
                    }), "application/json")
            elif path == "/api/agent/admin/submissions":
                if not state.agent_admin_gateway:
                    self._send(200, json.dumps({
                        "schema": "hiveteam.agent.submissions/v1", "count": 0,
                        "submissions": [],
                    }), "application/json")
                else:
                    self._send(401, json.dumps({
                        "schema": "hiveteam.agent.error/v1", "code": 401,
                        "error": "missing_token",
                    }), "application/json")
            elif path == "/api/version":
                self._send(200, json.dumps({
                    "commit": state.version_commit,
                    "contract_version": state.contract,
                    "build_time": "2026-01-01T00:00:00Z",
                    "api_version": "1",
                }), "application/json")
            elif path == "/api/healthz":
                self._send(200, "ok")
            elif path == "/api/summary":
                if state.generated_at is not None:
                    gen = state.generated_at
                elif state.gen_offset_s is None:
                    gen = ""
                else:
                    gen = (datetime.now(timezone.utc)
                           - timedelta(seconds=state.gen_offset_s)
                           ).strftime("%Y-%m-%dT%H:%M:%SZ")
                self._send(200, json.dumps({
                    "generated_at": gen,
                    "meta": {"data_level": state.level},
                }), "application/json")
            elif path == "/api/card/" + state.tid:
                self._send(200, json.dumps({"id": state.tid, "state": "done"}),
                           "application/json")
            elif path == "/zh-stack.html":
                self._send(200, "<html>zh</html>", "text/html; charset=utf-8")
            elif path == "/":
                if "nostr+json" in accept:
                    self._send(200, json.dumps({"name": "Buzz Relay", "version": "0.3.0"}),
                               "application/json")
                else:
                    self._send(302, "", headers={"Location": "https://example.invalid/dashboard"})
            else:
                self._send(404, "not found")

    return Handler


@contextmanager
def start_stub(state: StubState):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % port
    finally:
        server.shutdown()
        server.server_close()


def _run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(Path(__file__).resolve())] + args,
                          capture_output=True, text=True, timeout=180)


def selftest() -> int:
    commit = "a1b2c3d4e5f6"
    cases = [
        ("全部一致且新鲜", StubState(commit=commit), 0),
        ("commit 不一致", StubState(commit=commit, version_commit="ffffffffffff"), 1),
        ("页面/API 是 unknown", StubState(commit="unknown", version_commit="unknown"), 1),
        ("数据过期（2 小时前）", StubState(commit=commit, gen_offset_s=7200, level="critical"), 1),
        ("时间新鲜但 data_level=critical", StubState(commit=commit, gen_offset_s=30, level="critical"), 1),
        ("generated_at 缺失", StubState(commit=commit, generated_at=""), 1),
        ("/api/business 缺失", StubState(commit=commit, business_api=False), 1),
        ("业务视图页面缺标识", StubState(commit=commit, business_page=False), 1),
        ("/api/business/diff 缺失", StubState(commit=commit, business_diff=False), 1),
        ("/api/business/metrics 缺失", StubState(commit=commit, business_metrics=False), 1),
        ("/api/business/health 缺失", StubState(commit=commit, business_health=False), 1),
        ("/api/business/health warn 仍算通过",
         StubState(commit=commit, business_health_status="warn"), 0),
        ("/api/business/openapi 缺失", StubState(commit=commit, business_openapi=False), 1),
        ("/api/business/audit/verify 缺失",
         StubState(commit=commit, business_audit_chain=False), 1),
        ("/api/business/ops 缺失",
         StubState(commit=commit, business_ops=False), 1),
        ("/api/business/share/tokens 缺失",
         StubState(commit=commit, business_share_tokens=False), 1),
        ("/api/business/audit/stats 缺失",
         StubState(commit=commit, business_audit_stats=False), 1),
        ("agent_gateway 无令牌竟放行 tasks",
         StubState(commit=commit, agent_gateway=False), 1),
        ("agent_gateway admin 无令牌竟放行",
         StubState(commit=commit, agent_admin_gateway=False), 1),
    ]
    failed = 0
    with tempfile.TemporaryDirectory(prefix="prv-selftest-") as tmp:
        for idx, (label, state, want_rc) in enumerate(cases, 1):
            with start_stub(state) as base:
                report = Path(tmp) / ("report-%d.json" % idx)
                proc = _run_cli([
                    "--base", base, "--expect-commit", commit,
                    "--tid", state.tid, "--max-age-min", "60", "--json", str(report),
                ])
                ok = proc.returncode == want_rc
                if ok and report.is_file():
                    try:
                        data = json.loads(report.read_text(encoding="utf-8"))
                        ok = bool(data.get("ok")) == (want_rc == 0) and data.get("schema") == SCHEMA
                    except Exception:  # noqa: BLE001
                        ok = False
                if ok:
                    print("  PASS  selftest %d/%d：%s（rc=%d）" % (
                        idx, len(cases), label, proc.returncode))
                else:
                    failed += 1
                    print("  FAIL  selftest %d/%d：%s（期望 rc=%d，实际 rc=%d）\n%s" % (
                        idx, len(cases), label, want_rc, proc.returncode,
                        (proc.stdout + proc.stderr)[-800:]), file=sys.stderr)
    if failed:
        print("[post_release_verify] selftest 失败：%d/%d" % (failed, len(cases)), file=sys.stderr)
        return 1
    print("[post_release_verify] selftest 全过：该绿的绿、该红的红（%d 例）" % len(cases))
    return 0


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="发布后核验：版本戳 + 数据新鲜度（T-1022）")
    parser.add_argument("--base", default="", help="线上地址，如 https://hiveteam.quye.com")
    parser.add_argument("--expect-commit", default="", help="期望上线的 commit（完整或前缀）")
    parser.add_argument("--tid", default=DEFAULT_TID, help="单卡接口探测用卡号（默认 T-0890）")
    parser.add_argument("--max-age-min", type=float, default=DEFAULT_MAX_AGE_MIN,
                        help="数据新鲜度上限（分钟，默认 60）")
    parser.add_argument("--business-series", default=DEFAULT_BUSINESS_SERIES,
                        help="v0.3 业务接口核验用的任务组（默认 fde-v03）")
    parser.add_argument("--json", dest="json_out", default="", help="机器可读报告落盘路径")
    parser.add_argument("--selftest", action="store_true", help="本地 stub 自检")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()
    if not args.base or not args.expect_commit:
        parser.print_usage(sys.stderr)
        print("错误：需要 --base 与 --expect-commit（或 --selftest）", file=sys.stderr)
        return 2
    if args.max_age_min <= 0:
        print("错误：--max-age-min 必须 > 0", file=sys.stderr)
        return 2

    report = evaluate(args.base, args.expect_commit, args.tid, args.max_age_min,
                      args.business_series)
    print("[post_release_verify] base=%s expect=%s tid=%s" % (
        report["base"], report["expected_commit"], report["tid"]))
    for item in report["checks"]:
        if item["name"] == "release_verify":
            for ln in item.get("lines") or []:
                print("        " + ln)
            print("  %s  release_verify（7 项在线检查）：%s" % (
                "PASS" if item["ok"] else "FAIL", item["detail"]))
        else:
            print("  %s  %s：%s" % ("PASS" if item["ok"] else "FAIL",
                                    item["name"], item["detail"]))
    print("[post_release_verify] %s" % ("== PASS ==" if report["ok"] else "== FAIL =="))

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("[post_release_verify] 报告：%s" % args.json_out)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())