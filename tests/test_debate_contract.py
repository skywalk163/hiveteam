# -*- coding: utf-8 -*-
"""T-0815 验收：辩论协议 v0（四角色 / 五轮 / 45003 分型 / 裁决归人）。

判据（卡面）：
  * 3 轮 fixture 走通；
  * 四类反例全部被拒且错误信息指名原因：
    改签名 / 跳轮 / 引用不存在的 claim / agent 冒充 judge；
  * 同一 idem 重复提交只保留一条；
  * 文档、schema、fixture、校验器四处字段一致，没有第二份权威表。
"""

import json
import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import validate_contract as vc  # noqa: E402

N = vc.N_ORDER
G = vc.G_POINT
ROOT_ID = "ab" * 32
CHANNEL_UUID = "6a39f0c2-7d1b-4c8e-9a3f-5e2b1d4c8a70"
TID = "T-0815"
SCHEMA = json.loads((ROOT / "contracts" / "debate.schema.json").read_text(encoding="utf-8"))


def _tagged_hash(tag, payload):
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def _key(role):
    return hashlib.sha256(("hiveteam-g2-debate:" + role).encode()).digest()


def _sign(role, msg):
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


def _pub(role):
    return _sign(role, b"")[0]


def _event(role, event, rnd, claims=None, refs=None, card=None, created_at=1797000100,
           actor_kind=None, signer=None):
    signer = signer or role
    pk = _pub(signer)
    content = {
        "v": 0,
        "event": event,
        "idem": "debate:%s:%d:%s:1" % (TID, rnd, role),
        "tid": TID,
        "round": rnd,
        "role": role,
        "claims": claims or [],
        "refs": refs or [],
        "occurred_at": "2026-12-13T00:30:00Z",
        "channel": "task-T-0815",
        "actor": {
            "kind": actor_kind or ("human" if role == "judge" else "agent"),
            "id": "skywalk" if role == "judge" else "doubao-win",
            "pubkey": pk,
        },
        "card": card or {},
    }
    tags = [
        ["h", CHANNEL_UUID],
        ["e", ROOT_ID, "", "root"],
        ["t", "hive.debate." + event.split(".", 1)[1]],
        ["t", "hive.v0"],
        ["p", pk],
    ]
    content_str = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    body = {"pubkey": pk, "created_at": created_at, "kind": 45003, "tags": tags,
            "content": content_str}
    event_id = vc.canonical_id(body)
    body["id"] = event_id
    body["sig"] = _sign(signer, bytes.fromhex(event_id))[1]
    return body


def _opened(role="proposer", claims=None, participants=None):
    card = {
        "topic": "辩论线程怎么落在现有事件栈",
        "question": "不新增 kind 能否承载五轮辩论？",
        "participants": participants or [
            {"role": "proposer", "id": "doubao-win", "pubkey": _pub("proposer")},
            {"role": "challenger", "id": "fb98", "pubkey": _pub("challenger")},
            {"role": "synthesizer", "id": "workbuddy", "pubkey": _pub("synthesizer")},
        ],
        "rules": {"max_rounds": 5, "max_claims_per_round": 8},
    }
    return _event(role, "debate.opened", 1,
                  claims or [{"id": "c-1-1", "text": "线程根仍是 card.created", "kind": "proposal"}],
                  [], card)


def _round(role, rnd, claims, refs):
    return _event(role, "debate.round", rnd, claims, refs, {"summary": "第 %d 轮" % rnd})


def _verdict(role="judge", refs=None, verdict="proposer", actor_kind=None, signer=None):
    return _event(
        role, "debate.verdict", 5, [], refs or ["c-4-1"],
        {"verdict": verdict, "rationale": "按第 4 轮综合结论裁决", "judge_id": "skywalk"},
        actor_kind=actor_kind, signer=signer)


def _three_round_chain():
    return [
        {"name": "opened", "event": _opened(), "content": None},
        {"name": "critique", "event": _round(
            "challenger", 2,
            [{"id": "c-2-1", "text": "读错 t 标签会丢事件", "kind": "risk"}],
            ["c-1-1"]), "content": None},
        {"name": "rebuttal", "event": _round(
            "proposer", 3,
            [{"id": "c-3-1", "text": "校验器交叉校验 t 与 content.event", "kind": "counter"}],
            ["c-2-1"]), "content": None},
    ]


def _records(events):
    out = []
    for item in events:
        content = json.loads(item["event"]["content"])
        out.append({"name": item.get("name", ""), "event": item["event"], "content": content})
    return out


def _validate_chain(events):
    for item in events:
        content, errors = vc.validate_debate_event(item["event"], SCHEMA, expected_root=ROOT_ID)
        assert not errors, (item.get("name"), errors)
        item["content"] = content


# --------------------------------------------------------------------------- #
# 正向：3 轮 fixture 走通
# --------------------------------------------------------------------------- #
def test_three_round_chain_passes():
    chain = _three_round_chain()
    _validate_chain(chain)
    assert vc.debate_sequence_errors(_records(chain)) == []


def test_committed_debate_fixtures_pass():
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "validate_contract.py")],
                         cwd=str(ROOT), capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "6 个 debate 事件" in out.stdout


def test_kind_is_always_45003():
    assert SCHEMA["properties"]["kind"]["const"] == 45003
    fixtures = sorted((ROOT / "contracts" / "fixtures" / "debate").glob("*.json"))
    for path in fixtures:
        event = json.loads(path.read_text(encoding="utf-8"))
        expected = 45001 if path.name.startswith("00-root") else 45003
        assert event["kind"] == expected, path.name


# --------------------------------------------------------------------------- #
# 反例 1：改签名
# --------------------------------------------------------------------------- #
def test_tampered_signature_is_rejected():
    event = _opened()
    event["sig"] = ("0" if event["sig"][0] != "0" else "1") + event["sig"][1:]
    _, errors = vc.validate_debate_event(event, SCHEMA, expected_root=ROOT_ID)
    assert any("签名校验失败" in e for e in errors), errors


# --------------------------------------------------------------------------- #
# 反例 2：跳轮
# --------------------------------------------------------------------------- #
def test_skipped_round_is_rejected():
    chain = _three_round_chain()[:2]  # 1、2 轮
    chain.append({"name": "synthesis", "event": _round(
        "synthesizer", 4,
        [{"id": "c-4-1", "text": "综合结论", "kind": "synthesis"}],
        ["c-2-1"]), "content": None})
    _validate_chain(chain)
    errors = vc.debate_sequence_errors(_records(chain))
    assert any("轮次不可跳" in e for e in errors), errors


# --------------------------------------------------------------------------- #
# 反例 3：引用不存在的 claim
# --------------------------------------------------------------------------- #
def test_ref_to_unknown_claim_is_rejected():
    chain = _three_round_chain()
    chain[1]["event"] = _round(
        "challenger", 2,
        [{"id": "c-2-1", "text": "读错 t 标签会丢事件", "kind": "risk"}],
        ["c-9-9"])
    _validate_chain(chain)
    errors = vc.debate_sequence_errors(_records(chain))
    assert any("不存在的 claim" in e for e in errors), errors


# --------------------------------------------------------------------------- #
# 反例 4：agent 冒充 judge
# --------------------------------------------------------------------------- #
def test_agent_impersonating_judge_is_rejected():
    chain = _three_round_chain()
    chain.append({"name": "synthesis", "event": _round(
        "synthesizer", 4,
        [{"id": "c-4-1", "text": "综合结论", "kind": "synthesis"}],
        ["c-3-1"]), "content": None})
    chain.append({"name": "verdict", "event": _verdict(
        role="judge", refs=["c-4-1"], actor_kind="agent", signer="proposer"), "content": None})
    for item in chain[:-1]:
        content, errors = vc.validate_debate_event(item["event"], SCHEMA, expected_root=ROOT_ID)
        assert not errors, (item.get("name"), errors)
        item["content"] = content
    chain[-1]["content"] = json.loads(chain[-1]["event"]["content"])
    errors = vc.debate_sequence_errors(_records(chain))
    assert any("必须由人签名" in e or "agent 参与者名单" in e for e in errors), errors


def test_judge_signature_with_agent_key_is_rejected():
    # role=judge 但用 proposer 的私钥签（pubkey 不在参与者名单的情况另测）
    event = _verdict()
    assert vc.bip340_verify(event["pubkey"], bytes.fromhex(event["id"]), event["sig"])
    # 把签名者换成 agent 参与者：内容与 id 一起改，签名仍然有效，但身份不对
    agent_event = _event(
        "judge", "debate.verdict", 5, [], ["c-4-1"],
        {"verdict": "proposer", "rationale": "agent 自己宣布获胜", "judge_id": "doubao-win"},
        actor_kind="agent", signer="proposer")
    content, errors = vc.validate_debate_event(agent_event, SCHEMA, expected_root=ROOT_ID)
    assert any("必须由人签名" in e for e in errors), errors


# --------------------------------------------------------------------------- #
# 同一 pubkey 同一轮兼任 proposer 与 challenger
# --------------------------------------------------------------------------- #
def test_same_pubkey_cannot_hold_both_roles_in_one_round():
    chain = _three_round_chain()
    # 第 3 轮同一把钥既当 proposer 又当 challenger
    chain.append({"name": "both", "event": _event(
        "challenger", "debate.round", 3,
        [{"id": "c-3-2", "text": "自己反驳自己", "kind": "counter"}],
        ["c-2-1"], {"summary": "第 3 轮兼任"}, actor_kind="agent",
        signer="proposer"), "content": None})
    _validate_chain(chain)
    errors = vc.debate_sequence_errors(_records(chain))
    assert any("兼任 proposer 与 challenger" in e for e in errors), errors


# --------------------------------------------------------------------------- #
# 幂等：同一 idem 只保留一条
# --------------------------------------------------------------------------- #
def test_duplicate_idem_keeps_one_record():
    open_records = _records([{"name": "a", "event": _opened()}])
    dup_event = _opened()
    assert json.loads(dup_event["content"])["idem"] == "debate:T-0815:1:proposer:1"
    assert dup_event["id"] == _opened()["id"]
    # 校验器主流程对 fixture 目录去重后应只报 6 条（7 个 debate 文件含 1 条重复）
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "validate_contract.py")],
                         cwd=str(ROOT), capture_output=True, text=True)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "6 个 debate 事件" in out.stdout
    assert len(open_records) == 1


# --------------------------------------------------------------------------- #
# 文档 / schema / 校验器一致
# --------------------------------------------------------------------------- #
def test_doc_schema_and_validator_agree():
    doc = (ROOT / "docs" / "辩论机制.md").read_text(encoding="utf-8")
    for ev in vc.DEBATE_EVENTS:
        assert ev in doc
        assert "hive." + ev in doc
    for field in SCHEMA["$defs"]["envelope"]["required"]:
        assert field in doc, field
    for role in ("proposer", "challenger", "synthesizer", "judge"):
        assert role in doc
        assert role in SCHEMA["$defs"]["envelope"]["properties"]["role"]["enum"]
    assert "45003" in doc
    assert SCHEMA["properties"]["kind"]["const"] == vc.DEBATE_KIND == 45003
    assert set(vc.DEBATE_EVENTS) == {
        "debate.opened", "debate.round", "debate.verdict", "debate.closed"
    }
