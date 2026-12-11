# -*- coding: utf-8 -*-
"""governance.receipt —— 决策凭证：谁能签、签什么、怎么验。

凭证是**Nostr 事件形状**（同一套 canonical JSON + sha256 id + BIP340 签名），
所以验签只用 `comms.keys.bip340_verify`，不引入第二套密码学。

签名对象 = 凭证 id（32 字节）。`approvals` 里每个席位各签一次，
`mode=multisig-detached` 表示「T 个分离签名」，不是聚合签名。
将来 FROST（`mode=frost`）只需把 approvals 换成单一 sig，验签口不变。
"""

from __future__ import annotations

import hashlib
import json
import time

from comms import keys

RECEIPT_SCHEMA = "hiveteam.governance-receipt/v1"
MODE_DETACHED = "multisig-detached"
MODE_FROST = "frost"

# 参与 id 计算的字段（approvals / sig 不进 id，否则签一个改一次）
_ID_FIELDS = ("schema", "op", "params", "params_hash", "prev", "epoch", "seq", "issued_at")


def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def params_hash(params) -> str:
    return _sha256(canonical(params or {}))


def receipt_id(receipt: dict) -> str:
    body = {k: receipt.get(k) for k in _ID_FIELDS}
    return _sha256(canonical(body))


def build_receipt(*, op: str, params: dict, prev: str = "0" * 64,
                  epoch: int = 1, seq: int = 1, issued_at=None) -> dict:
    """构造一条未签名凭证（`id` 已算好，等席位逐个签）。"""
    rec = {
        "schema": RECEIPT_SCHEMA,
        "op": str(op),
        "params": dict(params or {}),
        "params_hash": params_hash(params),
        "prev": str(prev or "0" * 64),
        "epoch": int(epoch),
        "seq": int(seq),
        "issued_at": int(issued_at if issued_at is not None else time.time()),
        "mode": MODE_DETACHED,
        "approvals": [],
    }
    rec["id"] = receipt_id(rec)
    return rec


def add_approval(receipt: dict, *, seat: str, secret: str) -> dict:
    """某席位签一次；重复签同一席位会被去重（不报错，便于重试）。"""
    rec = json.loads(json.dumps(receipt))     # 深拷贝，避免共享 approvals
    pk = keys.pubkey_from_secret(secret)
    for a in rec.get("approvals") or []:
        if a.get("seat") == seat:
            return rec
    sig = keys.bip340_sign(secret, bytes.fromhex(rec["id"]))
    rec.setdefault("approvals", []).append({"seat": str(seat), "pubkey": pk, "sig": sig})
    return rec


def verify_receipt(receipt: dict, policy, *, prev_expected: str | None = None,
                   expected_op: str | None = None) -> tuple:
    """校验一条凭证。返回 (ok, problems)。

    只做纯校验：不读文件、不联网、不取当前时间以外的环境。
    """
    problems: list[str] = []
    if not isinstance(receipt, dict):
        return False, ["凭证不是 JSON 对象"]
    if receipt.get("schema") != RECEIPT_SCHEMA:
        problems.append("schema 必须是 " + RECEIPT_SCHEMA)
    op = str(receipt.get("op") or "")
    if op not in getattr(policy, "data", {}).get("ops", {}):
        problems.append("未登记的操作：%r" % op)
    if expected_op and op != expected_op:
        problems.append("凭证 op=%s 与本次操作 %s 不符（不能挪用）" % (op, expected_op))
    if receipt.get("params_hash") != params_hash(receipt.get("params") or {}):
        problems.append("params_hash 与 params 不符（参数被改过）")
    if receipt.get("id") != receipt_id(receipt):
        problems.append("id 与内容不符（凭证被改过）")
    try:
        epoch = int(receipt.get("epoch"))
    except (TypeError, ValueError):
        epoch = -1
        problems.append("epoch 不是整数")
    if epoch != getattr(policy, "epoch", epoch):
        problems.append("epoch=%s 与策略 epoch=%s 不符（旧轮次凭证）"
                        % (receipt.get("epoch"), getattr(policy, "epoch", "-")))
    if prev_expected is not None and str(receipt.get("prev")) != str(prev_expected):
        problems.append("prev 与链头不符（缺环或并行链）")

    approvals = receipt.get("approvals") or []
    if not isinstance(approvals, list) or not approvals:
        problems.append("没有任何席位签名")
        approvals = []
    seen: set[str] = set()
    valid: list[str] = []
    for item in approvals:
        if not isinstance(item, dict):
            problems.append("approvals 里有非对象项")
            continue
        seat_id = str(item.get("seat") or "")
        pk = str(item.get("pubkey") or "").strip().lower()
        sig = str(item.get("sig") or "")
        if seat_id in seen:
            problems.append("席位 %s 重复签名" % seat_id)
            continue
        seen.add(seat_id)
        seat = policy.seat(seat_id)
        if seat is None:
            problems.append("未登记的席位：%r" % seat_id)
            continue
        if str(seat.get("pubkey") or "").strip().lower() != pk:
            problems.append("席位 %s 的公钥与策略不符" % seat_id)
            continue
        try:
            ok_sig = keys.bip340_verify(pk, bytes.fromhex(str(receipt.get("id"))), sig)
        except ValueError:
            ok_sig = False
        if not ok_sig:
            problems.append("席位 %s 的签名验不过" % seat_id)
            continue
        valid.append(seat_id)

    want = policy.threshold_for(op) if op else 1
    if len(valid) < want:
        problems.append("有效签名 %d 个，少于门槛 %d" % (len(valid), want))
    return (not problems), problems


def receipt_filename(receipt: dict) -> str:
    epoch = int(receipt.get("epoch") or 0)
    seq = int(receipt.get("seq") or 0)
    op = str(receipt.get("op") or "op").replace(".", "-")
    return "%03d-%06d-%s.json" % (epoch, seq, op)


def file_hash(text: str) -> str:
    """链指针：对凭证文件的原始文本取 sha256（含 approvals，改一个字节就断链）。"""
    return _sha256(text)
