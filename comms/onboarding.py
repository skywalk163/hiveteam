# -*- coding: utf-8 -*-
"""comms.onboarding —— 只读协作起步：外部派单进人工中转队列，人批后才允许派给 Worker。

对「把权限交给 agent 去跟别的 OPC 的 agent 合作」感到不安时，最稳的起步方式不是全量开放，
而是**单向只读 + 人工中转**：

  1. 外部派单先落到 ``submit_inbound`` 的人工队列（``pending_human``），**绝不自动派给 Worker**；
  2. 人钥签名 ``approve_intake`` 审批后，``dispatch_to_worker`` 才放行；
  3. 单向输出 ``export_output`` 在 read_only 下允许直接签名回传结果。

升级到 ``bidirectional`` 必须由人钥审批并写入 ``mode_history``；收紧方向无需审批。
本模块纯标准库、复用 ``comms.envelope`` / ``comms.keys``，不联网、不发真实事件、不读真实密钥。
不替代 T-0912 的签名协作账本，也不改既有信封协议行为。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
import time
from typing import Any, Iterable

from . import envelope as env_mod
from . import keys

MODES = ("read_only", "bidirectional")
DEFAULT_MODE = "read_only"

APPROVAL_SCHEMA = "hiveteam.onboarding-approval/v1"

#: 原因码（OnboardingError.code）
ERR_PEER_NOT_ALLOWED = "peer_not_allowed"
ERR_INVALID_MODE = "invalid_mode"
ERR_TAMPERED_EVENT = "tampered_event"
ERR_APPROVER_NOT_HUMAN = "approver_not_human"
ERR_NOT_APPROVED = "not_approved"
ERR_ALREADY_DISPATCHED = "already_dispatched"
ERR_RECORD_NOT_FOUND = "record_not_found"
ERR_APPROVAL_REQUIRED = "approval_required"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SIG_RE = re.compile(r"^[0-9a-f]{128}$")

INBOX_FIELDS = ("record_id", "event_id", "sender", "type", "thread", "subject",
                "status", "received_at", "approvals")
APPROVAL_FIELDS = ("schema", "record_id", "event_id", "approver", "issued_at", "sig")
MODE_HISTORY_FIELDS = ("from_mode", "to_mode", "approver", "at")


class OnboardingError(ValueError):
    """只读协作起步的拒绝错误；``code`` 为明确原因码，消息里也带 code。"""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        msg = code if not detail else "%s: %s" % (code, detail)
        super().__init__(msg)


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def _key_set(raw: Iterable, what: str) -> set[str]:
    if raw is None:
        return set()
    if isinstance(raw, str):
        raw = [raw]
    out: set[str] = set()
    for item in raw:
        if not _is_hex64(item):
            raise OnboardingError("invalid_pubkey", "%s 必须是 64 位小写 hex" % what)
        out.add(item)
    return out


def _approval_payload(approval: dict) -> dict:
    return {
        "schema": approval.get("schema"),
        "record_id": approval.get("record_id"),
        "event_id": approval.get("event_id"),
        "approver": approval.get("approver"),
        "issued_at": approval.get("issued_at"),
    }


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


class ReadOnlyGateway:
    """人工中转网关：外部输入暂存 → 人批签字 → 才允许派给 Worker。"""

    def __init__(self, *, allowed_peers: Iterable[str], human_pubkeys: Iterable[str],
                 mode: str = DEFAULT_MODE):
        if mode not in MODES:
            raise OnboardingError(ERR_INVALID_MODE, "mode 只允许 %s" % "/".join(MODES))
        self.allowed_peers = _key_set(allowed_peers, "allowed_peers")
        self.human_pubkeys = _key_set(human_pubkeys, "human_pubkeys")
        self.mode = mode
        self.inbox: dict[str, dict] = {}
        self.outbound: list[dict] = []
        self.mode_history: list[dict] = []
        self.dispatched: list[dict] = []

    # -- 入站 -------------------------------------------------------------
    def submit_inbound(self, event: dict) -> dict:
        """外部事件入站：验签并暂存；绝不能在这里派给 Worker 或自动执行。"""
        try:
            env = env_mod.parse_envelope(event)
        except Exception as exc:
            raise OnboardingError(ERR_TAMPERED_EVENT, str(exc)) from exc

        if env.sender not in self.allowed_peers:
            raise OnboardingError(ERR_PEER_NOT_ALLOWED, "sender 不在 allowed_peers")

        record_id = env.event_id
        if record_id in self.inbox:
            return self.inbox[record_id]

        if env.type in ("request", "delegate"):
            status = "pending_human"
        else:
            status = "observed"
        record = {
            "record_id": record_id,
            "event_id": env.event_id,
            "sender": env.sender,
            "type": env.type,
            "thread": env.thread,
            "subject": env.subject,
            "status": status,
            "received_at": int(time.time()),
            "approvals": [],
        }
        self.inbox[record_id] = record
        return record

    # -- 人审签字 ---------------------------------------------------------
    def _require_record(self, record_id: str) -> dict:
        rec = self.inbox.get(record_id)
        if rec is None:
            raise OnboardingError(ERR_RECORD_NOT_FOUND, "没有记录 %r" % (record_id,))
        return rec

    def approve_intake(self, record_id: str, *, approver_secret: str) -> dict:
        """人钥审批入站记录；agent 钥（不在 human_pubkeys）一律拒。"""
        rec = self._require_record(record_id)
        try:
            approver = keys.pubkey_from_secret(approver_secret)
        except Exception as exc:
            raise OnboardingError(ERR_APPROVER_NOT_HUMAN, "approver_secret 不是合法私钥") from exc
        if approver not in self.human_pubkeys:
            raise OnboardingError(ERR_APPROVER_NOT_HUMAN, "审批人不在 human_pubkeys")

        if rec["status"] == "observed":
            raise OnboardingError(ERR_APPROVAL_REQUIRED, "observed 记录无需/不可审批")

        for existing in rec["approvals"]:
            if isinstance(existing, dict) and existing.get("approver") == approver:
                return existing  # 同一人重复调用幂等

        if rec["status"] == "dispatched":
            if rec["approvals"]:
                return rec["approvals"][0]
            raise OnboardingError(ERR_ALREADY_DISPATCHED, "记录已派单且无既有审批")

        approval = {
            "schema": APPROVAL_SCHEMA,
            "record_id": rec["record_id"],
            "event_id": rec["event_id"],
            "approver": approver,
            "issued_at": int(time.time()),
        }
        digest = hashlib.sha256(_canonical_bytes(_approval_payload(approval))).digest()
        approval["sig"] = keys.bip340_sign(approver_secret, digest)
        rec["approvals"].append(approval)
        rec["status"] = "approved"
        return approval

    # -- 派单给 Worker -----------------------------------------------------
    def _valid_approvals(self, rec: dict) -> list[dict]:
        valid = []
        for ap in rec.get("approvals") or []:
            if not isinstance(ap, dict):
                continue
            if ap.get("schema") != APPROVAL_SCHEMA:
                continue
            if ap.get("record_id") != rec["record_id"] or ap.get("event_id") != rec["event_id"]:
                continue
            approver = ap.get("approver")
            if approver not in self.human_pubkeys:
                continue
            issued = ap.get("issued_at")
            if isinstance(issued, bool) or not isinstance(issued, int):
                continue
            sig = ap.get("sig")
            if not isinstance(sig, str) or not _SIG_RE.match(sig):
                continue
            digest = hashlib.sha256(_canonical_bytes(_approval_payload(ap))).digest()
            if keys.bip340_verify(approver, digest, sig):
                valid.append(ap)
        return valid

    def dispatch_to_worker(self, record_id: str) -> dict:
        """人批后（或 bidirectional 模式）把入站请求派给 Worker；绝不自动调用。"""
        rec = self._require_record(record_id)
        if rec["status"] == "dispatched":
            raise OnboardingError(ERR_ALREADY_DISPATCHED, "记录已派单")
        if rec["type"] not in ("request", "delegate"):
            raise OnboardingError(ERR_NOT_APPROVED, "只有 request/delegate 可派单")
        if rec["sender"] not in self.allowed_peers:
            raise OnboardingError(ERR_PEER_NOT_ALLOWED, "sender 不在 allowed_peers")

        if self.mode == "read_only":
            if rec["status"] != "approved" or not self._valid_approvals(rec):
                raise OnboardingError(ERR_NOT_APPROVED, "read_only 模式必须先有人钥审批")
            basis = "human_approval"
        else:  # bidirectional
            if rec["status"] not in ("pending_human", "approved"):
                raise OnboardingError(ERR_NOT_APPROVED, "记录状态不可派单")
            basis = "bidirectional"

        result = {
            "record_id": rec["record_id"],
            "event_id": rec["event_id"],
            "sender": rec["sender"],
            "type": rec["type"],
            "worker": "worker",
            "basis": basis,
            "dispatched_at": int(time.time()),
        }
        rec["status"] = "dispatched"
        self.dispatched.append(result)
        return result

    # -- 模式切换 ---------------------------------------------------------
    def switch_mode(self, new_mode: str, *, approver_secret: str | None = None) -> dict:
        if new_mode not in MODES:
            raise OnboardingError(ERR_INVALID_MODE, "mode 只允许 %s" % "/".join(MODES))
        if new_mode == self.mode:
            return {"from_mode": self.mode, "to_mode": new_mode, "approver": "",
                    "at": int(time.time()), "changed": False}
        if self.mode == "read_only" and new_mode == "bidirectional":
            if not approver_secret:
                raise OnboardingError(ERR_APPROVAL_REQUIRED, "升级 bidirectional 必须有人钥审批")
            try:
                approver = keys.pubkey_from_secret(approver_secret)
            except Exception as exc:
                raise OnboardingError(ERR_APPROVER_NOT_HUMAN, "审批私钥不合法") from exc
            if approver not in self.human_pubkeys:
                raise OnboardingError(ERR_APPROVER_NOT_HUMAN, "审批人不在 human_pubkeys")
        else:
            # 收紧方向（bidirectional → read_only）无需审批
            approver = ""

        entry = {
            "from_mode": self.mode,
            "to_mode": new_mode,
            "approver": approver,
            "at": int(time.time()),
        }
        self.mode = new_mode
        self.mode_history.append(entry)
        out = dict(entry)
        out["changed"] = True
        return out

    # -- 单向输出 ---------------------------------------------------------
    def export_output(self, *, secret: str, to_peer: str, thread: str,
                      reply_to: str, body: dict) -> dict:
        """单向输出（本地 agent 给外部的结果）：read_only 下允许，无需人审。"""
        if to_peer not in self.allowed_peers:
            raise OnboardingError(ERR_PEER_NOT_ALLOWED, "to_peer 不在 allowed_peers")
        event = env_mod.build_envelope(
            secret=secret, envelope_type="result", to=[to_peer], body=body,
            thread=thread, reply_to=reply_to)
        self.outbound.append({
            "event_id": event["id"],
            "to_peer": to_peer,
            "thread": thread,
            "reply_to": reply_to,
            "at": int(time.time()),
        })
        return event

    # -- 快照 -------------------------------------------------------------
    def snapshot(self) -> dict:
        """可 JSON 序列化快照；不含任何私钥。"""
        return {
            "mode": self.mode,
            "inbox": copy.deepcopy(list(self.inbox.values())),
            "outbound": copy.deepcopy(self.outbound),
            "mode_history": copy.deepcopy(self.mode_history),
        }


# ---------------------------------------------------------------------------
# 自检：python -m comms.onboarding --self-test（临时钥，离线，不联网）
# ---------------------------------------------------------------------------

def _self_test() -> int:
    peer_sk = keys.generate_secret()
    peer_pk = keys.pubkey_from_secret(peer_sk)
    local_sk = keys.generate_secret()
    local_pk = keys.pubkey_from_secret(local_sk)
    human_sk = keys.generate_secret()
    human_pk = keys.pubkey_from_secret(human_sk)

    gateway = ReadOnlyGateway(allowed_peers=[peer_pk], human_pubkeys=[human_pk])
    event = env_mod.build_envelope(
        secret=peer_sk, envelope_type="delegate", to=[local_pk],
        body={"text": "只读协作起步自检任务", "task": "T-0914"})
    rec = gateway.submit_inbound(event)
    s1 = rec["status"]
    assert s1 == "pending_human" and not gateway.dispatched
    gateway.approve_intake(rec["record_id"], approver_secret=human_sk)
    s2 = gateway.inbox[rec["record_id"]]["status"]
    assert s2 == "approved"
    out = gateway.dispatch_to_worker(rec["record_id"])
    s3 = gateway.inbox[rec["record_id"]]["status"]
    assert s3 == "dispatched" and out["basis"] == "human_approval"

    # 单向输出示例
    result_evt = gateway.export_output(
        secret=local_sk, to_peer=peer_pk, thread=rec["thread"],
        reply_to=rec["event_id"], body={"status": "ok", "text": "只读输出示例"})
    assert env_mod.parse_envelope(result_evt).type == "result"

    print("pending_human → approved → dispatched")
    print(json.dumps({"ok": True, "steps": [s1, s2, s3],
                      "basis": out["basis"],
                      "outbound": len(gateway.outbound)},
                     ensure_ascii=False))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m comms.onboarding")
    parser.add_argument("--self-test", action="store_true", dest="self_test")
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())