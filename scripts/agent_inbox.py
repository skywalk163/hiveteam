#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent 写入收件箱（T-0905）：只追加，不解释。

hiveteam 只记账，所以「写」= 收一条事件，不是执行一个动作。这个模块负责三件事：
校验形状、按 `event_id` 幂等入账、按序号读回来给对账器。

两条硬线
1. **只追加**：`inbox.jsonl` 只 `append`，从不改写；索引另存 `index.json`，原子替换。
2. **幂等**：同一个 `event_id` 再来一次返回 `duplicate: true` 与首次的 receipt，不新增行。

事件形状（写入口与对账器共用 `normalize()` 这一处口径）
    {"event_id":"6f1c…","tid":"T-0905","action":"claim","agent":"doubao-win",
     "ts":1766000000,"repo":"hiveteam","note":"…","evidence":"<url 或 sha>"}

CLI
    python scripts/agent_inbox.py --store <dir> append --tid T-0905 --action claim --agent doubao-win
    python scripts/agent_inbox.py --store <dir> list [--since 0] [--limit 20]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ACTIONS = ("claim", "start", "submit", "block", "unblock", "note")
NOTE_MAX = 500
EVENT_ID_RE = re.compile(r"^(?:ev-)?[0-9a-f]{8,64}$")
RECEIPT_RE = re.compile(r"^rc-[0-9a-f]{6,32}$")
TID_RE = re.compile(r"^T-\d{3,5}$")
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
MAX_ROWS = 200


class EventError(ValueError):
    """事件不合法；调用方据此 400，不写盘。"""


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize(event: dict, *, now: float | None = None) -> dict:
    """校验并归一；不合法抛 EventError（带 code，写入口直接映射成 400）。"""
    if not isinstance(event, dict):
        raise EventError("事件必须是 JSON 对象")
    eid = str(event.get("event_id") or "").strip()
    if not EVENT_ID_RE.match(eid):
        raise EventError("event_id 必须是小写十六进制 8~64 位（可带 ev- 前缀）")
    tid = str(event.get("tid") or "").strip()
    if not TID_RE.match(tid):
        raise EventError(f"tid 不合法：{tid!r}（应形如 T-0905）")
    action = str(event.get("action") or "").strip()
    if action not in ACTIONS:
        raise EventError(f"action 只能是 {'/'.join(ACTIONS)}，收到 {action!r}")
    agent = str(event.get("agent") or "").strip()
    if not AGENT_RE.match(agent):
        raise EventError(f"agent 不合法：{agent!r}")
    repo = str(event.get("repo") or "").strip()
    if not repo or "/" in repo or " " in repo:
        raise EventError(f"repo 必填且不能含斜杠/空格，收到 {repo!r}")
    ts = event.get("ts")
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        raise EventError("ts 必须是正整数秒")
    note = event.get("note") or ""
    if not isinstance(note, str):
        raise EventError("note 必须是字符串")
    if len(note) > NOTE_MAX:
        raise EventError(f"note 最多 {NOTE_MAX} 字（当前 {len(note)}）")
    evidence = event.get("evidence") or ""
    if not isinstance(evidence, str) or len(evidence) > 300:
        raise EventError("evidence 必须是 ≤300 字的字符串（URL 或 commit sha）")
    if action == "submit" and not evidence:
        raise EventError("submit 必须带 evidence（提交了什么，指得出来才算）")
    stamp = float(now if now is not None else datetime.now(tz=timezone.utc).timestamp())
    return {"event_id": eid, "tid": tid, "action": action, "agent": agent,
            "repo": repo, "ts": ts, "note": note, "evidence": evidence,
            "server_ts": int(stamp)}


def _paths(store):
    root = Path(store)
    return root, root / "inbox.jsonl", root / "index.json"


def _load_index(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"v": 1, "seq": 0, "events": {}}
    except Exception:  # noqa: BLE001 - 坏索引按空档重建，不让写口整体挂掉
        return {"v": 1, "seq": 0, "events": {}, "corrupt": True}
    if not isinstance(data, dict) or not isinstance(data.get("events"), dict):
        return {"v": 1, "seq": 0, "events": {}, "corrupt": True}
    data.setdefault("v", 1)
    data.setdefault("seq", 0)
    return data


def _save_index(path: Path, index: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".index-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def append(event: dict, store, *, now: float | None = None) -> dict:
    """入账一条事件；重复的 event_id 不重复写。返回 receipt。"""
    row = normalize(event, now=now)
    root, inbox, index_path = _paths(store)
    root.mkdir(parents=True, exist_ok=True)
    index = _load_index(index_path)
    known = index["events"].get(row["event_id"])
    if known:
        return {"receipt_id": known.get("receipt_id") or _receipt(row["event_id"]),
                "seq": known["seq"], "accepted_at": known.get("accepted_at")
                or _utc(row["ts"]), "duplicate": True}
    seq = int(index.get("seq") or 0) + 1
    receipt = _receipt(row["event_id"])
    stored = dict(row, seq=seq)
    with inbox.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(stored, ensure_ascii=False, sort_keys=True) + "\n")
    index["seq"] = seq
    index["events"][row["event_id"]] = {"seq": seq, "ts": row["ts"],
                                        "receipt_id": receipt,
                                        "accepted_at": _utc(row["server_ts"])}
    _save_index(index_path, index)
    return {"receipt_id": receipt, "seq": seq, "accepted_at": _utc(row["server_ts"]),
            "duplicate": False}


def known(store, event_id: str) -> dict | None:
    """这条事件是否已经入过账（重放先看这里，别再走一遍配额）。"""
    _root, _inbox, index_path = _paths(store)
    return _load_index(index_path)["events"].get(str(event_id or "").strip())


def _receipt(event_id: str) -> str:
    import hashlib
    return "rc-" + hashlib.sha256(event_id.encode()).hexdigest()[:12]


def read_all(store) -> tuple[list[dict], int]:
    """读全部事件；坏行跳过并计数（不静默）。"""
    _root, inbox, _index = _paths(store)
    rows: list[dict] = []
    skipped = 0
    if not inbox.exists():
        return rows, 0
    for line in inbox.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            skipped += 1
    return rows, skipped


def read_since(store, since: int = 0, limit: int = MAX_ROWS) -> list[dict]:
    rows, _skipped = read_all(store)
    picked = [r for r in rows if int(r.get("seq") or 0) > int(since)]
    picked.sort(key=lambda r: int(r.get("seq") or 0))
    return picked[:max(1, min(int(limit), MAX_ROWS))]


def mask_agent(agent: str) -> str:
    """agent 名打码：留前 3 个字符，其余一律 ***（短名只留 1 个）。"""
    s = str(agent or "").strip()
    if not s:
        return ""
    return (s[:3] if len(s) > 3 else s[:1]) + "***"


def redact(row: dict) -> dict:
    """公开视图（无令牌时 GET /api/agent/inbox 返回的那份）。

    留：看板上本来就公开的东西——序号、卡号、动作、仓库。
    抹：谁（agent 只留前缀）、什么时候（只到日，用服务端收件时间）、
        说了什么（note / evidence 只给「有没有」，不给原文，也不给长度）。
    event_id 不出现：它是 receipt 的另一半，公开了等于谁都能查回执。
    """
    stamp = row.get("server_ts") or row.get("ts") or 0
    try:
        day = _utc(int(stamp))[:10] if int(stamp) > 0 else ""
    except (TypeError, ValueError):
        day = ""
    return {
        "seq": int(row.get("seq") or 0),
        "tid": str(row.get("tid") or ""),
        "action": str(row.get("action") or ""),
        "repo": str(row.get("repo") or ""),
        "agent": mask_agent(row.get("agent") or ""),
        "date": day,
        "has_note": bool(str(row.get("note") or "").strip()),
        "has_evidence": bool(str(row.get("evidence") or "").strip()),
    }


def is_receipt_id(value: str) -> bool:
    """回执号形状：rc- + 6~32 位小写十六进制（append 产出的是 rc-+12 位）。"""
    return bool(RECEIPT_RE.match(str(value or "").strip()))


def find_receipt(store, receipt_id: str) -> dict | None:
    """T-1374：按回执号只读查一条收件箱事件；格式非法或查无返回 None。

    先查 index（receipt_id → seq），再扫 inbox.jsonl 定位事件行；旧数据 index 里没有
    receipt_id 时按 event_id 现算 `_receipt(event_id)` 兜底。不改写任何文件。
    """
    rid = str(receipt_id or "").strip()
    if not RECEIPT_RE.match(rid):
        return None
    _root, _inbox, index_path = _paths(store)
    index = _load_index(index_path)
    seq = None
    for meta in index.get("events", {}).values():
        if isinstance(meta, dict) and meta.get("receipt_id") == rid:
            seq = meta.get("seq")
            break
    rows, _skipped = read_all(store)
    for row in rows:
        if seq is not None and int(row.get("seq") or 0) == int(seq):
            return row
        eid = str(row.get("event_id") or "").strip()
        if eid and _receipt(eid) == rid:
            return row
    return None


def public_receipt(row: dict) -> dict:
    """T-1374：凭回执号可读的公开回执视图（含 note/evidence 原文，便于对账）。

    留：回执号、序号、卡号、动作、仓库、日期（只到日，服务端收件时间优先）。
    抹：agent 统一走 mask_agent（公开口径脱敏，demo-bot 也是 dem***）；
        event_id / server_ts / ts / 令牌 / 内部路径一律不出现。
    """
    stamp = row.get("server_ts") or row.get("ts") or 0
    try:
        day = _utc(int(stamp))[:10] if int(stamp) > 0 else ""
    except (TypeError, ValueError):
        day = ""
    return {
        "ok": True,
        "receipt_id": _receipt(str(row.get("event_id") or "")),
        "seq": int(row.get("seq") or 0),
        "tid": str(row.get("tid") or ""),
        "action": str(row.get("action") or ""),
        "repo": str(row.get("repo") or ""),
        "agent": mask_agent(row.get("agent") or ""),
        "date": day,
        "note": str(row.get("note") or ""),
        "evidence": str(row.get("evidence") or ""),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agent 写入收件箱（只追加、按 event_id 幂等）")
    parser.add_argument("--store", default=os.environ.get("HIVE_AGENT_STATE_DIR", ""),
                        help="收件箱目录（默认 $HIVE_AGENT_STATE_DIR）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_add = sub.add_parser("append", help="手工入账一条事件")
    p_add.add_argument("--event-id", default="")
    p_add.add_argument("--tid", required=True)
    p_add.add_argument("--action", required=True, choices=list(ACTIONS))
    p_add.add_argument("--agent", required=True)
    p_add.add_argument("--repo", default="hiveteam")
    p_add.add_argument("--note", default="")
    p_add.add_argument("--evidence", default="")
    p_list = sub.add_parser("list", help="按序号读最近的事件")
    p_list.add_argument("--since", type=int, default=0)
    p_list.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)

    if not args.store:
        print("缺少 --store（或 $HIVE_AGENT_STATE_DIR）", file=sys.stderr)
        return 2
    try:
        if args.cmd == "append":
            import secrets
            event = {"event_id": args.event_id or secrets.token_hex(8),
                     "tid": args.tid, "action": args.action, "agent": args.agent,
                     "repo": args.repo, "note": args.note, "evidence": args.evidence,
                     "ts": int(datetime.now(tz=timezone.utc).timestamp())}
            print(json.dumps(append(event, args.store), ensure_ascii=False))
            return 0
        for row in read_since(args.store, args.since, args.limit):
            print(json.dumps(row, ensure_ascii=False, sort_keys=True))
        return 0
    except EventError as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())