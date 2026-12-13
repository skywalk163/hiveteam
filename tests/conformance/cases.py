# -*- coding: utf-8 -*-
"""Conformance 用例：十个核心位点，MCP 客户端与 CLI 客户端各一套。

每个用例返回 (actual, evidence, ok)，`expected` 与 `hint` 写在 CASES 里。
失败必须能靠 hint 定位，不许只丢一个 False。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests" / "conformance"))

import devtoken as dt  # noqa: E402
from support import KEY_SK, Env, last_json_line  # noqa: E402

BODY_OK = "写文件: hello.txt\n\n```verify\ntest -f hello.txt\n```\n"
BODY_BAD = "写文件: hello.txt\n\n```verify\ntest -f nope.txt\n```\n"


class FakeClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def tick(self, seconds):
        from datetime import timedelta
        self.now = self.now + timedelta(seconds=seconds)


# ---------------------------------------------------------------- MCP 侧
def mcp_identity(env: Env):
    with env.client(agent="conf-client", key=env.key_a) as c1:
        c1.initialize()
        w1 = c1.call("hiveteam_whoami", {})
        tools = [t["name"] for t in c1.tools()]
    with env.client(agent="conf-client", key=env.key_a) as c2:
        c2.initialize()
        w2 = c2.call("hiveteam_whoami", {})
    ok = (w1["pubkey"] == w2["pubkey"] and w1["agent"] == "conf-client"
          and "card_create" in tools and "card_approve" not in tools)
    return ("同一把 key 两次进程 pubkey 一致=%s，agent=%s，工具 %d 个且无 card_approve=%s"
            % (w1["pubkey"] == w2["pubkey"], w1["agent"], len(tools),
               "card_approve" not in tools),
            "pubkey=%s... tools=%s" % (w1["pubkey"][:12], sorted({t for t in tools})),
            ok)


def mcp_claim_race(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance：领卡竞争")
    results = []

    def worker(label, key):
        with env.client(agent=label, key=key) as cl:
            cl.initialize()
            try:
                out = cl.call("card_claim", {"room": "hiveteam", "tid": tid})
                results.append((label, "ok", out.get("lease_id", "")))
            except Exception as exc:  # noqa: BLE001 —— 拿到错误码才是判据
                results.append((label, "err", getattr(exc, "code", str(exc))))

    threads = [threading.Thread(target=worker, args=("conf-a", env.key_a)),
               threading.Thread(target=worker, args=("conf-b", env.key_b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    wins = [r for r in results if r[1] == "ok"]
    losers = [r for r in results if r[1] == "err"]
    ok = len(wins) == 1 and len(losers) == 1 and losers[0][2] == "E_LEASE_HELD"
    return ("%d 个成功 / %d 个被拒，被拒码=%s"
            % (len(wins), len(losers), losers[0][2] if losers else "无"),
            json.dumps(results, ensure_ascii=False), ok)


def mcp_duplicate_submit(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance：重复提交")
        lease = c.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
        payload = {"room": "hiveteam", "tid": tid, "lease_id": lease,
                   "summary": "conformance 第一次交活", "head": "abc1234",
                   "verify": ["ok"]}
        first = c.call("card_submit", payload)
        second = c.call("card_submit", payload)
        card = env.card(c, tid)
    events = [e for e in env.events()
              if "card_submit" in json.dumps(e.get("tags") or [])
              and tid in json.dumps(e.get("tags") or [])]
    ok = (second.get("idempotent") is True and card["status"] == "submitted"
          and len(events) == 1)
    return ("第二次提交 idempotent=%s，卡状态=%s，card_submit 事件 %d 条"
            % (second.get("idempotent"), card["status"], len(events)),
            "first=%s second=%s events=%d" % (first.get("tid"), second.get("tid"), len(events)),
            ok)


def mcp_contract_violation(env: Env):
    hints, codes = [], []
    with env.client() as c:
        c.initialize()
        for name, args in (("card_create", {"room": "hiveteam", "title": ""}),
                           ("card_create", {"room": "hiveteam", "title": "占位",
                                            "body": "x" * 33_000})):
            try:
                c.call(name, args)
                codes.append("NO_ERROR")
                hints.append("")
            except Exception as exc:  # noqa: BLE001
                codes.append(getattr(exc, "code", "?"))
                hints.append(getattr(exc, "hint", "") or getattr(exc, "message", ""))
        tid = env.create_card(c, "conformance：契约违规")
        lease = c.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
        for args in ({"room": "hiveteam", "tid": tid, "lease_id": lease, "summary": "  "},
                     {"room": "hiveteam", "tid": tid, "lease_id": "bogus-lease",
                      "summary": "租约 id 是假的"}):
            try:
                c.call("card_submit", args)
                codes.append("NO_ERROR")
                hints.append("")
            except Exception as exc:  # noqa: BLE001
                codes.append(getattr(exc, "code", "?"))
                hints.append(getattr(exc, "hint", "") or getattr(exc, "message", ""))
    ok = codes == ["E_BAD_INPUT", "E_BAD_INPUT", "E_BAD_INPUT", "E_NO_LEASE"] and all(hints)
    return ("错误码=%s，每条都带 hint=%s" % (codes, all(bool(h) for h in hints)),
            "hints=%s" % json.dumps(hints, ensure_ascii=False), ok)


def mcp_reconnect(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance：断线重连")
        lease1 = c.call("card_claim", {"room": "hiveteam", "tid": tid})["lease_id"]
    pid_state = "closed"
    with env.client() as c2:  # 换进程、同一把 key：身份与租约都得还在
        c2.initialize()
        again = c2.call("card_claim", {"room": "hiveteam", "tid": tid})
        sub = c2.call("card_submit", {"room": "hiveteam", "tid": tid,
                                      "lease_id": again["lease_id"],
                                      "summary": "断线后重连交活", "head": "def5678"})
        pid_state = "reopened"
        card = env.card(c2, tid)
    ok = (again.get("idempotent") is True and again["lease_id"] == lease1
          and card["status"] == "submitted" and pid_state == "reopened")
    return ("重连后 idempotent=%s，租约延续=%s，卡=%s"
            % (again.get("idempotent"), again["lease_id"] == lease1, card["status"]),
            "lease=%s.. submit=%s" % (lease1[:8], sub.get("tid")), ok)


def mcp_long_record(env: Env):
    body = "长实录开始\n" + ("L" * 30_000) + "\n长实录结束"
    with env.client() as c:
        c.initialize()
        created = c.call("card_create", {"room": "hiveteam", "title": "conformance：长实录",
                                         "body": body})
        card = env.card(c, created["tid"])
        again = c.call("card_create", {"room": "hiveteam", "title": "conformance：长实录",
                                       "body": body})
    audit = [r for r in env.audit_rows() if r.get("tool") == "card_create"][-1]
    audit_text = json.dumps(audit, ensure_ascii=False)
    ok = (card["body"] == body and again.get("idempotent") is True
          and ("L" * 200) not in audit_text)
    return ("正文长度=%d（原 %d），重复建卡幂等=%s，审计未抄正文=%s"
            % (len(card["body"]), len(body), again.get("idempotent"),
               ("L" * 200) not in audit_text),
            "audit keys=%s" % sorted(audit.keys()), ok)


def mcp_clock_skew(env: Env):
    clock = FakeClock(dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc))
    dt.set_clock(clock)
    try:
        store = dt.Store(env.tmp / "tokens")
        token, row = dt.issue(store, host="conf-01", agents=["conf-client"], ttl="10m")
        before, _ = dt.verify(store, token=token, agent="conf-client",
                              pubkey="a" * 64, host="conf-01")
        clock.tick(3 * 3600)  # 跳 3 小时，越过 10m TTL
        after, payload = dt.verify(store, token=token, agent="conf-client",
                                   pubkey="a" * 64, host="conf-01")
    finally:
        dt.set_clock(None)
    ok = before == 200 and after == 401 and payload.get("reason") == "expired"
    return ("假钟未跳=%s，跳 3h 后=%s/%s"
            % (before, after, payload.get("reason")),
            "ttl=10m expires_at=%s" % row["expires_at"], ok)


def mcp_malformed_input(env: Env):
    proc = subprocess.Popen(env.server_cmd(), cwd=str(ROOT), text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    try:
        frames = ["这不是 JSON", '{"jsonrpc":"2.0","id":1,"method":"nope/method"}',
                  '{"jsonrpc":"2.0","id":2,"method":"initialize","params":{}}']
        out = []
        for frame in frames:
            proc.stdin.write(frame + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            out.append(json.loads(line) if line.strip() else {})
        alive = proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=10)
    codes = [msg.get("error", {}).get("code") for msg in out[:2]]
    ok = codes == [-32700, -32601] and bool(out[2].get("result")) and alive
    return ("坏 JSON→%s，未知方法→%s，随后 initialize 正常=%s，进程仍活着=%s"
            % (codes[0], codes[1], bool(out[2].get("result")), alive),
            json.dumps(out[:2], ensure_ascii=False)[:200], ok)


def mcp_token_expired(env: Env):
    store = dt.Store(env.tmp / "tokens-rev")
    token, row = dt.issue(store, host="conf-01", agents=["conf-client"], ttl="1h")
    ok_before, _ = dt.verify(store, token=token, agent="conf-client",
                             pubkey="b" * 64, host="conf-01")
    dt.revoke(store, token_id=row["token_id"], reason="conformance")
    code, payload = dt.verify(store, token=token, agent="conf-client",
                               pubkey="b" * 64, host="conf-01")
    ok = ok_before == 200 and code == 401 and payload.get("reason") == "revoked"
    return ("吊销前=%s，吊销后=%s/%s" % (ok_before, code, payload.get("reason")),
            "token_id=%s" % row["token_id"], ok)


def mcp_cross_room(env: Env):
    with env.client(rooms="hiveteam") as c:
        c.initialize()
        try:
            c.call("room_get", {"room": "other-room"})
            code = "NO_ERROR"
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", "?")
    store = dt.Store(env.tmp / "tokens-room")
    token, _ = dt.issue(store, host="conf-01", agents=["conf-client"], rooms=["hiveteam"])
    vcode, vpayload = dt.verify(store, token=token, agent="conf-client",
                                pubkey="c" * 64, host="conf-01", room="other-room")
    ok = code == "E_ROOM_DENIED" and vcode == 403 and vpayload.get("reason") == "room_denied"
    return ("房间层越界=%s，token 白名单越界=%s/%s" % (code, vcode, vpayload.get("reason")),
            "rooms=[hiveteam]", ok)


# ---------------------------------------------------------------- CLI 侧
def cli_identity(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance CLI：身份", BODY_OK)
        before = env.card(c, tid)["status"]
        proc = env.run_join("--dry-run", "--tid", tid)
        with env.client() as after_client:
            after_client.initialize()
            after = env.card(after_client, tid)["status"]
    text = proc.stdout + proc.stderr
    ok = (proc.returncode == 0 and "dry-run" in text and before == after == "ready")
    return ("--dry-run 退出码=%s，卡状态 dry-run 前后=%s/%s（不应被领走）"
            % (proc.returncode, before, after),
            text.strip().splitlines()[-1][:160] if text.strip() else "", ok)


def cli_claim_race(env: Env):
    """先到者拿卡，后到者被挡：CLI 侧的「不重复干活」是顺序保证，不是并发抢锁。

    （并发双领的原子性由 mcp 目标的 `claim_race` 覆盖；CLI 两个进程同时建 worktree
    会撞 git 锁，那测的是 git 不是领卡，已在本报告 §9 记为已知边界。）
    """
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance CLI：领卡竞争", BODY_OK)
    first = subprocess.Popen(env.join_args("--tid", tid, agent="conf-cli-1"),
                             cwd=str(ROOT), text=True, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE,
                             env=dict(os.environ, HIVE_DIR=str(env.hive)))
    # 等第一张卡真的被领走，再放第二个 worker（不然测的是「谁先开机」）
    deadline = __import__("time").time() + 30
    claimed = False
    while __import__("time").time() < deadline:
        with env.client() as c:
            c.initialize()
            if env.card(c, tid)["status"] == "claimed":
                claimed = True
                break
        if first.poll() is not None:
            break
        __import__("time").sleep(0.1)
    second = env.run_join("--tid", tid, agent="conf-cli-2")
    _out, err = first.communicate(timeout=240)
    code = last_json_line(second.stderr).get("code")
    ok = (first.returncode == 0 and second.returncode != 0
          and code in ("E_CARD_NOT_READY", "E_LEASE_HELD")
          and claimed)
    return ("先到者=%s（观测到 claimed=%s），后到者=%s/%s"
            % (first.returncode, claimed, second.returncode, code),
            "stderr=%s" % (err or "")[-120:], ok)


def cli_duplicate_submit(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance CLI：重复提交", BODY_OK)
    first = env.run_join("--tid", tid)
    second = env.run_join("--tid", tid)
    with env.client() as c:
        c.initialize()
        card = env.card(c, tid)
    events = [e for e in env.events()
              if "card_submit" in json.dumps(e.get("tags") or [])
              and tid in json.dumps(e.get("tags") or [])]
    code = last_json_line(second.stderr).get("code")
    ok = (first.returncode == 0 and second.returncode != 0
          and code in ("E_CARD_NOT_READY", "E_LEASE_HELD") and len(events) == 1)
    return ("首轮=%s，重复=%s/%s，card_submit 事件=%d"
            % (first.returncode, second.returncode, code, len(events)),
            "card=%s" % card["status"], ok)


def cli_contract_violation(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance CLI：verify 红", BODY_BAD)
    proc = env.run_join("--tid", tid)
    with env.client() as c:
        c.initialize()
        card = env.card(c, tid)
    verify_log = next(iter(env.wt.glob("*/artifacts/%s/verify.log" % tid)), None)
    ok = (proc.returncode == 3 and card["status"] == "blocked"
          and verify_log is not None and verify_log.exists())
    return ("verify 红退出码=%s（期望 3），卡=%s，verify.log=%s"
            % (proc.returncode, card["status"], verify_log is not None),
            "stderr=%s" % (proc.stderr.strip().splitlines()[-1][:160] if proc.stderr.strip() else ""),
            ok)


def cli_reconnect(env: Env):
    with env.client() as c:
        c.initialize()
        t1 = env.create_card(c, "conformance CLI：重启前", BODY_OK)
        t2 = env.create_card(c, "conformance CLI：重启后", BODY_OK)
    first = env.run_join("--tid", t1)
    second = env.run_join("--tid", t2)  # 新进程接着干，等于「断线重连」
    with env.client() as c:
        c.initialize()
        s1, s2 = env.card(c, t1)["status"], env.card(c, t2)["status"]
    ok = first.returncode == 0 and second.returncode == 0 and s1 == s2 == "submitted"
    return ("重启前=%s（%s），重启后=%s（%s）" % (first.returncode, s1, second.returncode, s2),
            "tids=%s,%s" % (t1, t2), ok)


def cli_long_record(env: Env):
    marker = "MARKER-" + "L" * 20_000
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance CLI：长实录", "长正文\n" + marker + "\n" + BODY_OK)
    proc = env.run_join("--dry-run", "--tid", tid)
    ok = proc.returncode == 0 and marker in proc.stdout and len(proc.stdout) > 20_000
    return ("dry-run 退出码=%s，prompt 里 marker 完整=%s（stdout %d 字节）"
            % (proc.returncode, marker in proc.stdout, len(proc.stdout)),
            "marker_len=%d" % len(marker), ok)


def cli_malformed_input(env: Env):
    with env.client() as c:
        c.initialize()
        tid = env.create_card(c, "conformance CLI：坏适配器", BODY_OK)
    proc = env.run_join("--tid", tid, adapter="broken")
    with env.client() as c:
        c.initialize()
        card = env.card(c, tid)
    code = last_json_line(proc.stderr).get("code")
    ok = (proc.returncode == 2 and code == "E_ADAPTER_MISSING"
          and card["status"] in ("ready", "blocked") and not card.get("result"))
    return ("坏适配器退出码=%s，码=%s，卡=%s（没有结果）"
            % (proc.returncode, code, card["status"]),
            "stderr=%s" % (proc.stderr.strip().splitlines()[-1][:160] if proc.stderr.strip() else ""),
            ok)


# ---------------------------------------------------------------- 用例清单
CASES = {
    "mcp": [
        ("identity", "同一把 key 的两个进程身份一致，且 agent 工具集不含 card_approve",
         "身份漂移先查 key 文件是否被覆盖；工具集变了查 room_tools.json 的 group"),
        ("claim_race", "两个 worker 抢同一张卡：恰好一个成功，另一个 E_LEASE_HELD",
         "两个都成功=租约没生效；都失败=卡状态或 kernel 锁坏了"),
        ("duplicate_submit", "同 payload 二次提交幂等，房间只留一条 card_submit 事件",
         "出现两条事件说明幂等判断没落在提交前"),
        ("contract_violation", "缺 title / 超长正文 / 空 summary / 无租约提交都给了 E_BAD_INPUT/E_NO_LEASE 且带 hint",
         "拿到 NO_ERROR 说明校验被跳过；hint 为空说明错误构造丢了下一步"),
        ("reconnect", "换进程重连后租约仍有效（idempotent true）并能交活",
         "租约丢了查 kernel 的 claim 幂等；身份变了查 key 文件"),
        ("long_record", "30k 正文完整存取，重复建卡幂等，审计不抄正文",
         "正文被截断查 card_create 上限；审计里有正文说明 redact 漏了 body"),
        ("clock_skew", "注入假钟跳 3h：10m TTL 的 token 立刻 401 expired",
         "没红说明过期判定用了真钟或根本没判 expires_at"),
        ("malformed_input", "坏 JSON→-32700，未知方法→-32601，服务不退出且后续 initialize 正常",
         "进程死了说明 serve_stdio 没兜异常；码不对说明协议层自己改了错误码"),
        ("token_expired", "吊销后同一条 token 立刻 401 revoked，不需要等下次刷新",
         "还 200 说明吊销只改了台账没进校验路径"),
        ("cross_room", "未授权房间 E_ROOM_DENIED；token 房间白名单 room_denied",
         "能进别的房间=房间白名单没接进 gate"),
    ],
    "cli": [
        ("identity", "--dry-run 打印计划且不领卡（卡仍 ready），身份来自 key 文件",
         "卡被领走说明 dry-run 走了真实路径"),
        ("claim_race", "先到的 join 拿卡并交活（0），后到的被挡（非 0，E_CARD_NOT_READY/E_LEASE_HELD）",
         "两个都 0 说明 join 没检查卡状态；后到者把卡抢走说明租约没生效"),
        ("duplicate_submit", "同一张卡重复 join 被挡，房间只有一条 card_submit 事件",
         "出现两条事件说明 worker 没在提交前判状态"),
        ("contract_violation", "卡面 verify 跑红 → 退出码 3、卡 blocked、verify.log 落盘",
         "退出码 0 而 verify 红=把失败当成功；无 verify.log 说明产物没归档"),
        ("reconnect", "换进程接着干下一张卡仍成功（断线重连不掉状态）",
         "第二张失败查 worktree/artifacts 目录是否被写坏"),
        ("long_record", "20k 长正文在 dry-run prompt 里完整出现",
         "被截断说明 build_prompt 掐了 body"),
        ("clock_skew", "注入假钟跳 3h：10m TTL 的 token 立刻 401 expired",
         "没红说明过期判定用了真钟或根本没判 expires_at"),
        ("malformed_input", "坏适配器退出 2 / E_ADAPTER_MISSING，且绝不产生结果（卡 ready 或 blocked）",
         "卡变成 submitted 说明缺命令也能交活；退出码不是 2 说明错误分类错了"),
        ("token_expired", "吊销后同一条 token 立刻 401 revoked",
         "同 mcp：吊销没进校验路径"),
        ("cross_room", "token 房间白名单外的房间 403 room_denied",
         "能进=白名单没生效"),
    ],
    "selftest": [
        ("non_idempotent_client", "故意不幂等的假客户端被套件判失败（反例自检）",
         "反例没被判失败=套件在自说自话"),
    ],
}

RUNNERS = {
    "mcp": {
        "identity": mcp_identity, "claim_race": mcp_claim_race,
        "duplicate_submit": mcp_duplicate_submit,
        "contract_violation": mcp_contract_violation, "reconnect": mcp_reconnect,
        "long_record": mcp_long_record, "clock_skew": mcp_clock_skew,
        "malformed_input": mcp_malformed_input, "token_expired": mcp_token_expired,
        "cross_room": mcp_cross_room,
    },
    "cli": {
        "identity": cli_identity, "claim_race": cli_claim_race,
        "duplicate_submit": cli_duplicate_submit,
        "contract_violation": cli_contract_violation, "reconnect": cli_reconnect,
        "long_record": cli_long_record, "clock_skew": mcp_clock_skew,
        "malformed_input": cli_malformed_input, "token_expired": mcp_token_expired,
        "cross_room": mcp_cross_room,
    },
}
