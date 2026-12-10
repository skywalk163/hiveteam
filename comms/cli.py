# -*- coding: utf-8 -*-
"""comms CLI —— 能力目录（L1）与信封/会话（L2+L3）。

用法：
  python -m comms selftest                      # 离线自检（不联网、不落盘）
  python -m comms publish --secret-file key.hex --capability code --capability python
  python -m comms find --capability python
  python -m comms list
  python -m comms envelope-selftest             # 信封+会话离线自检
  python -m comms send --secret-file a.hex --type delegate --to <pubkey> --text "…"
  python -m comms pull --secret-file b.hex
  python -m comms reply --secret-file b.hex --thread <id> --status ok --text "…"
  python -m comms progress --secret-file b.hex --thread <id> --pct 40 --text "…"
  python -m comms progress-show --secret-file a.hex --thread <id>
  python -m comms thread --secret-file a.hex --thread <id>
  python -m comms resume --secret-file a.hex

环境变量：
  HIVE_RELAY_WS      relay 地址（默认 wss://hiveteam.quye.com）
  HIVE_RELAY_URL     NIP-42 relay 标签（默认等于连接地址）
  HIVE_AGENT_SECRET  私钥（hex 或 nsec1；--secret-file 优先）
  HIVE_COMMS_SESSIONS 会话目录（默认 ~/.hive/comms-sessions）

输出一律 JSON（只含公钥/能力等公开字段，绝不回显私钥）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import conversation, directory, envelope, events, keys, session
from .client import RelayClient

DEFAULT_RELAY = os.environ.get("HIVE_RELAY_WS", "wss://hiveteam.quye.com")


def _secret(args) -> str:
    secret = _secret_optional(args)
    if not secret:
        raise SystemExit("缺少私钥：用 --secret-file 或环境变量 HIVE_AGENT_SECRET")
    return secret


def _secret_optional(args) -> str:
    if getattr(args, "secret_file", None):
        return keys.load_secret_file(args.secret_file)
    raw = os.environ.get("HIVE_AGENT_SECRET", "")
    return keys.decode_secret(raw) if raw else ""


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def cmd_selftest(_args) -> int:
    """离线自检：签名→验签→解析→索引，全程不联网。"""
    sk = keys.generate_secret()
    evt = events.build_card_event(secret=sk, capabilities=["code", "pytest"],
                                  version="0.1.0")
    ok_verify = events.verify_event(evt)
    card = events.parse_card_event(evt)
    index = directory.CardIndex([card])
    found = [c.npub for c in index.search("pytest")]
    ok = ok_verify and found == [card.npub] and card.capabilities == ["code", "pytest"]
    _print({"ok": ok, "pubkey": card.pubkey, "npub": card.npub,
            "capabilities": card.capabilities, "event_kind": evt["kind"]})
    return 0 if ok else 1


def cmd_publish(args) -> int:
    secret = _secret(args)
    contact = {}
    for item in args.contact or []:
        if "=" not in item:
            raise SystemExit("--contact 需要 key=value，例如 relay=wss://…")
        k, v = item.split("=", 1)
        contact[k.strip()] = v.strip()
    evt = events.build_card_event(
        secret=secret, capabilities=args.capability, version=args.version,
        name=args.name, about=args.about, contact=contact or None)
    with RelayClient(args.relay, secret=secret) as client:
        client.connect(auth=True)
        client.publish(evt)
    card = events.parse_card_event(evt)
    _print({"published": True, "relay": args.relay, "event_id": evt["id"],
            "kind": evt["kind"], "card": card.to_public_dict()})
    return 0


def cmd_find(args) -> int:
    secret = _secret_optional(args)
    with RelayClient(args.relay, secret=secret) as client:
        client.connect(auth=bool(secret))
        result = directory.search_cards(client, args.capability, limit=args.limit)
        if not result.cards and not secret:
            # 这台 relay 读也常要 NIP-42；没有私钥时只能给出空结果并说明。
            _print({"hint": "relay 可能需要 NIP-42 才能读，提供 --secret-file 或 HIVE_AGENT_SECRET"})
    _print(result.to_public_dict())
    return 0 if result.cards else 1


def cmd_list(args) -> int:
    secret = _secret_optional(args)
    with RelayClient(args.relay, secret=secret) as client:
        client.connect(auth=bool(secret))
        cards = directory.list_cards(client, limit=args.limit)
        if not cards and not secret:
            _print({"hint": "relay 可能需要 NIP-42 才能读，提供 --secret-file 或 HIVE_AGENT_SECRET"})
    _print({"count": len(cards), "agents": [c.to_public_dict() for c in cards]})
    return 0


# --------------------------------------------------------------------------- #
# L2 信封 + L3 会话
# --------------------------------------------------------------------------- #
def _body_from_args(args) -> dict:
    """从命令行拼 body：--text / --data(JSON) / --task / --status / --pct / --artifact。"""
    body: dict = {}
    if getattr(args, "text", ""):
        body["text"] = args.text
    raw_data = getattr(args, "data", "")
    if raw_data:
        try:
            body["data"] = json.loads(raw_data)
        except json.JSONDecodeError as exc:
            raise SystemExit("--data 必须是 JSON 对象：" + str(exc))
        if not isinstance(body["data"], dict):
            raise SystemExit("--data 必须是 JSON 对象")
    if getattr(args, "task", ""):
        body["task"] = args.task
    if getattr(args, "status", ""):
        body["status"] = args.status
    if getattr(args, "pct", None) is not None:
        body["pct"] = args.pct
    arts = []
    for item in getattr(args, "artifact", None) or []:
        if "=" not in item:
            raise SystemExit("--artifact 需要 key=value（kind/ref/note），例如 ref=<sha>")
        k, v = item.split("=", 1)
        if k.strip() not in ("kind", "ref", "note"):
            raise SystemExit("--artifact 只允许 kind / ref / note")
        arts.append({k.strip(): v.strip()})
    if arts:
        # 同一条 artifact 的多个字段合并成一条，而不是拆成多条。
        merged: dict = {}
        for a in arts:
            merged.update(a)
        body["artifacts"] = [merged]
    return body


def _agent(args, secret: str) -> conversation.Agent:
    client = RelayClient(args.relay, secret=secret)
    client.connect(auth=True)
    return conversation.Agent(client, secret, args.sessions
                              or conversation.default_root())


def cmd_envelope_selftest(_args) -> int:
    """离线自检：四信封往返 + 会话落盘恢复，全程不联网。"""
    import tempfile
    from .conversation import Agent

    sk_a, sk_b = keys.generate_secret(), keys.generate_secret()
    pk_a, pk_b = keys.pubkey_from_secret(sk_a), keys.pubkey_from_secret(sk_b)

    class _Mem:
        def __init__(self):
            self.events = []

        def publish(self, evt):
            assert events.verify_event(evt)
            self.events.append(evt)

        def query(self, filters):
            out = []
            for flt in filters:
                for e in self.events:
                    if int(e["kind"]) not in flt.get("kinds", [int(e["kind"])]):
                        continue
                    if "#p" in flt:
                        ps = [t[1] for t in e["tags"] if t[0] == "p"]
                        if not set(ps) & set(flt["#p"]):
                            continue
                    out.append(e)
            return out

    relay = _Mem()
    root = tempfile.mkdtemp(prefix="comms-selftest-")
    a = Agent(relay, sk_a, os.path.join(root, "a"))
    b = Agent(relay, sk_b, os.path.join(root, "b"))

    q = a.ask(pk_b, {"text": "在吗"})
    b.pull()
    rep = b.answer(q.thread, {"text": "在"})
    a.pull()

    d = a.delegate(pk_b, {"text": "跑测试", "task": "T-0747"})
    b.pull()
    b.report(d.thread, {"pct": 40, "text": "正在跑"})
    a.pull()
    res = b.deliver(d.thread, {"status": "ok", "text": "passed"})
    a.pull()

    sess = a.history(d.thread)
    reloaded = session.Session.load(os.path.join(root, "a"), d.thread, role=pk_a)
    types = sorted({envelope.type_of_kind(int(e["kind"])) for e in relay.events})
    ok = (q.type == "request" and rep.type == "reply" and d.type == "delegate"
          and res.type == "result" and res.reply_to == d.event_id
          and sess.state == session.STATE_DONE
          and reloaded.state == sess.state and len(reloaded.messages) == 3
          and sess.progress_pct() == 40
          and types == ["delegate", "progress", "reply", "request", "result"]
          and all(events.verify_event(e) for e in relay.events))
    _print({"ok": ok, "threads": len(a.sessions()), "envelope_kinds": envelope.kinds(),
            "types": types, "delegate_state": sess.state,
            "progress_pct": sess.progress_pct(),
            "restored_messages": len(reloaded.messages), "pubkey": pk_a})
    import shutil
    shutil.rmtree(root, ignore_errors=True)
    return 0 if ok else 1


def cmd_send(args) -> int:
    secret = _secret(args)
    body = _body_from_args(args)
    agent = _agent(args, secret)
    try:
        if args.type == "request":
            env = agent.ask(args.to, body, subject=args.subject, thread=args.thread)
        elif args.type == "delegate":
            env = agent.delegate(args.to, body, subject=args.subject, thread=args.thread)
        elif args.type == "reply":
            env = agent.answer(args.thread, body, subject=args.subject)
        elif args.type == "result":
            env = agent.deliver(args.thread, body, subject=args.subject)
        elif args.type == "progress":
            env = agent.report(args.thread, body, subject=args.subject)
        else:
            raise SystemExit("--type 只允许 request / reply / delegate / result / progress")
    finally:
        agent.client.close()
    _print({"sent": True, "envelope": env.to_public_dict()})
    return 0


def cmd_pull(args) -> int:
    secret = _secret(args)
    agent = _agent(args, secret)
    try:
        got = agent.pull(since=args.since, limit=args.limit)
    finally:
        agent.client.close()
    _print({"count": len(got),
            "envelopes": [e.to_public_dict() for e in got]})
    return 0


def cmd_reply(args) -> int:
    secret = _secret(args)
    body = _body_from_args(args)
    agent = _agent(args, secret)
    try:
        env = agent.deliver(args.thread, body, subject=args.subject)
    finally:
        agent.client.close()
    _print({"sent": True, "envelope": env.to_public_dict()})
    return 0


def cmd_progress(args) -> int:
    """报一次进度：给欠回复的 delegate 发 progress 事件。"""
    secret = _secret(args)
    body = _body_from_args(args)
    if "pct" not in body and "text" not in body:
        raise SystemExit("progress 至少要给 --pct 或 --text")
    agent = _agent(args, secret)
    try:
        env = agent.report(args.thread, body, subject=args.subject)
    finally:
        agent.client.close()
    _print({"sent": True, "envelope": env.to_public_dict()})
    return 0


def cmd_progress_show(args) -> int:
    """看会话进度：只读本地。"""
    secret = _secret(args)
    role = session.role_from_secret(secret)
    store = session.SessionStore(args.sessions or conversation.default_root(),
                                 role=role)
    sess = store.load(args.thread)
    last = sess.latest_progress()
    _print({
        "thread": sess.thread,
        "state": sess.state,
        "pct": sess.progress_pct(),
        "count": len(sess.progress_events()),
        "last": last.to_public_dict() if last else None,
    })
    return 0


def cmd_thread(args) -> int:
    """看一个会话的完整历史：**只读本地**，不联网。

    会话历史在盘上就是完整事实（每条都存了原始签名事件），没有理由为了
    看一眼历史去拨 relay —— relay 挂了也该能查。
    """
    secret = _secret(args)
    role = session.role_from_secret(secret)
    store = session.SessionStore(args.sessions or conversation.default_root(),
                                 role=role)
    _print(store.load(args.thread).to_public_dict())
    return 0


def cmd_resume(args) -> int:
    """断点续传：只读本地会话目录，不联网。"""
    secret = _secret(args)
    role = session.role_from_secret(secret)
    store = session.SessionStore(args.sessions or conversation.default_root(),
                                 role=role)
    pending = store.resume()
    _print({"root": store.root, "open_threads": len(pending),
            "resume": pending})
    return 0


def _add_relay(p: argparse.ArgumentParser) -> None:
    """子命令也认 --relay（argparse 的全局选项默认只能写在子命令前）。"""
    p.add_argument("--relay", default=argparse.SUPPRESS,
                   help="relay WS 地址（默认 $HIVE_RELAY_WS 或 " + DEFAULT_RELAY + "）")


def _add_sessions(p: argparse.ArgumentParser) -> None:
    p.add_argument("--sessions", default="",
                   help="会话目录（默认 $HIVE_COMMS_SESSIONS 或 ~/.hive/comms-sessions）")


def _add_body(p: argparse.ArgumentParser) -> None:
    p.add_argument("--text", default="", help="正文")
    p.add_argument("--data", default="", help="附带的 JSON 对象（字符串）")
    p.add_argument("--task", default="", help="关联的任务卡号（只是个标签）")
    p.add_argument("--status", default="", help="仅 result：ok / error / partial")
    p.add_argument("--pct", type=int, default=None,
                   help="仅 progress：进度百分比 0–100")
    p.add_argument("--artifact", action="append",
                   help="仅 result：key=value（kind/ref/note）")
    p.add_argument("--subject", default="", help="主题 ≤120 字符")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m comms",
                                description="agent 能力目录（NIP-33 + NIP-50）")
    p.add_argument("--relay", default=DEFAULT_RELAY,
                   help="relay WS 地址（默认 $HIVE_RELAY_WS 或 " + DEFAULT_RELAY + "）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("selftest", help="离线自检")
    _add_relay(s)
    s.set_defaults(func=cmd_selftest)

    s = sub.add_parser("publish", help="发布/更新能力名片")
    _add_relay(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--capability", action="append", required=True,
                   help="能力标签，可重复，例如 --capability code")
    s.add_argument("--version", default=events.CARD_VERSION)
    s.add_argument("--name", default="", help="展示名（不要填内部机器账户名）")
    s.add_argument("--about", default="")
    s.add_argument("--contact", action="append",
                   help="可选联系标识 key=value（relay/nostr/url）")
    s.set_defaults(func=cmd_publish)

    s = sub.add_parser("find", help="按能力标签检索 agent")
    _add_relay(s)
    s.add_argument("--secret-file", help="可选：用私钥完成 NIP-42（部分 relay 读也要认证）")
    s.add_argument("--capability", required=True)
    s.add_argument("--limit", type=int, default=200)
    s.set_defaults(func=cmd_find)

    s = sub.add_parser("list", help="列出目录里所有名片")
    _add_relay(s)
    s.add_argument("--secret-file", help="可选：用私钥完成 NIP-42（部分 relay 读也要认证）")
    s.add_argument("--limit", type=int, default=500)
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("envelope-selftest", help="信封+会话离线自检")
    _add_relay(s)
    s.set_defaults(func=cmd_envelope_selftest)

    s = sub.add_parser("send", help="发一个信封（request/reply/delegate/result）")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--type", required=True,
                   choices=list(envelope.TYPE_ORDER), help="信封类型")
    s.add_argument("--to", default="", help="收件人 pubkey（reply/result 可省，按 reply_to 推）")
    s.add_argument("--thread", default="", help="会话 id（reply/result 必填）")
    _add_body(s)
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("pull", help="拉取发给我的信封并归档")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--since", type=int, default=None, help="只要这之后的事件（Unix 秒）")
    s.add_argument("--limit", type=int, default=conversation.DEFAULT_PULL_LIMIT)
    s.set_defaults(func=cmd_pull)

    s = sub.add_parser("reply", help="回一条 result（等价 send --type result）")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--thread", required=True)
    _add_body(s)
    s.set_defaults(func=cmd_reply)

    s = sub.add_parser("progress", help="给欠回复的 delegate 报一次进度")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--thread", required=True)
    _add_body(s)
    s.set_defaults(func=cmd_progress)

    s = sub.add_parser("progress-show", help="看会话进度（只读本地）")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--thread", required=True)
    s.set_defaults(func=cmd_progress_show)

    s = sub.add_parser("thread", help="看一个会话的完整历史（只读本地）")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.add_argument("--thread", required=True)
    s.set_defaults(func=cmd_thread)

    s = sub.add_parser("resume", help="断点续传：列出所有未结案会话的待办（只读本地）")
    _add_relay(s)
    _add_sessions(s)
    s.add_argument("--secret-file", help="私钥文件（hex 或 nsec1）")
    s.set_defaults(func=cmd_resume)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except SystemExit:
        raise
    except Exception as exc:  # 统一把错误变成 JSON，不打印私钥/堆栈细节
        _print({"error": type(exc).__name__, "message": str(exc)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
