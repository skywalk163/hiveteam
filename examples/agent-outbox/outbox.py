#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent 侧发件箱（outbox）：排队、退避重试、按 event_id 去重，再怼进 hiveteam 写入口。

只做三件事，不碰任务语义：
  1) 事件先落本地 `outbox.jsonl`：断网、服务挂了都不丢；
  2) 失败按 5s / 30s / 120s 退避（上限 5 次），不做无限重试；
  3) 同一 `event_id` 只上报一次——本地去重 + 服务端幂等，双保险。

它是**客户侧**的一个进程，不是 hiveteam 的功能：hiveteam 不为它加接口。

用法：
    # 入队一条事件（JSON 一行，字段同 POST /api/agent/report）
    python outbox.py --endpoint https://hiveteam.quye.com --token hv_... \
        --enqueue '{"event_id":"6f1c2a3b4d5e6f70","tid":"T-0908","action":"claim","agent":"a1","repo":"hiveteam","ts":1766000000}'

    # 把攒着的事件发出去（可放进 cron，每分钟跑一次）
    python outbox.py --endpoint https://hiveteam.quye.com --token hv_... --flush

    # 看攒了多少、卡在哪
    python outbox.py --status

    # 本地假服务上自测（判据）
    python outbox.py --self-test

退出码：0 正常；1 有事件没发出去（仍在排队或已判死）；2 用法错误。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

# 退避序列写死，够用就好：5s / 30s / 120s / 120s / 120s（共 5 次，约 6 分钟后判死）
BACKOFF = (5, 30, 120, 120, 120)
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}


def _now() -> int:
    return int(time.time())


class Outbox:
    """一个文件就是队列：`outbox.jsonl` 存事件，`<file>.state.json` 存每条的状态。"""

    def __init__(self, path: str = "outbox.jsonl", endpoint: str = "", token: str = "",
                 backoff=BACKOFF, timeout: float = 10.0, max_attempts: int | None = None):
        self.path = path
        self.state_path = path + ".state.json"
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.backoff = tuple(backoff)
        self.max_attempts = max_attempts or len(self.backoff)
        self.timeout = timeout
        self.state = self._load_state()

    # ---------- 落盘 ----------

    def _load_state(self) -> dict:
        if not os.path.exists(self.state_path):
            return {"events": {}}
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data.get("events"), dict):
                raise ValueError("events 不是字典")
            return data
        except Exception as exc:                      # 坏档不让整个队列停摆
            bad = f"{self.state_path}.bad-{_now()}"
            try:
                os.replace(self.state_path, bad)
                print(f"[outbox] 状态档坏了，已备份到 {bad}：{exc}", file=sys.stderr)
            except OSError:
                print(f"[outbox] 状态档坏了且备份失败：{exc}", file=sys.stderr)
            return {"events": {}}

    def _save_state(self) -> None:
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, self.state_path)

    def _append(self, event: dict) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    # ---------- 入队 ----------

    def enqueue(self, event: dict) -> bool:
        """入队。返回 False 表示这条 event_id 见过，直接丢弃（不重复占位）。"""
        eid = str(event.get("event_id") or "")
        if not eid:
            raise ValueError("事件缺 event_id（服务端也会拒，别浪费一次往返）")
        events = self.state["events"]
        if eid in events:
            prior = events[eid]
            print(f"[outbox] 跳过重复 {eid}（已 {prior['state']}，尝试 {prior['attempts']} 次）",
                  file=sys.stderr)
            return False
        self._append(event)
        events[eid] = {"state": "pending", "attempts": 0, "next_at": 0,
                       "last": "", "tid": event.get("tid", ""), "action": event.get("action", "")}
        self._save_state()
        return True

    def _read_events(self) -> dict:
        """读回所有事件体，按 event_id 建索引（后写的覆盖先写的，逻辑上不该有重复）。"""
        out = {}
        if not os.path.exists(self.path):
            return out
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue                          # 半行（断电）跳过，不炸整队
                if isinstance(ev, dict) and ev.get("event_id"):
                    out[str(ev["event_id"])] = ev
        return out

    # ---------- 上报 ----------

    def _post(self, event: dict) -> tuple[int, dict]:
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            f"{self.endpoint}/api/agent/report", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                try:
                    return resp.status, json.loads(raw)
                except json.JSONDecodeError:
                    return resp.status, {"raw": raw[:200]}
        except urllib.error.HTTPError as exc:          # 4xx/5xx 都走这里
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw[:200]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, {"error": str(exc)}              # 0 = 连不上，按可重试处理

    def flush(self, force: bool = False) -> dict:
        """把到点的事件发出去。返回 {"sent","pending","dead"} 计数。

        失败的事件若退避到 0（自测/本地联调）会当场重来，所以这里多轮推进；
        真退避是 5s 起，第二轮就自然停手，不会空转。
        """
        if not self.endpoint:
            raise ValueError("没给 --endpoint")
        total = {"sent": 0, "pending": 0, "dead": 0, "skipped": 0}
        for _ in range(self.max_attempts + 1):
            stats = self._pass(force)
            for k in ("sent", "pending", "dead"):
                total[k] += stats[k]
            total["skipped"] = stats["skipped"]          # 只保留最后一轮的「还没到点」
            if stats["pending"] == 0:
                break
        return total

    def _pass(self, force: bool) -> dict:
        events = self._read_events()
        stats = {"sent": 0, "pending": 0, "dead": 0, "skipped": 0}
        now = _now()
        for eid, meta in list(self.state["events"].items()):
            if meta["state"] != "pending":
                continue
            if not force and meta.get("next_at", 0) > now:
                stats["skipped"] += 1
                continue
            ev = events.get(eid)
            if ev is None:
                meta.update(state="dead", last="事件体不在 outbox.jsonl（被手工清过？）")
                stats["dead"] += 1
                continue

            status, payload = self._post(ev)
            meta["attempts"] += 1
            ok = status in (200, 202)
            if ok:
                meta.update(state="sent", last=f"{status} seq={payload.get('seq', '-')}",
                            next_at=0)
                stats["sent"] += 1
            elif status in RETRYABLE_STATUS or status == 0:
                retry_after = payload.get("retry_after") if isinstance(payload, dict) else None
                if meta["attempts"] >= self.max_attempts:
                    meta.update(state="dead",
                                last=f"{status} 连试 {meta['attempts']} 次未成功，判死等人工")
                    stats["dead"] += 1
                else:
                    wait = self.backoff[min(meta["attempts"] - 1, len(self.backoff) - 1)]
                    if isinstance(retry_after, (int, float)) and retry_after > wait:
                        wait = int(retry_after)          # 服务端说了算，但别比自己的退避更急
                    meta.update(state="pending", next_at=_now() + int(wait),
                                last=f"{status} 第 {meta['attempts']} 次失败，{wait}s 后重试")
                    stats["pending"] += 1
            else:
                # 4xx：契约错（令牌过期、字段非法、重复但内容冲突）。重试只会更错。
                code = payload.get("error") if isinstance(payload, dict) else ""
                meta.update(state="dead", last=f"{status} {code} 不重试（要人改）")
                stats["dead"] += 1
            self._save_state()
        return stats

    def status(self) -> dict:
        counts = {"pending": 0, "sent": 0, "dead": 0}
        for meta in self.state["events"].values():
            counts[meta["state"]] = counts.get(meta["state"], 0) + 1
        return counts


# ---------- 自测：本地假服务 ----------


class _FakeHandler(BaseHTTPRequestHandler):
    script: list = []                                  # 依次消费的响应码，空了就 202
    seen: list = []
    lock = threading.Lock()

    def do_POST(self):                                 # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            ev = {}
        with self.lock:
            self.seen.append(ev.get("event_id"))
            code = self.script.pop(0) if self.script else 202
            body = {"ok": code == 202, "receipt_id": f"r{len(self.seen):04d}",
                    "seq": len(self.seen), "duplicate": self.seen.count(ev.get("event_id")) > 1}
        payload = json.dumps(body).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):                       # 自测时别刷屏
        pass


def _serve() -> tuple[HTTPServer, str]:
    srv = HTTPServer(("127.0.0.1", 0), _FakeHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def self_test() -> int:
    import tempfile

    results = []

    def check(name, cond, detail):
        results.append((name, bool(cond), detail))
        print(f"[{'PASS' if cond else 'FAIL'}] {name}  {detail}")
        return cond

    srv, base = _serve()
    try:
        # 1) 正常上报
        with tempfile.TemporaryDirectory() as tmp:
            _FakeHandler.script, _FakeHandler.seen = [], []
            box = Outbox(os.path.join(tmp, "o.jsonl"), base, "hv_test", backoff=(0,))
            box.enqueue({"event_id": "a1b2c3d400000001", "tid": "T-0908", "action": "claim",
                         "agent": "a1", "repo": "hiveteam", "ts": _now()})
            stats = box.flush()
            check("正常上报", stats["sent"] == 1 and len(_FakeHandler.seen) == 1,
                  f"sent={stats['sent']} attempts={box.state['events']['a1b2c3d400000001']['attempts']}")

        # 2) 服务 500 重试两次后成功
        with tempfile.TemporaryDirectory() as tmp:
            _FakeHandler.script, _FakeHandler.seen = [500, 500], []
            box = Outbox(os.path.join(tmp, "o.jsonl"), base, "hv_test", backoff=(0, 0, 0))
            box.enqueue({"event_id": "a1b2c3d400000002", "tid": "T-0908", "action": "start",
                         "agent": "a1", "repo": "hiveteam", "ts": _now()})
            stats = box.flush()
            meta = box.state["events"]["a1b2c3d400000002"]
            check("服务 500 重试后入账", stats["sent"] == 1 and meta["attempts"] == 3,
                  f"attempts={meta['attempts']} state={meta['state']}")

        # 3) 同一 event_id 入队两次，只上报一次
        with tempfile.TemporaryDirectory() as tmp:
            _FakeHandler.script, _FakeHandler.seen = [], []
            box = Outbox(os.path.join(tmp, "o.jsonl"), base, "hv_test", backoff=(0,))
            ev = {"event_id": "a1b2c3d400000003", "tid": "T-0908", "action": "note",
                  "agent": "a1", "repo": "hiveteam", "ts": _now()}
            first = box.enqueue(ev)
            second = box.enqueue(ev)
            stats = box.flush()
            check("重复 event_id 只入账一次",
                  first and not second and stats["sent"] == 1 and len(_FakeHandler.seen) == 1,
                  f"enqueue={first}/{second} posts={len(_FakeHandler.seen)}")

        # 4) 4xx 不重试，直接判死等人工
        with tempfile.TemporaryDirectory() as tmp:
            _FakeHandler.script, _FakeHandler.seen = [403], []
            box = Outbox(os.path.join(tmp, "o.jsonl"), base, "hv_test", backoff=(0, 0, 0))
            box.enqueue({"event_id": "a1b2c3d400000004", "tid": "T-0908", "action": "submit",
                         "agent": "a1", "repo": "hiveteam", "ts": _now(), "evidence": "x"})
            stats = box.flush()
            meta = box.state["events"]["a1b2c3d400000004"]
            check("4xx 不重试", stats["dead"] == 1 and meta["attempts"] == 1
                  and len(_FakeHandler.seen) == 1,
                  f"attempts={meta['attempts']} last={meta['last']}")

        # 5) 断网：连不上不丢事件，等下次再发
        with tempfile.TemporaryDirectory() as tmp:
            _FakeHandler.script, _FakeHandler.seen = [], []
            box = Outbox(os.path.join(tmp, "o.jsonl"), base, "hv_test", backoff=(300, 300))
            ev = {"event_id": "a1b2c3d400000005", "tid": "T-0908", "action": "block",
                  "agent": "a1", "repo": "hiveteam", "ts": _now()}
            box.enqueue(ev)
            box.endpoint = "http://127.0.0.1:9"          # 没人监听
            down = box.flush()
            still_there = box.state["events"]["a1b2c3d400000005"]["state"] == "pending"
            box.endpoint = base
            up = box.flush(force=True)
            check("断网不丢、恢复后补齐",
                  down["sent"] == 0 and down["dead"] == 0 and still_there and up["sent"] == 1,
                  f"断网 sent={down['sent']} 仍 pending={still_there} 恢复 sent={up['sent']}")
    finally:
        srv.shutdown()
        srv.server_close()

    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} 通过")
    return 0 if not failed else 1


# ---------- CLI ----------


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="agent 侧发件箱：排队 / 重试 / 去重")
    ap.add_argument("--endpoint", default=os.environ.get("HIVE_ENDPOINT", ""))
    ap.add_argument("--token", default=os.environ.get("HIVE_TOKEN", ""))
    ap.add_argument("--outbox", default="outbox.jsonl")
    ap.add_argument("--enqueue", help="一行 JSON 事件，或用 @文件 读入")
    ap.add_argument("--flush", action="store_true")
    ap.add_argument("--force", action="store_true", help="不等退避到点，立刻重发")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    try:
        box = Outbox(args.outbox, args.endpoint, args.token)
        if args.enqueue:
            raw = args.enqueue
            if raw.startswith("@"):
                with open(raw[1:], "r", encoding="utf-8") as f:
                    raw = f.read()
            ev = json.loads(raw)
            added = box.enqueue(ev)
            print(f"[outbox] {'已入队' if added else '重复，已跳过'} {ev.get('event_id', '?')}")
        if args.flush:
            stats = box.flush(force=args.force)
            print(f"[outbox] 发出 {stats['sent']}，仍在排队 {stats['pending']}，判死 {stats['dead']}")
        if args.status or not (args.enqueue or args.flush):
            counts = box.status()
            print(f"[outbox] pending={counts['pending']} sent={counts['sent']} dead={counts['dead']}")
        left = box.status()
        return 0 if left["pending"] == 0 and left["dead"] == 0 else 1
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"[outbox] 用法错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())