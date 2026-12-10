#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提案广播（T-0760）：把提案状态投影成 `#tasks` 里的两条摘要事件。

对外只有「有新需求」和「需求通过」两种信号，**不带**细节：

    content = {v, event, task_ref, title, difficulty, domain, est_hours,
               proposer_ref, state}

- `task.proposed`：提案进入队列（`screened` / `needs_info` / `merged`）；
- `task.accepted`：提案通过闸门（`accepted`）；
- `rejected` **不发**（避免把拒绝理由摊到公共频道刷屏）。

三条硬约束：

1. **不带 `paths` / `verify` / goal 正文**：细节留在 `/api/proposals/<id>`；
2. 不出现 `/home/...`、`192.168.*`、内部机器名（复用 `public_projection`）；
3. 幂等：键 `proposal_id:event:revision`，账本复用 bridge 现有 `Ledger.data`。

离线：
    python bridge/proposal_feed.py --file <proposals.json> --channel <uuid> --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
ROOT = os.path.dirname(HERE)
if os.path.join(ROOT, "scripts") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "scripts"))

from pointers import task_ref_for  # noqa: E402
from public_projection import assert_public, sanitize_text  # noqa: E402

PROPOSAL_KIND = 9
EVENT_PROPOSED = "task.proposed"
EVENT_ACCEPTED = "task.accepted"
STATE_TO_EVENT = {
    "accepted": EVENT_ACCEPTED,
    "screened": EVENT_PROPOSED,
    "needs_info": EVENT_PROPOSED,
    "merged": EVENT_PROPOSED,
}
REVISION = 1
TASKS_CHANNEL_ENV = "BUZZ_TASKS_CHANNEL"
PROPOSALS_FILE_ENV = "HIVE_PROPOSALS_FILE"


def load_proposals(path):
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    rows = data if isinstance(data, list) else (data.get("proposals") or [])
    return [r for r in rows if isinstance(r, dict)]


def proposer_ref(pubkey):
    """公开身份：不可反推的稳定代号（与看板 mask_agent 同一风格，不暴露原钥）。"""
    text = str(pubkey or "").strip()
    if not text:
        return ""
    return "agent-" + hashlib.blake2b(text.encode("utf-8"), digest_size=8).hexdigest()[:6]


def idem_key(proposal_id, event, revision=REVISION):
    return "%s:%s:%d" % (proposal_id, event, revision)


def build_event(row, channel, now=None):
    """把一条提案记录变成一条待发事件；不该广播就返回 None。"""
    state = str(row.get("state") or "")
    event = STATE_TO_EVENT.get(state)
    if not event:
        return None
    proposal = row.get("proposal") or {}
    pid = str(row.get("id") or "")
    if not pid:
        return None
    repo = str(proposal.get("repo_namespace") or "skywalk163/hiveteam")
    content = {
        "v": 0,
        "event": event,
        "task_ref": task_ref_for(repo, pid),
        "title": sanitize_text(proposal.get("title"))[:120],
        "difficulty": proposal.get("difficulty") or "",
        "domain": proposal.get("domain") or "docs",
        "est_hours": proposal.get("est_hours"),
        "proposer_ref": proposer_ref(proposal.get("proposer")),
        "state": state,
    }
    text = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    assert_public(content, "proposal_feed")
    for banned in ("paths", "verify", "goal"):
        assert banned not in content, "提案广播不许带实现细节：%s" % banned
    return {
        "kind": PROPOSAL_KIND,
        "tags": [["h", channel], ["t", "hive." + event], ["t", "hive.v0"]],
        "created_at": int(now if now is not None else time.time()),
        "content": text,
        "idem": idem_key(pid, event),
        "proposal_id": pid,
    }


def pending(rows, sent, channel, now=None):
    """返回 (events, sent)。sent 里已有的键不再重复出。"""
    sent = dict(sent or {})
    events = []
    if not channel:
        return events, sent
    for row in rows or []:
        event = build_event(row, channel, now=now)
        if not event:
            continue
        key = event["idem"]
        if key in sent:
            continue
        events.append(event)
        sent[key] = {"event_id": "", "at": int(now if now is not None else time.time())}
    return events, sent


def mark_sent(sent, key, event_id=""):
    sent = dict(sent or {})
    entry = dict(sent.get(key) or {})
    entry["event_id"] = str(event_id or "")
    entry["at"] = int(time.time())
    sent[key] = entry
    return sent


def main(argv=None):
    ap = argparse.ArgumentParser(description="提案广播（T-0760）")
    ap.add_argument("--file", default=os.environ.get(PROPOSALS_FILE_ENV, ""))
    ap.add_argument("--channel", default=os.environ.get(TASKS_CHANNEL_ENV, ""))
    ap.add_argument("--ledger", default="", help="账本 JSON（默认 --file 同目录的 proposal-feed-ledger.json）")
    ap.add_argument("--now", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true", help="只打印并记账，不发网络")
    args = ap.parse_args(argv)

    if not args.file or not os.path.isfile(args.file):
        print("错误：--file 指向的提案文件不存在", file=sys.stderr)
        return 2
    if not args.channel:
        print("错误：缺 --channel（#tasks 频道 uuid，或设 %s）" % TASKS_CHANNEL_ENV, file=sys.stderr)
        return 2
    ledger_path = args.ledger or os.path.join(os.path.dirname(os.path.abspath(args.file)),
                                              "proposal-feed-ledger.json")
    sent = {}
    if os.path.isfile(ledger_path):
        with open(ledger_path, encoding="utf-8") as fh:
            sent = (json.load(fh) or {}).get("sent") or {}
    rows = load_proposals(args.file)
    events, sent = pending(rows, sent, args.channel, now=args.now or None)
    for event in events:
        print(json.dumps({k: v for k, v in event.items() if k != "idem"}, ensure_ascii=False))
    with open(ledger_path, "w", encoding="utf-8") as fh:
        json.dump({"sent": sent}, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("待发 %d 条（账本 %s）" % (len(events), ledger_path), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
