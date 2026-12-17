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
def run_release_verify(base: str, expect: str, tid: str) -> tuple[bool, str, list[str]]:
    """子进程调用 release_verify.sh（保持 7 项检查的单一来源）。"""
    if not RELEASE_VERIFY.is_file():
        return False, "缺 %s" % RELEASE_VERIFY, []
    cmd = ["sh", str(RELEASE_VERIFY), "--base", base,
           "--expect-commit", expect, "--tid", tid]
    # 落临时文件而不是 PIPE：release_verify.sh --selftest 会留一个后台 stub，
    # 用 PIPE 时 capture_output 要等 fd 全关，可能被后台进程拖到超时。
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as fh:
            proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, timeout=180)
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


def evaluate(base: str, expect: str, tid: str, max_age_min: float) -> dict:
    base = base.rstrip("/")
    rv_ok, rv_detail, rv_lines = run_release_verify(base, expect, tid)
    fresh, info = check_freshness(base, max_age_min)
    checks = [
        {"name": "release_verify", "ok": rv_ok, "detail": rv_detail,
         "lines": rv_lines[-40:]},
        fresh,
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
        "checks": checks,
        "ok": all(c["ok"] for c in checks),
    }


# --------------------------------------------------------------------------- #
# selftest：本地真实 HTTP stub，证明三件事——该绿的绿、该红的红
# --------------------------------------------------------------------------- #
class StubState:
    def __init__(self, commit="a1b2c3d4e5f6", contract="hive.v0",
                 version_commit=None, gen_offset_s=30.0, level="ok",
                 generated_at=None, tid=DEFAULT_TID):
        self.page_commit = commit
        self.contract = contract
        self.version_commit = commit if version_commit is None else version_commit
        self.gen_offset_s = gen_offset_s
        self.level = level
        self.generated_at = generated_at
        self.tid = tid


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
                html = ('<html><head><meta name="hiveteam-build" content="%s/%s">'
                        '</head><body>stub</body></html>'
                        % (state.page_commit, state.contract))
                self._send(200, html, "text/html; charset=utf-8")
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

    report = evaluate(args.base, args.expect_commit, args.tid, args.max_age_min)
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