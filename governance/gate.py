# -*- coding: utf-8 -*-
"""governance.gate —— 门禁：动手之前先验凭证。

执行脚本调用 `Gate.check(op, receipt)`，返回 0 才允许改成员 / 改开关 / 改配置。
这里**不联网、不持钥**，只读三个文件：策略、凭证目录、冻结标记。

三条硬规矩：
  1. 凭证先行（没凭证就不执行）；
  2. 链不断（`prev` 必须等于当前链头哈希）；
  3. 冻结优先（紧急制动期间，谁都执行不了，包括签署人自己）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .policy import Policy, default_dir, load_policy, validate
from .receipt import file_hash, receipt_filename, verify_receipt

GENESIS = "0" * 64
DEFAULT_FREEZE_SCOPE = ("member.add", "member.remove", "auto_land.global", "relay.config")


class Gate:
    def __init__(self, *, root=None, directory=None):
        self.dir = Path(directory) if directory else default_dir(root)
        self.policy_path = self.dir / "policy.json"
        self.receipts_dir = self.dir / "receipts"
        self.freeze_path = self.dir / "freeze.json"
        self.attendance_path = self.dir / "attendance.jsonl"

    # -- 读 ---------------------------------------------------------------
    def policy(self) -> Policy:
        return load_policy(self.policy_path)

    def head(self) -> tuple:
        """返回 (最新凭证路径 | None, 链头哈希)。空链的链头是全 0。"""
        files = self._receipt_files()
        if not files:
            return None, GENESIS
        path = files[-1]
        try:
            return path, file_hash(path.read_text(encoding="utf-8"))
        except OSError:
            return None, GENESIS

    def _receipt_files(self) -> list[Path]:
        if not self.receipts_dir.is_dir():
            return []
        rows = []
        for p in self.receipts_dir.glob("*.json"):
            stem = p.stem.split("-")
            try:
                epoch, seq = int(stem[0]), int(stem[1])
            except (IndexError, ValueError):
                continue
            rows.append((epoch, seq, p))
        rows.sort()
        return [p for _e, _s, p in rows]

    def next_seq(self) -> int:
        files = self._receipt_files()
        if not files:
            return 1
        try:
            return int(files[-1].stem.split("-")[1]) + 1
        except (IndexError, ValueError):
            return len(files) + 1

    # -- 冻结（break-glass） ----------------------------------------------
    def freeze(self) -> dict | None:
        try:
            return json.loads(self.freeze_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def freeze_active(self, now=None) -> tuple:
        data = self.freeze()
        if not data:
            return False, {}
        now = time.time() if now is None else float(now)
        try:
            until = float(data.get("at") or 0) + float(data.get("ttl") or 0)
        except (TypeError, ValueError):
            return False, data
        return (now < until), data

    def arm_freeze(self, *, by_pubkey: str, scope=None, ttl: int | None = None,
                   reason: str = "") -> dict:
        """单人可拉闸；24h 内必须补 T 签追认，否则读时自动失效。"""
        policy = self.policy()
        row = {
            "op": "freeze",
            "by": str(by_pubkey or "").strip().lower(),
            "at": int(time.time()),
            "ttl": int(ttl if ttl is not None else policy.freeze_ttl),
            "scope": list(scope or DEFAULT_FREEZE_SCOPE),
            "reason": str(reason or "")[:200],
        }
        self.dir.mkdir(parents=True, exist_ok=True)
        self.freeze_path.write_text(json.dumps(row, ensure_ascii=False, indent=2) + "\n",
                                    encoding="utf-8")
        return row

    def lift_freeze(self) -> bool:
        try:
            self.freeze_path.unlink()
            return True
        except FileNotFoundError:
            return False

    # -- 校验 -------------------------------------------------------------
    def check(self, op: str, receipt, *, now=None, record: bool = True) -> dict:
        """返回报告 dict：`ok` 为 True 才允许执行。"""
        policy = self.policy()
        problems = validate(policy)
        configured = len(policy.configured_seats())
        if not configured:
            problems.append("治理尚未配置：`policy.json` 里没有任何有效席位公钥")

        frozen, fdata = self.freeze_active(now=now)
        if frozen and op in (fdata.get("scope") or DEFAULT_FREEZE_SCOPE):
            problems.append("冻结生效中（by=%s，剩 %ds），%s 被禁止"
                            % (str(fdata.get("by"))[:12],
                               max(0, int((fdata.get("at") or 0) + (fdata.get("ttl") or 0)
                                          - (time.time() if now is None else float(now)))),
                               op))

        if receipt is None:
            problems.append("没有凭证：高危操作必须带 --receipt")
            report = {"ok": False, "op": op, "problems": problems,
                      "signed": [], "missing": [s.get("id") for s in policy.configured_seats()]}
            self._attend(report, record=record)
            return report

        _head_path, head_hash = self.head()
        ok, more = verify_receipt(receipt, policy, prev_expected=head_hash,
                                  expected_op=op)
        problems.extend(more)
        signed = [str(a.get("seat")) for a in (receipt.get("approvals") or [])
                  if isinstance(a, dict)]
        missing = [str(s.get("id")) for s in policy.configured_seats()
                   if str(s.get("id")) not in signed]
        report = {
            "ok": (not problems),
            "op": op,
            "receipt_id": receipt.get("id"),
            "epoch": receipt.get("epoch"),
            "signed": signed,
            "missing": missing,
            "threshold": policy.threshold_for(op),
            "head": head_hash,
            "problems": problems,
        }
        self._attend(report, record=record)
        return report

    def _attend(self, report: dict, *, record: bool) -> None:
        if not record:
            return
        row = {
            "at": int(time.time()),
            "op": report.get("op"),
            "ok": bool(report.get("ok")),
            "receipt": report.get("receipt_id") or "",
            "signed": report.get("signed") or [],
            "missing": report.get("missing") or [],
            "problems": report.get("problems") or [],
        }
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with self.attendance_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # -- 落盘 -------------------------------------------------------------
    def append(self, receipt: dict, *, now=None) -> Path:
        """把已签凭证写进 receipts/：强制 seq 连续、prev 接链头。"""
        _path, head_hash = self.head()
        if str(receipt.get("prev")) not in (head_hash, GENESIS):
            raise ValueError("凭证 prev=%s 与链头 %s 不符" % (receipt.get("prev"), head_hash))
        rec = json.loads(json.dumps(receipt))
        rec["seq"] = self.next_seq()
        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        path = self.receipts_dir / receipt_filename(rec)
        path.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    # -- 自检 -------------------------------------------------------------
    def self_check(self) -> dict:
        policy = self.policy()
        problems = validate(policy)
        frozen, fdata = self.freeze_active()
        files = self._receipt_files()
        chain_ok, chain_problems = True, []
        prev = GENESIS
        for p in files:
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                chain_problems.append("凭证读不了：" + p.name)
                chain_ok = False
                continue
            if str(rec.get("prev")) != prev:
                chain_problems.append("断链：" + p.name)
                chain_ok = False
            ok, more = verify_receipt(rec, policy, prev_expected=prev)
            if not ok:
                chain_problems.extend("%s: %s" % (p.name, m) for m in more)
                chain_ok = False
            prev = file_hash(p.read_text(encoding="utf-8"))
            try:
                if int(rec.get("seq") or 0) != int(p.stem.split("-")[1]):
                    chain_problems.append("seq 与文件名不符：" + p.name)
                    chain_ok = False
            except (IndexError, ValueError):
                chain_problems.append("文件名不合规：" + p.name)
                chain_ok = False
        return {
            "dir": str(self.dir),
            "ok": (not problems) and chain_ok,
            "policy_problems": problems,
            "receipts": len(files),
            "chain_ok": chain_ok,
            "chain_problems": chain_problems,
            "seats": [s.get("id") for s in policy.configured_seats()],
            "threshold": policy.t,
            "epoch": policy.epoch,
            "frozen": bool(frozen),
            "freeze": fdata if frozen else None,
        }


def open_gate(root=None) -> Gate:
    return Gate(root=root, directory=os.environ.get("HIVE_GOVERNANCE_DIR") or None)
