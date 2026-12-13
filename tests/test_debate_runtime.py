# -*- coding: utf-8 -*-
"""T-0818 验收：辩论运行（事件投影 + debate.jsonl + 版本门）。

判据（卡面）：
  * 本地 fixture relay 跑完 5 轮 + 人裁决：事件顺序正确、四个签名者互不相同、
    重复提交不产生第二条；
  * 缺 challenger → 卡 blocked 且原因可读；补角色后继续，已有轮次不丢、不重排；
  * 任一行缺 claim_ids 或 refs → 校验失败并指出原因；篡改签名 → sig_ok=false 且不入房间；
  * hive 版本低于下限 → 不进入辩论，日志/状态文件都有 debate-disabled 原因。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

import validate_contract as vc  # noqa: E402
from bridge import debate_runtime as dr  # noqa: E402
from debate_agents import make_agents  # noqa: E402

N = vc.N_ORDER
G = vc.G_POINT
ROOT_EVENT_ID = "ab" * 32
CHANNEL_UUID = "6a39f0c2-7d1b-4c8e-9a3f-5e2b1d4c8a70"
TID = "T-0818"
HIVE_OK = "0.16.11"
MIN_OK = "0.16.11"


def _tagged_hash(tag: str, payload: bytes) -> bytes:
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def _key(role: str) -> bytes:
    return hashlib.sha256(("hiveteam-g2-debate:" + role).encode()).digest()


def _sign(role: str, msg: bytes):
    seckey = _key(role)
    d = int.from_bytes(seckey, "big") % N
    P = vc.point_mul(d, G)
    if P[1] % 2 == 1:
        d = N - d
    aux = b"\x00" * 32
    t = bytes(a ^ b for a, b in zip(seckey, _tagged_hash("BIP0340/aux", aux)))
    k0 = int.from_bytes(
        _tagged_hash("BIP0340/nonce", t + P[0].to_bytes(32, "big") + msg), "big") % N
    R = vc.point_mul(k0, G)
    k = k0 if R[1] % 2 == 0 else N - k0
    e = int.from_bytes(
        _tagged_hash("BIP0340/challenge",
                     R[0].to_bytes(32, "big") + P[0].to_bytes(32, "big") + msg), "big") % N
    sig = R[0].to_bytes(32, "big") + ((k + e * d) % N).to_bytes(32, "big")
    return P[0].to_bytes(32, "big").hex(), sig.hex()


def _pub(role: str) -> str:
    return _sign(role, b"")[0]


def _event(role, event, rnd, claims=None, refs=None, card=None, attempt=1,
           created_at=1797000100, actor_kind=None, signer=None):
    signer = signer or role
    pk = _pub(signer)
    content = {
        "v": 0,
        "event": event,
        "idem": "debate:%s:%d:%s:%d" % (TID, rnd, role, attempt),
        "tid": TID,
        "round": rnd,
        "role": role,
        "claims": claims or [],
        "refs": refs or [],
        "occurred_at": "2026-12-13T00:30:00Z",
        "channel": "task-" + TID,
        "actor": {"kind": actor_kind or ("human" if role == "judge" else "agent"),
                  "id": "skywalk" if role == "judge" else "doubao-win",
                  "pubkey": pk},
        "card": card or {},
    }
    tags = [
        ["h", CHANNEL_UUID],
        ["e", ROOT_EVENT_ID, "", "root"],
        ["t", "hive.debate." + event.split(".", 1)[1]],
        ["t", "hive.v0"],
        ["p", pk],
    ]
    content_str = json.dumps(content, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"))
    body = {"pubkey": pk, "created_at": created_at, "kind": 45003,
            "tags": tags, "content": content_str}
    event_id = vc.canonical_id(body)
    body["id"] = event_id
    body["sig"] = _sign(signer, bytes.fromhex(event_id))[1]
    return body


def _participants(challenger=True):
    parts = [{"role": "proposer", "id": "doubao-win", "pubkey": _pub("proposer")}]
    if challenger:
        parts.append({"role": "challenger", "id": "fb98", "pubkey": _pub("challenger")})
    parts.append({"role": "synthesizer", "id": "workbuddy", "pubkey": _pub("synthesizer")})
    return parts


def _opened(challenger=True, attempt=1):
    agents = make_agents()
    claim = agents["proposer"].claim(1)
    card = {
        "topic": "辩论线程怎么落在现有事件栈",
        "question": "不新增 kind 能否承载五轮辩论？",
        "participants": _participants(challenger),
        "rules": {"max_rounds": 5, "max_claims_per_round": 8},
    }
    return _event("proposer", "debate.opened", 1, [claim], [], card, attempt=attempt)


def _full_chain():
    agents = make_agents()
    opened = _opened()
    c1 = agents["proposer"].claim(1)["id"]
    r2 = agents["challenger"].speak(2, [c1])
    c2 = r2["claims"][0]["id"]
    r3 = agents["proposer"].speak(3, [c2])
    c3 = r3["claims"][0]["id"]
    r4 = agents["synthesizer"].speak(4, [c3])
    c4 = r4["claims"][0]["id"]
    return [
        _event("proposer", "debate.opened", 1, [agents["proposer"].claim(1)], [],
               {"topic": "辩论线程怎么落在现有事件栈",
                "question": "不新增 kind 能否承载五轮辩论？",
                "participants": _participants(),
                "rules": {"max_rounds": 5, "max_claims_per_round": 8}}),
        _event("challenger", "debate.round", 2, r2["claims"], r2["refs"],
               {"summary": "第 2 轮：指出迁移成本缺基线"}),
        _event("proposer", "debate.round", 3, r3["claims"], r3["refs"],
               {"summary": "第 3 轮：补基线数据"}),
        _event("synthesizer", "debate.round", 4, r4["claims"], r4["refs"],
               {"summary": "第 4 轮：收敛为两步迁移"}),
        _event("judge", "debate.verdict", 5, [], [c4],
               {"verdict": "proposer", "rationale": "第 4 轮综合给出了可回滚的两步迁移",
                "judge_id": "skywalk"}),
        _event("judge", "debate.closed", 6, [], [],
               {"reason": "verdict_issued", "detail": "裁决已出，线程收口"}, created_at=1797000600),
    ]


def _projector(tmp_path, hive_version=HIVE_OK, min_version=MIN_OK, sink=None):
    """本地 fixture relay：sink(channel, payload) 只把投影记进列表，不起网络。"""
    room = []
    sink = sink or (lambda channel, payload: room.append(payload))
    proj = dr.DebateProjector(tmp_path, hive_version=hive_version,
                              min_version=min_version, sink=sink)
    return proj, room


# ------------------------------------------------------------------ 全链 ---


def test_五轮加裁决全链投影(tmp_path):
    proj, room = _projector(tmp_path)
    for event in _full_chain():
        res = proj.ingest(event)
        assert res["status"] == "projected", res

    # 事件顺序正确、频道一致
    assert [p["round"] for p in room] == [1, 2, 3, 4, 5, 6]
    assert {p["channel"] for p in room} == {"task-" + TID}
    # 四个签名者互不相同（proposer / challenger / synthesizer / judge）
    pubs = [p["content"]["actor"]["pubkey"] for p in room]
    assert len(set(pubs)) == 4
    # 实录一行一轮、字段固定
    rows = proj.read_lines(TID)
    assert len(rows) == 6
    for row in rows:
        assert set(row) == {"round", "role", "pubkey", "claim_ids", "refs",
                            "idem", "ts", "sig_ok"}
        assert row["sig_ok"] is True
    assert [r["round"] for r in rows] == [1, 2, 3, 4, 5, 6]
    assert rows[1]["refs"] == ["c-1-1"]
    assert rows[4]["claim_ids"] == []
    # 状态文件可见：启用、版本、最后事件
    status = json.loads(proj.status_path(TID).read_text(encoding="utf-8"))
    assert status["enabled"] is True and status["last_event"] == "debate.closed"


def test_重复提交只留一条(tmp_path):
    proj, room = _projector(tmp_path)
    chain = _full_chain()
    for event in chain:
        assert proj.ingest(event)["status"] == "projected"
    dup = proj.ingest(chain[1])
    assert dup["status"] == "duplicate"
    assert len(proj.read_lines(TID)) == 6
    assert len(room) == 6


# -------------------------------------------------------------- 版本门 ---


def test_hive版本不足时整体关闭并留痕(tmp_path):
    proj, room = _projector(tmp_path, hive_version="0.16.9", min_version="0.16.11")
    assert proj.enabled is False
    res = proj.ingest(_opened())
    assert res["status"] == "blocked"
    assert "debate-disabled: hive 0.16.9 < required 0.16.11" in res["reason"]
    assert room == []
    status = json.loads(proj.status_path(TID).read_text(encoding="utf-8"))
    assert status["enabled"] is False
    assert status["reason"].startswith("debate-disabled: ")
    assert not proj.jsonl_path(TID).exists()


def test_没有下限时同样拒绝启用(tmp_path):
    proj, _ = _projector(tmp_path, hive_version="0.16.11", min_version="")
    assert proj.enabled is False
    assert "debate_min_version" in proj.disabled_reason


# ---------------------------------------------------------- 缺角色与续跑 ---


def test_缺challenger进blocked补齐后继续(tmp_path):
    proj, room = _projector(tmp_path)
    res = proj.ingest(_opened(challenger=False))
    assert res["status"] == "blocked"
    assert "challenger" in res["reason"]
    assert room == []
    status = json.loads(proj.status_path(TID).read_text(encoding="utf-8"))
    assert "challenger" in status["blocked"]

    # 补齐后用新 attempt 重开：正常收下，轮次从 1 开始
    res = proj.ingest(_opened(challenger=True, attempt=2))
    assert res["status"] == "projected"
    assert [r["round"] for r in proj.read_lines(TID)] == [1]


def test_已有轮次不丢不重排(tmp_path):
    proj, room = _projector(tmp_path)
    chain = _full_chain()
    assert proj.ingest(chain[0])["status"] == "projected"
    # 第 2 轮先让 synthesizer 发（角色不允许）→ blocked，不落行
    bad = _event("synthesizer", "debate.round", 2,
                 [{"id": "c-2-1", "text": "抢跑的综合", "kind": "synthesis"}],
                 ["c-1-1"], {"summary": "抢跑"})
    res = proj.ingest(bad)
    assert res["status"] == "blocked" and "第 2 轮不允许" in res["reason"]
    # 跳轮到 3 → blocked
    res = proj.ingest(chain[2])
    assert res["status"] == "blocked" and "轮次不可跳" in res["reason"]
    # 正常第 2 轮 → 收下；第 1 轮那一行原样保留
    assert proj.ingest(chain[1])["status"] == "projected"
    rows = proj.read_lines(TID)
    assert [r["round"] for r in rows] == [1, 2]
    assert rows[0]["claim_ids"] == ["c-1-1"]


def test_没有开辩就发言被拒(tmp_path):
    proj, _ = _projector(tmp_path)
    res = proj.ingest(_event("challenger", "debate.round", 2,
                             [{"id": "c-2-1", "text": "抢跑质疑", "kind": "risk"}],
                             ["c-1-1"], {"summary": "没有 opened"}))
    assert res["status"] == "blocked" and "debate.opened" in res["reason"]


# -------------------------------------------------------------- 行级校验 ---


def test_缺claim与缺refs都指出原因(tmp_path):
    proj, room = _projector(tmp_path)
    assert proj.ingest(_full_chain()[0])["status"] == "projected"
    # 缺 claim
    res = proj.ingest(_event("challenger", "debate.round", 2, [], ["c-1-1"],
                             {"summary": "空口"}))
    assert res["status"] == "blocked" and "没有 claim" in res["reason"]
    # 缺 refs
    res = proj.ingest(_event("challenger", "debate.round", 2,
                             [{"id": "c-2-1", "text": "没有引用的质疑", "kind": "risk"}],
                             [], {"summary": "没引用"}))
    assert res["status"] == "blocked" and "没有 refs" in res["reason"]
    # 引用不存在的 claim
    res = proj.ingest(_event("challenger", "debate.round", 2,
                             [{"id": "c-2-1", "text": "引用未来的质疑", "kind": "risk"}],
                             ["c-9-9"], {"summary": "引用不存在"}))
    assert res["status"] == "blocked" and "不存在的 claim" in res["reason"]
    assert len(proj.read_lines(TID)) == 1
    assert room and len(room) == 1


# ------------------------------------------------------------ 签名与权限 ---


def test_篡改签名不进房间但留sig_ok_false(tmp_path):
    proj, room = _projector(tmp_path)
    event = _opened()
    event["sig"] = event["sig"][:-2] + ("00" if event["sig"][-2:] != "00" else "11")
    res = proj.ingest(event)
    assert res["status"] == "rejected"
    assert "签名无效" in res["reason"]
    assert room == []
    rows = proj.read_lines(TID)
    assert len(rows) == 1 and rows[0]["sig_ok"] is False


def test_agent冒充judge被拒且区分权限(tmp_path):
    proj, room = _projector(tmp_path)
    for event in _full_chain()[:4]:
        assert proj.ingest(event)["status"] == "projected"
    # agent 用自己的私钥签 verdict：签名是有效的，但 actor.kind=agent
    forged = _event("judge", "debate.verdict", 5, [], ["c-4-1"],
                    {"verdict": "proposer", "rationale": "我替人裁决了",
                     "judge_id": "doubao-win"},
                    actor_kind="agent", signer="proposer")
    res = proj.ingest(forged)
    assert res["status"] == "rejected"
    assert "签名者无 judge 权限" in res["reason"]
    assert "签名无效" not in res["reason"]
    assert room and room[-1]["round"] == 4
    assert len(proj.read_lines(TID)) == 4
