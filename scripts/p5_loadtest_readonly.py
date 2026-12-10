#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读压测：N 并发连接 + 全量 REQ，量内存峰值与错误率（T-0749 / M0 判据）。

判据（docs/agent-社区-开发计划-v1.md M0）：
    200 并发 REQ 内存峰值 < 3G、无 5xx、断流后自动恢复。

必须打**预发/本机**，不要对线上 relay 直接打 200 并发（卡面「要求 1」）。

用法：
    # 只读快照（不连网、不压测）：把上次实测数字打出来
    python3 scripts/p5_loadtest_readonly.py --report-only

    # 真压测：200 连接，每连接一个全量 REQ（不带 limit，模拟爬虫最坏形态）
    P5_NSEC=nsec1... python3 scripts/p5_loadtest_readonly.py \\
        --url ws://127.0.0.1:8443/ --conns 200 --max-events 3G

    # 只看连接与错误率，不采 docker 内存（没有 docker 的机器）
    python3 scripts/p5_loadtest_readonly.py --url ws://... --no-docker

采集口径（不编造数字）：
    * 内存：每 --sample-interval 秒跑一次 `docker stats --no-stream`，
      把 --containers 里列出的容器内存加总，取**峰值**；拿不到 docker 时
      如实标 data_gap，绝不用估算值冒充。
    * 5xx：WS 握手阶段的 HTTP 状态码（guard 连接超限回 503 会被单独计数）；
    * 断流恢复：主压测后强关所有连接，等 --recover-wait 秒，再单连接
      REQ 到 EOSE，成功才记 recovered=true。

退出码：0 = 达标（峰值<阈值 且 5xx=0 且 恢复成功）；1 = 不达标；2 = 用法/环境错。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from comms.client import RelayClient, RelayError, AuthError, QueryClosed
    from comms.ws import WebSocketError
except Exception as exc:  # pragma: no cover - 只在仓库不完整时触发
    print("导入 comms 失败（要在仓库根跑）：%s" % exc, file=sys.stderr)
    raise SystemExit(2)

DEFAULT_MEM_LIMIT = "3G"
DEFAULT_CONTAINERS = "relay,redis,minio,dashboard-api,caddy,guard"

# 上次 2C4G 预发实测（docs/p4-压测报告.md 同源；20 连接 / 30 秒 SSE）
RECORDED = {
    "source": "2026-12-08 生产 ECS 2C4G，20 条 SSE / 30 秒（P4 基线，非本卡 200 并发）",
    "peak_mib": 227.87,
    "conns": 20,
    "http_5xx": 0,
}


def parse_size(text: str) -> float:
    """'3G' / '3072MiB' / '2.5GiB' → MiB。"""
    m = re.match(r"^\s*([0-9.]+)\s*([KMGT]i?B?)?\s*$", text, re.I)
    if not m:
        raise ValueError("看不懂的容量：%r" % text)
    value = float(m.group(1))
    unit = (m.group(2) or "M").upper().rstrip("B").rstrip("I")
    factor = {"K": 1 / 1024.0, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024}.get(unit[0], 1.0)
    return value * factor


_MEM_RE = re.compile(r"([0-9.]+)\s*([KMGT]i?B?)", re.I)


def parse_docker_mem(field: str) -> float | None:
    """'12.34MiB / 1GiB' → 12.34（MiB）。"""
    m = _MEM_RE.search(field or "")
    if not m:
        return None
    return parse_size(m.group(1) + m.group(2))


class MemSampler(threading.Thread):
    def __init__(self, containers, interval, docker="docker"):
        super().__init__(daemon=True)
        self.containers = [c.strip() for c in containers if c.strip()]
        self.interval = interval
        self.docker = docker
        self.samples = []       # [(ts, total_mib, {name: mib})]
        self.error = ""
        self._stop = threading.Event()

    def run(self):
        while not self._stop.wait(self.interval):
            total, per = self._sample()
            if total is not None:
                self.samples.append((time.time(), total, per))

    def stop(self):
        self._stop.set()

    def _sample(self):
        try:
            out = subprocess.run(
                [self.docker, "stats", "--no-stream", "--format",
                 "{{.Name}}\t{{.MemUsage}}"],
                capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            self.error = "%s: %s" % (type(exc).__name__, exc)
            return None, {}
        if out.returncode != 0:
            self.error = (out.stderr or "docker stats 失败").strip()[:200]
            return None, {}
        total = 0.0
        per = {}
        for line in out.stdout.splitlines():
            name, _, mem = line.partition("\t")
            if self.containers and not any(c in name for c in self.containers):
                continue
            mib = parse_docker_mem(mem)
            if mib is None:
                continue
            per[name] = mib
            total += mib
        if not per:
            return None, {}
        return total, per

    def peak(self):
        if not self.samples:
            total, per = self._sample()
            if total is not None:
                self.samples.append((time.time(), total, per))
        if not self.samples:
            return None
        return max(self.samples, key=lambda s: s[1])


class Worker(threading.Thread):
    def __init__(self, idx, args, barrier, results, lock):
        super().__init__(daemon=True)
        self.idx = idx
        self.args = args
        self.barrier = barrier
        self.results = results
        self.lock = lock
        self.client = None

    def run(self):
        rec = {"i": self.idx, "ok": False, "http_status": None, "events": 0,
               "eose": False, "capped": False, "error": "", "ms": None}
        started = None
        try:
            self.barrier.wait(timeout=60)
            started = time.monotonic()
            self.client = RelayClient(self.args.url, secret=self.args.nsec,
                                     timeout=self.args.timeout)
            self.client.connect(auth=bool(self.args.nsec))
            flt = json.loads(self.args.filter)
            try:
                events = self.client.query([flt], timeout=self.args.timeout)
                rec["events"] = len(events)
                rec["eose"] = True
            except QueryClosed as exc:
                rec["capped"] = True
                rec["error"] = "CLOSED: %s" % exc
            rec["ok"] = True
        except AuthError as exc:
            rec["error"] = "auth: %s" % exc
            rec["http_status"] = 401
        except RelayError as exc:
            msg = str(exc)
            rec["error"] = msg
            m = re.search(r"(\d{3})", msg)
            if m:
                rec["http_status"] = int(m.group(1))
        except (OSError, WebSocketError) as exc:
            rec["error"] = "%s: %s" % (type(exc).__name__, exc)
        except Exception as exc:  # noqa: BLE001 - 压测不能因为一条连接崩掉整轮
            rec["error"] = "%s: %s" % (type(exc).__name__, exc)
        finally:
            if started is not None:
                rec["ms"] = int((time.monotonic() - started) * 1000)
            # 一轮 REQ 结束就断开：压测要模拟「爬虫连上、拉完就走」，
            # 也让护栏的并发计数及时回落（否则恢复探针会被自己的残留连接挡住）。
            self.kill()
            with self.lock:
                self.results.append(rec)

    def kill(self):
        try:
            if self.client:
                self.client.close()
        except Exception:  # noqa: BLE001
            pass


def run_probe(args):
    """断流恢复探针：连上、REQ、等 EOSE。

    刚压完的一瞬间上游可能还在回收连接（护栏会回 503），所以这里按
    --recover-wait 的时间窗**重试**，窗口内任一次成功即算恢复；
    全失败才记 recovered=false（并把最后一次错误带出去）。
    """
    deadline = time.monotonic() + max(0.5, float(args.recover_wait))
    last = ""
    while True:
        c = RelayClient(args.url, secret=args.nsec, timeout=args.timeout)
        try:
            c.connect(auth=bool(args.nsec))
            c.query([json.loads(args.filter)], timeout=args.timeout)
            return True, ""
        except Exception as exc:  # noqa: BLE001
            last = "%s: %s" % (type(exc).__name__, exc)
        finally:
            c.close()
        if time.monotonic() >= deadline:
            return False, last
        time.sleep(0.5)


def main(argv=None):
    p = argparse.ArgumentParser(description="只读压测：N 并发全量 REQ + 内存峰值")
    p.add_argument("--url", default=os.environ.get("P5_URL", "ws://127.0.0.1:8443/"))
    p.add_argument("--conns", type=int, default=200)
    p.add_argument("--filter", default='{"kinds": [1, 30023, 30315]}',
                   help="REQ 过滤器（JSON）；默认不带 limit，模拟全量拉取")
    p.add_argument("--nsec", default=os.environ.get("P5_NSEC", ""),
                   help="可选：NIP-42 认证私钥（不给＝匿名读）")
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--max-events", default=DEFAULT_MEM_LIMIT,
                   help="内存峰值阈值，默认 3G")
    p.add_argument("--containers", default=DEFAULT_CONTAINERS,
                   help="docker stats 里要加总的容器名片段，逗号分隔")
    p.add_argument("--sample-interval", type=float, default=2.0)
    p.add_argument("--docker", default=os.environ.get("P5_DOCKER", "docker"))
    p.add_argument("--no-docker", action="store_true", help="不采内存（只量连接/错误率）")
    p.add_argument("--recover-wait", type=float, default=3.0)
    p.add_argument("--kick-ratio", type=float, default=0.3,
                   help="压测中途强关多少比例的连接，用来测「断流恢复」")
    p.add_argument("--report-only", action="store_true", help="只打上次实测快照")
    p.add_argument("--out", default="", help="把 JSON 报告写到这个路径")
    args = p.parse_args(argv)

    limit_mib = parse_size(args.max_events)

    if args.report_only:
        print("上次实测（非本卡 200 并发，仅作基线参照）：")
        print(json.dumps(RECORDED, ensure_ascii=False, indent=2))
        print("结论：report-only 不产生新数字；200 并发判据需真压测。")
        return 0

    sampler = None
    if not args.no_docker:
        sampler = MemSampler(args.containers.split(","), args.sample_interval,
                             docker=args.docker)
        sampler.start()

    barrier = threading.Barrier(max(1, args.conns))
    results, lock = [], threading.Lock()
    workers = [Worker(i, args, barrier, results, lock) for i in range(args.conns)]
    t0 = time.monotonic()
    for w in workers:
        w.start()

    # 中途强关一部分连接：模拟客户端断流，后面看 relay/guard 是否还能接新连接
    kick_after = max(1.0, args.timeout * 0.5)
    time.sleep(min(kick_after, 10.0))
    kicked = 0
    for w in workers[: int(len(workers) * args.kick_ratio)]:
        if w.is_alive():
            w.kill()
            kicked += 1
    for w in workers:
        w.join(timeout=args.timeout + 15)
    elapsed = time.monotonic() - t0

    if sampler:
        sampler.stop()
        sampler.join(timeout=5)

    ok = [r for r in results if r["ok"]]
    errs = [r for r in results if not r["error"] and not r["ok"]]
    capped = [r for r in results if r["capped"]]
    http_5xx = [r for r in results if (r["http_status"] or 0) >= 500]
    auth_fail = [r for r in results if (r["http_status"] or 0) in (401, 403)]
    events_total = sum(r["events"] for r in results)
    latency = sorted(r["ms"] for r in ok if r["ms"] is not None)

    # 给上下游一点回收时间，再在 --recover-wait 窗口内重试探针
    time.sleep(min(1.0, max(0.2, args.recover_wait)))
    recovered, recover_err = run_probe(args)

    peak = sampler.peak() if sampler else None
    peak_mib = round(peak[1], 2) if peak else None
    per_container = peak[2] if peak else {}

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "url": args.url,
        "conns_target": args.conns,
        "conns_ok": len(ok),
        "conns_error": len([r for r in results if r["error"] and not r["capped"]]),
        "conns_capped": len(capped),
        "auth_required": len(auth_fail),
        "http_5xx": len(http_5xx),
        "events_total": events_total,
        "latency_ms": {
            "p50": latency[len(latency) // 2] if latency else None,
            "max": latency[-1] if latency else None,
        },
        "kicked": kicked,
        "recovered": recovered,
        "recover_error": recover_err,
        "elapsed_s": round(elapsed, 2),
        "mem_peak_mib": peak_mib,
        "mem_limit_mib": limit_mib,
        "mem_per_container": per_container,
        "mem_source": ("docker stats 采样 %d 次" % len(sampler.samples)) if sampler and sampler.samples else "未采到",
        "mem_gap": (sampler.error if sampler and not sampler.samples else ""),
    }
    report["pass"] = bool(
        peak_mib is not None and peak_mib < limit_mib
        and not http_5xx and recovered and len(ok) > 0)

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                  encoding="utf-8")

    print("== 只读压测报告 ==")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if peak_mib is None and not args.no_docker:
        print("注意：没采到内存（%s），内存判据本次不成立；这不算达标。"
              % (report["mem_gap"] or "docker 不可用"))
    if auth_fail:
        print("注意：%d 条连接需要 NIP-42 认证（给 --nsec 才能读到事件）。"
              % len(auth_fail))
    print("结论：%s" % ("PASS" if report["pass"] else "FAIL / 数据不足"))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
