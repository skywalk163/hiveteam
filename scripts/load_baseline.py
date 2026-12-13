#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布前负载基线（G3-T05 第 6 条）：50 个 SSE 客户端 + 内存峰值判据。

判据（照卡面）：内存峰值 ≤ `docs/p4-压测报告.md` 基线 227.87 MiB 的 1.5 倍（≈341.8 MiB），
且 < 1 GiB；50 条 SSE 在观测窗口内不掉线。

**本脚本只量本机**。2C4G 规格的复跑属于发布前动作，必须在那台机器上跑同一脚本：
    python3 scripts/load_baseline.py --clients 50 --seconds 30 --report /tmp/load.json
脚本会把本机规格（核数 / 内存）写进报告，规格不符时结论只能记 `pending`，不能算 PASS。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE_MIB = 227.87          # docs/p4-压测报告.md 的六件套合计峰值
ALLOW_MIB = BASE_MIB * 1.5  # 1.5 倍余量
HARD_MIB = 1024.0           # 绝对上限 1 GiB


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def rss_mib(pid: int) -> float:
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], text=True,
                             capture_output=True, timeout=10).stdout.strip()
        return round(int(out) / 1024.0, 2) if out else 0.0
    except (subprocess.SubprocessError, ValueError):
        return 0.0


def host_facts() -> dict:
    def sysctl(key):
        for exe in ("sysctl", "/usr/sbin/sysctl"):
            try:
                return subprocess.run([exe, "-n", key], text=True,
                                      capture_output=True, timeout=10).stdout.strip()
            except (subprocess.SubprocessError, OSError):
                continue
        return ""

    cpu = sysctl("hw.ncpu")
    mem = sysctl("hw.memsize")
    if not mem:
        try:
            mem = str(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (OSError, ValueError):
            mem = ""
    return {"cpus": int(cpu) if cpu.isdigit() else (os.cpu_count() or None),
            "mem_gib": round(int(mem) / (1024 ** 3), 1) if mem.isdigit() else None,
            "platform": sys.platform}


class SseClient(threading.Thread):
    def __init__(self, url: str, stop_at: float):
        super().__init__(daemon=True)
        self.url = url
        self.stop_at = stop_at
        self.events = 0
        self.error = ""
        self.first_event_ms: float | None = None

    def run(self):
        started = time.time()
        try:
            with urllib.request.urlopen(self.url, timeout=15) as resp:
                for raw in resp:
                    if self.first_event_ms is None:
                        self.first_event_ms = round((time.time() - started) * 1000, 1)
                    if raw.strip():
                        self.events += 1
                    if time.time() >= self.stop_at:
                        break
        except Exception as exc:  # noqa: BLE001 —— 掉线就是要记下来
            self.error = "%s: %s" % (type(exc).__name__, exc)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="50 个 SSE 客户端 + 内存峰值")
    ap.add_argument("--clients", type=int, default=50)
    ap.add_argument("--seconds", type=float, default=30)
    ap.add_argument("--report", default="")
    ap.add_argument("--expect-cpus", type=int, default=2,
                    help="期望核数（默认 2，卡面要求 2C4G）；不符时结论只能记 pending")
    ap.add_argument("--expect-mem-gib", type=float, default=4.0,
                    help="期望内存 GiB（默认 4）；不符时结论只能记 pending")
    args = ap.parse_args(argv)

    facts = host_facts()
    spec_match = ((args.expect_cpus <= 0 or facts["cpus"] == args.expect_cpus)
                  and (args.expect_mem_gib <= 0
                       or (facts["mem_gib"] or 0) >= args.expect_mem_gib))
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / ("load-baseline-%d" % time.time())
    tmp.mkdir(parents=True, exist_ok=True)
    snapshot = tmp / "snap.json"
    snapshot.write_text(json.dumps({"ok": True, "cards": [], "events": [], "agents": []}),
                        encoding="utf-8")
    port = free_port()
    server = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "dashboard_api.py"),
                               "--serve", "--host", "127.0.0.1", "--port", str(port),
                               "--status-file", str(snapshot), "--cache-file", ""],
                              cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True)
    base = "http://127.0.0.1:%d" % port
    try:
        deadline = time.time() + 20
        ready = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/api/healthz", timeout=2) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        if not ready:
            print("dashboard_api 没起来：%s" % (server.stderr.read()[:300] if server.stderr else ""),
                  file=sys.stderr)
            return 2

        idle = rss_mib(server.pid)
        stop_at = time.time() + args.seconds
        clients = [SseClient(base + "/api/stream", stop_at) for _ in range(args.clients)]
        peak = idle
        samples = []
        for c in clients:
            c.start()
        while time.time() < stop_at:
            peak = max(peak, rss_mib(server.pid))
            samples.append(round(rss_mib(server.pid), 2))
            time.sleep(0.5)
        for c in clients:
            c.join(timeout=10)
        peak = max(peak, rss_mib(server.pid))
    finally:
        server.kill()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    dropped = [c for c in clients if c.error]
    events = sum(c.events for c in clients)
    no_event = [c for c in clients if c.events == 0 and not c.error]
    limit_pass = peak <= ALLOW_MIB and peak < HARD_MIB
    sse_intact = not dropped
    if not limit_pass or not sse_intact:
        verdict = "FAIL"
    elif not spec_match:
        verdict = "pending"   # 本机不是 2C4G：数字只能参考，不能顶 PASS
    else:
        verdict = "PASS"
    report = {
        "schema": "hiveteam.load-baseline.v1",
        "host": facts,
        "spec_expected": {"cpus": args.expect_cpus or None,
                          "mem_gib": args.expect_mem_gib or None},
        "spec_match": spec_match,
        "clients": args.clients,
        "seconds": args.seconds,
        "baseline_mib": BASE_MIB,
        "allow_mib": round(ALLOW_MIB, 2),
        "hard_mib": HARD_MIB,
        "idle_mib": idle,
        "peak_mib": peak,
        "samples": samples[-20:],
        "sse_events": events,
        "sse_clients_without_event": len(no_event),
        "sse_dropped": len(dropped),
        "sse_drop_errors": [c.error for c in dropped][:5],
        "memory_ok": limit_pass,
        "sse_ok": sse_intact,
        "verdict": verdict,
        "notes": [
            "峰值取自 dashboard_api 进程 RSS（不是容器合计）；容器口径要多进程求和。",
            "本机不是 2C4G 时 verdict 只能是 pending：发布前在 2C4G 机器复跑同一命令。",
        ],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
    return 0 if verdict in ("PASS", "pending") else 1


if __name__ == "__main__":
    raise SystemExit(main())
