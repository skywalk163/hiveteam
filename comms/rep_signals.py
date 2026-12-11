# -*- coding: utf-8 -*-
"""comms.rep_signals —— 软声誉信号（agent 自愿签名）+ 可选双边盲承诺-揭示。

**硬边界：本模块的任何输出都不进硬声誉分。** 硬分只认主控侧过护栏的交付审计
（`bridge/reputation.py`，`HARD_SCORE_WEIGHT = 0.0` 是这条边界的显式声明）。
软信号的作用只有两个：
  1. 给人看（「谁跟谁合作顺畅」的定性线索）；
  2. 当**信誉担保的输入**（担保人决定要不要给某人担保时参考）。

事件形状：仍然是 `kind:30078`（可寻址、覆盖更新、不刷屏），
  * `d = "rep-" + sha256(subject)[:16]`   —— 一个作者对一个被评者只有一张
  * `t = ["reputation", "rep-soft"]`      —— 发现靠 `#t`（2026-12-11 实测：本 relay
    的 NIP-50 只索引频道内容，30078 没有 `h` 就不在索引里，`search` 命中 0）
  * `e = [thread]`                        —— 必须指向真实会话事件（64hex），
    防止凭空刷「我跟某人合作过」

防串谋：`build_commit()` / `build_reveal()` 实现双边盲承诺——先只发哈希，
双方都揭示后才成立；`REVEAL_TTL` 内不揭示判 `no-show`，该条不计。
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from . import events as comms_events

SIGNAL_SCHEMA = "hiveteam.reputation-signal/v1"
SIGNAL_KIND = comms_events.KIND_AGENT_CARD
TAG_REPUTATION = "reputation"
TAG_SOFT = "rep-soft"
TAG_COMMIT = "rep-commit"
TAG_REVEAL = "rep-reveal"
RATING_MIN, RATING_MAX = 1, 5
REVEAL_TTL = 7 * 86400
HARD_SCORE_WEIGHT = 0.0          # 软信号对硬分的权重：恒为 0，写死在契约里
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def signal_d(subject: str) -> str:
    return "rep-" + _sha(str(subject).strip().lower())[:16]


def _now(ts=None) -> int:
    return int(ts if ts is not None else time.time())


# --------------------------------------------------------------------------- #
# 软信号事件
# --------------------------------------------------------------------------- #
def build_signal(secret: str, *, subject: str, rating: int, thread: str,
                 note: str = "", created_at=None) -> dict:
    subject = str(subject or "").strip().lower()
    if not _HEX64.match(subject):
        raise ValueError("subject 必须是 64 位 hex 公钥")
    if not isinstance(rating, int) or not (RATING_MIN <= rating <= RATING_MAX):
        raise ValueError("rating 必须是 %d..%d 的整数" % (RATING_MIN, RATING_MAX))
    if not _HEX64.match(str(thread or "").strip().lower()):
        raise ValueError("thread 必须指向真实会话事件（64 位 hex）")
    if len(note) > 280:
        raise ValueError("note 过长（≤280 字）")
    content = {"schema": SIGNAL_SCHEMA, "subject": subject, "rating": int(rating),
               "thread": thread.strip().lower(), "note": note, "hard_score_weight": 0}
    evt = {
        "kind": SIGNAL_KIND,
        "created_at": _now(created_at),
        "tags": [["d", signal_d(subject)],
                 ["t", TAG_REPUTATION], ["t", TAG_SOFT],
                 ["e", thread.strip().lower(), "", "root"],
                 ["client", comms_events.CLIENT_TAG]],
        "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
        "pubkey": "",
    }
    return comms_events.sign_event(secret, evt)


def parse_signal(event: dict) -> dict | None:
    """解析并校验一条软信号；自评 / 缺 thread / 签名坏一律返回 None。"""
    if not isinstance(event, dict) or event.get("kind") != SIGNAL_KIND:
        return None
    try:
        content = json.loads(event.get("content") or "{}")
    except ValueError:
        return None
    if content.get("schema") != SIGNAL_SCHEMA:
        return None
    subject = str(content.get("subject") or "").strip().lower()
    author = str(event.get("pubkey") or "").strip().lower()
    if not (_HEX64.match(subject) and _HEX64.match(author)):
        return None
    if subject == author:
        return None                       # 自评无效
    rating = content.get("rating")
    if not isinstance(rating, int) or not (RATING_MIN <= rating <= RATING_MAX):
        return None
    if not _HEX64.match(str(content.get("thread") or "").strip().lower()):
        return None
    if not comms_events.verify_event(event):
        return None
    return {"author": author, "subject": subject, "rating": rating,
            "thread": str(content["thread"]).lower(),
            "note": str(content.get("note") or ""), "at": int(event.get("created_at") or 0),
            "id": str(event.get("id") or "")}


def aggregate(events) -> dict:
    """按被评者聚合：一作者一条（取最新），返回软摘要。**不含任何硬分**。"""
    per_subject: dict[str, dict[str, dict]] = {}
    for evt in events or ():
        sig = parse_signal(evt)
        if not sig:
            continue
        bucket = per_subject.setdefault(sig["subject"], {})
        old = bucket.get(sig["author"])
        if old is None or sig["at"] >= old["at"]:
            bucket[sig["author"]] = sig
    out = {}
    for subject, bucket in per_subject.items():
        ratings = sorted(v["rating"] for v in bucket.values())
        mid = ratings[len(ratings) // 2] if len(ratings) % 2 else \
            (ratings[len(ratings) // 2 - 1] + ratings[len(ratings) // 2]) / 2.0
        out[subject] = {"signals": len(ratings), "median": mid,
                        "mean": round(sum(ratings) / float(len(ratings)), 2),
                        "authors": sorted(bucket), "hard_score_weight": 0}
    return out


def discover_filter(subject: str | None = None) -> dict:
    flt = {"kinds": [SIGNAL_KIND], "#t": [TAG_REPUTATION, TAG_SOFT], "limit": 200}
    if subject:
        flt["#d"] = [signal_d(subject)]
    return flt


def discover(client, subject: str | None = None, *, limit: int = 200) -> list[dict]:
    """走 `#t` 拉软信号（本 relay 上唯一可靠的非频道发现方式）。"""
    flt = discover_filter(subject)
    flt["limit"] = int(limit)
    return list(client.query([flt]))


# --------------------------------------------------------------------------- #
# 双边盲承诺 - 揭示
# --------------------------------------------------------------------------- #
def _commit_hash(rating: int, nonce: str, subject: str, author: str, salt: str) -> str:
    return _sha("%d|%s|%s|%s|%s" % (int(rating), nonce, subject.lower(), author.lower(), salt))


def commit_d(rating: int, nonce: str, subject: str, author: str, salt: str) -> str:
    return "repc-" + _commit_hash(rating, nonce, subject, author, salt)[:16]


def reveal_d(rating: int, nonce: str, subject: str, author: str, salt: str) -> str:
    return "repr-" + _commit_hash(rating, nonce, subject, author, salt)[:16]


def build_commit(secret: str, *, subject: str, rating: int, nonce: str, salt: str,
                 thread: str, created_at=None) -> dict:
    """只发哈希：此时谁都看不出分数，也就没法「你给 5 我也给 5」。"""
    subject = subject.lower()
    author = _author_of(secret)
    if not _HEX64.match(subject):
        raise ValueError("subject 必须是 64 位 hex 公钥")
    d = commit_d(rating, nonce, subject, author, salt)
    content = {"schema": SIGNAL_SCHEMA + "#commit", "subject": subject,
               "commit": _commit_hash(rating, nonce, subject, author, salt),
               "thread": thread.lower()}
    evt = {"kind": SIGNAL_KIND, "created_at": _now(created_at),
           "tags": [["d", d], ["t", TAG_REPUTATION], ["t", TAG_COMMIT],
                    ["e", thread.lower(), "", "root"], ["client", comms_events.CLIENT_TAG]],
           "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
           "pubkey": ""}
    return comms_events.sign_event(secret, evt)


def build_reveal(secret: str, *, subject: str, rating: int, nonce: str, salt: str,
                 thread: str, created_at=None) -> dict:
    """揭示：把 rating + nonce + salt 公开，别人用同一公式校验哈希。"""
    author = _author_of(secret)
    d = reveal_d(rating, nonce, subject.lower(), author, salt)
    content = {"schema": SIGNAL_SCHEMA + "#reveal", "subject": subject.lower(),
               "rating": int(rating), "nonce": nonce, "salt": salt,
               "thread": thread.lower()}
    evt = {"kind": SIGNAL_KIND, "created_at": _now(created_at),
           "tags": [["d", d], ["t", TAG_REPUTATION], ["t", TAG_REVEAL],
                    ["e", thread.lower(), "", "root"], ["client", comms_events.CLIENT_TAG]],
           "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
           "pubkey": ""}
    return comms_events.sign_event(secret, evt)


def _author_of(secret: str) -> str:
    from . import keys
    return keys.pubkey_from_secret(secret)


def parse_commit(event: dict) -> dict | None:
    return _parse_pair(event, "#commit", TAG_COMMIT)


def parse_reveal(event: dict) -> dict | None:
    return _parse_pair(event, "#reveal", TAG_REVEAL)


def _parse_pair(event: dict, suffix: str, tag: str) -> dict | None:
    if not isinstance(event, dict) or event.get("kind") != SIGNAL_KIND:
        return None
    tags = [t for t in (event.get("tags") or []) if t and t[0] == "t"]
    if not any(len(t) > 1 and t[1] == tag for t in tags):
        return None
    try:
        content = json.loads(event.get("content") or "{}")
    except ValueError:
        return None
    if content.get("schema") != SIGNAL_SCHEMA + suffix:
        return None
    if not comms_events.verify_event(event):
        return None
    content["author"] = str(event.get("pubkey") or "").lower()
    content["at"] = int(event.get("created_at") or 0)
    content["id"] = str(event.get("id") or "")
    return content


def resolve(commits, reveals, *, now=None) -> dict:
    """把承诺与揭示配对：哈希对得上才成立；超时未揭示记 no-show。"""
    now = _now(now)
    done, pending, broken = [], [], []
    by_d = {}
    for evt in reveals or ():
        d = next((t[1] for t in (evt or {}).get("tags") or [] if t and t[0] == "d"), "")
        if d:
            by_d[d] = evt
    for evt in commits or ():
        row = parse_commit(evt)
        if not row:
            continue
        want_reveal = "repr-" + str(row.get("commit") or "")[:16]
        hit = by_d.get(want_reveal)
        if hit is None:
            age = now - int(row.get("at") or 0)
            (pending if age <= REVEAL_TTL else broken).append(
                {"author": row["author"], "subject": row.get("subject"),
                 "thread": row.get("thread"), "at": row.get("at"),
                 "state": "pending" if age <= REVEAL_TTL else "no-show"})
            continue
        got = parse_reveal(hit)
        if not got:
            broken.append({"author": row["author"], "subject": row.get("subject"),
                           "state": "bad-reveal"})
            continue
        if got["author"] != row["author"]:
            broken.append({"author": row["author"], "subject": row.get("subject"),
                           "state": "author-mismatch"})
            continue
        recomputed = _commit_hash(got["rating"], got["nonce"], got["subject"],
                                  got["author"], got["salt"])
        if recomputed != row["commit"]:
            broken.append({"author": row["author"], "subject": row.get("subject"),
                           "state": "hash-mismatch"})
            continue
        done.append({"author": row["author"], "subject": got["subject"],
                     "rating": int(got["rating"]), "thread": got["thread"],
                     "at": got["at"], "state": "revealed"})
    return {"revealed": done, "pending": pending, "broken": broken,
            "hard_score_weight": HARD_SCORE_WEIGHT}
