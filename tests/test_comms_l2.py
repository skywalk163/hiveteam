# -*- coding: utf-8 -*-
"""T-0747 M2 信封：四信封形状 / 防伪 / 隐私红线 / relay 往返（全部离线）。

跑法：python -m pytest -q tests/test_comms_l2.py
"""

from __future__ import annotations

import json

import pytest

from comms import envelope as env
from comms import events, keys

SK_A = "11" * 32
SK_B = "22" * 32
SK_C = "33" * 32
PK_A = keys.pubkey_from_secret(SK_A)
PK_B = keys.pubkey_from_secret(SK_B)
PK_C = keys.pubkey_from_secret(SK_C)
TS = 1_800_000_000


def make(etype: str, *, sk: str = SK_A, to=(PK_B,), body=None, thread="",
         seq=1, reply_to="", subject="", created_at=TS) -> dict:
    return env.build_envelope(
        secret=sk, envelope_type=etype, to=list(to),
        body=body if body is not None else {"text": "hi"},
        thread=thread, seq=seq, reply_to=reply_to, subject=subject,
        created_at=created_at)


# --------------------------------------------------------------------------- #
# kind 号段：必须是 NIP-01 非可替换段，且一种信封一个 kind
# --------------------------------------------------------------------------- #
def test_envelope_kinds_are_in_application_nonreplaceable_range():
    for etype in env.TYPE_ORDER:
        kind = env.kind_of(etype)
        # 40000–49999 = 应用自定义、**非**可替换。落到 30000–39999 会让
        # 后来的同 thread 消息覆盖先前消息，会话历史直接丢。
        assert 40000 <= kind <= 49999
        assert env.type_of_kind(kind) == etype
    assert env.ALL_KINDS == (40001, 40002, 40003, 40004, 40005)
    assert len(set(env.ALL_KINDS)) == 5


def test_progress_is_a_kind_but_not_an_envelope():
    """progress 有自己的 kind，但不在「四信封」里：它不期待回执。"""
    assert env.ENVELOPE_TYPES == ("request", "reply", "delegate", "result")
    assert "progress" not in env.ENVELOPE_TYPES
    assert env.kind_of("progress") == 40005
    assert env.EXPECTS["progress"] == ""
    assert "progress" not in env.STARTS_THREAD


def test_kind_base_is_configurable_but_bounded(monkeypatch):
    monkeypatch.setenv("HIVE_COMMS_KIND_BASE", "45000")
    assert env._kind_base() == 45000
    monkeypatch.setenv("HIVE_COMMS_KIND_BASE", "30078")   # 可替换段：必须拒
    with pytest.raises(ValueError):
        env._kind_base()
    monkeypatch.setenv("HIVE_COMMS_KIND_BASE", "not-a-number")
    with pytest.raises(ValueError):
        env._kind_base()


# --------------------------------------------------------------------------- #
# 四信封形状
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("etype,expects", [
    ("request", "reply"),
    ("reply", ""),
    ("delegate", "result"),
    ("result", ""),
    ("progress", ""),
])
def test_each_envelope_has_expected_type_and_expectation(etype, expects):
    body = {"status": "ok"} if etype == "result" else {"text": "hi"}
    if etype == "progress":
        body = {"pct": 30}
    kw = {}
    if etype in env.NEEDS_REPLY_TO:
        parent = make("delegate" if etype in ("result", "progress") else "request")
        kw = {"thread": json.loads(parent["content"])["thread"],
              "reply_to": parent["id"]}
    evt = make(etype, body=body, **kw)
    parsed = env.parse_envelope(evt)
    assert parsed.type == etype
    assert parsed.kind == env.kind_of(etype)
    assert parsed.expects == expects
    assert parsed.sender == PK_A
    assert parsed.to == [PK_B]


def test_thread_id_is_32_hex_and_reused_across_the_thread():
    root = make("request")
    content = json.loads(root["content"])
    assert len(content["thread"]) == 32
    assert content["thread"] == content["thread"].lower()
    assert int(content["thread"], 16) >= 0            # 合法 hex
    reply = make("reply", thread=content["thread"], reply_to=root["id"])
    assert json.loads(reply["content"])["thread"] == content["thread"]


def test_request_and_delegate_start_threads_but_reply_and_result_cannot():
    for etype in env.STARTS_THREAD:
        assert env.parse_envelope(make(etype)).is_root
    for etype in env.NEEDS_REPLY_TO:
        with pytest.raises(env.EnvelopeError):   # 没有 thread
            make(etype)
        with pytest.raises(env.EnvelopeError):   # 有 thread 但没 reply_to
            make(etype, thread="ab" * 16)


def test_p_and_e_tags_match_content():
    root = make("request", to=(PK_B, PK_C))
    parsed = env.parse_envelope(root)
    assert events.tag_values(root, "p") == [PK_B, PK_C]
    assert events.tag_values(root, "t") == ["request"]
    reply = make("reply", thread=parsed.thread, reply_to=root["id"])
    assert events.tag_values(reply, "e") == [root["id"]]


def test_recipients_are_deduped_and_bounded():
    evt = make("request", to=(PK_B, PK_B, PK_C))
    assert env.parse_envelope(evt).to == [PK_B, PK_C]
    with pytest.raises(env.EnvelopeError):
        make("request", to=())
    # 上限按「去重后」算：9 个不同收件人才越界，重复的不算。
    many = [keys.pubkey_from_secret("%02x" % (i + 1) * 32) for i in range(9)]
    with pytest.raises(env.EnvelopeError):
        make("request", to=many)
    make("request", to=many[: env.MAX_TO])            # 正好 8 个：放行


# --------------------------------------------------------------------------- #
# 防伪：签名 + from 必须等于 pubkey
# --------------------------------------------------------------------------- #
def test_signature_verifies_and_tampering_is_rejected():
    evt = make("delegate")
    assert events.verify_event(evt)
    tampered = dict(evt, content=evt["content"].replace("hi", "evil"))
    with pytest.raises(env.EnvelopeError):
        env.parse_envelope(tampered)
    assert not events.verify_event(tampered)


def test_forged_sender_is_rejected():
    """B 拿 A 的事件改 content 声称自己发的 —— 签名会崩，必须拒。"""
    evt = make("request")
    forged = json.loads(json.dumps(evt))
    forged["content"] = forged["content"].replace(PK_A, PK_B)
    with pytest.raises(env.EnvelopeError):
        env.parse_envelope(forged)


def test_content_type_must_match_kind():
    evt = make("request")
    content = json.loads(evt["content"])
    content["type"] = "delegate"
    evt["content"] = json.dumps(content)
    events.sign_event(SK_A, evt)          # 重新签名，只剩类型不一致
    with pytest.raises(env.EnvelopeError, match="不一致"):
        env.parse_envelope(evt)


def test_expect_from_and_expect_to_are_enforced():
    evt = make("request")
    env.parse_envelope(evt, expect_from=PK_A, expect_to=PK_B)   # 对得上
    with pytest.raises(env.EnvelopeError):
        env.parse_envelope(evt, expect_from=PK_C)               # 不是 C 发的
    with pytest.raises(env.EnvelopeError):
        env.parse_envelope(evt, expect_to=PK_C)                 # 不是发给 C 的


def test_tag_content_split_is_rejected():
    """p 标签指向 B、content.to 指向 C 的分裂信封必须拒。"""
    evt = make("request", to=(PK_B,))
    evt["tags"] = [t for t in evt["tags"] if t[0] != "p"] + [["p", PK_C]]
    events.sign_event(SK_A, evt)
    with pytest.raises(env.EnvelopeError, match="p 标签"):
        env.parse_envelope(evt)


def test_parse_rejects_wrong_schema_and_bad_kind():
    evt = make("request")
    content = json.loads(evt["content"])
    content["schema"] = "other/v1"
    evt["content"] = json.dumps(content)
    events.sign_event(SK_A, evt)
    with pytest.raises(env.EnvelopeError, match="schema"):
        env.parse_envelope(evt)
    with pytest.raises(env.EnvelopeError):
        env.parse_envelope({"kind": 1, "content": "{}", "pubkey": PK_A})


# --------------------------------------------------------------------------- #
# body 约束：不收多余键、result 必须明说成败
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("etype,body", [
    ("request", {"text": "hi", "status": "ok"}),      # request 不许带 status
    ("reply", {"artifacts": []}),                      # reply 不许带 artifacts
    ("delegate", {"text": "x", "artifacts": []}),
    ("result", {"status": "ok", "task": "T-1"}),       # result 不许带 task
    ("progress", {"pct": 30, "status": "ok"}),         # progress 不许带 status
])
def test_body_keys_are_per_type(etype, body):
    kw = {}
    if etype in env.NEEDS_REPLY_TO:
        parent = make("delegate" if etype in ("result", "progress") else "request")
        kw = {"thread": json.loads(parent["content"])["thread"],
              "reply_to": parent["id"]}
    with pytest.raises(env.EnvelopeError, match="不允许"):
        make(etype, body=body, **kw)


def test_result_must_declare_status():
    root = make("delegate")
    with pytest.raises(env.EnvelopeError, match="status"):
        make("result", body={"text": "done"}, thread=env.parse_envelope(root).thread,
             reply_to=root["id"])
    for status in env.RESULT_STATUSES:
        evt = make("result", body={"status": status},
                   thread=env.parse_envelope(root).thread, reply_to=root["id"])
        assert env.parse_envelope(evt).status() == status


def test_body_rejects_empty_and_oversized():
    with pytest.raises(env.EnvelopeError):
        make("request", body={})
    with pytest.raises(env.EnvelopeError):
        make("request", body={"text": "x" * (env.MAX_TEXT + 1)})
    with pytest.raises(env.EnvelopeError):
        make("request", body={"data": ["not", "an", "object"]})
    with pytest.raises(env.EnvelopeError):
        make("delegate", body={"text": "x", "task": "有 空格"})


def test_artifacts_are_validated():
    root = make("delegate")
    th = env.parse_envelope(root).thread
    ok = make("result", body={"status": "ok", "artifacts": [
        {"kind": "commit", "ref": "abc123", "note": "已合入"}]},
        thread=th, reply_to=root["id"])
    assert env.parse_envelope(ok).body["artifacts"][0]["ref"] == "abc123"
    with pytest.raises(env.EnvelopeError):
        make("result", body={"status": "ok", "artifacts": [{"kind": "x", "path": "/etc"}]},
             thread=th, reply_to=root["id"])


def test_seq_starts_at_one_and_must_be_positive():
    assert env.parse_envelope(make("request", seq=1)).seq == 1
    with pytest.raises(env.EnvelopeError):
        make("request", seq=0)


# --------------------------------------------------------------------------- #
# progress：进度事件（不是信封）
# --------------------------------------------------------------------------- #
def _progress_body(**kw):
    return {"pct": 40, **kw}


def test_progress_requires_a_parent_delegate():
    with pytest.raises(env.EnvelopeError):        # 没 thread
        make("progress", body=_progress_body())
    with pytest.raises(env.EnvelopeError):        # 有 thread 没 reply_to
        make("progress", body=_progress_body(), thread="ab" * 16)


def test_progress_pct_is_bounded_int():
    d = make("delegate")
    th, pid = env.parse_envelope(d).thread, d["id"]
    for pct in (0, 50, 100):
        evt = make("progress", body={"pct": pct}, thread=th, reply_to=pid)
        assert env.parse_envelope(evt).pct() == pct
    for bad in (-1, 101, 1000):
        with pytest.raises(env.EnvelopeError):
            make("progress", body={"pct": bad}, thread=th, reply_to=pid)
    with pytest.raises(env.EnvelopeError):
        make("progress", body={"pct": 40.5}, thread=th, reply_to=pid)


def test_progress_rejects_bool_pct():
    """Python 里 True 是 int 的子类，不显式排除就会把 True 当成 1%。"""
    d = make("delegate")
    th, pid = env.parse_envelope(d).thread, d["id"]
    with pytest.raises(env.EnvelopeError):
        make("progress", body={"pct": True}, thread=th, reply_to=pid)


def test_progress_text_only_is_allowed():
    """没有 pct 只有 text 的进度也该收：不是所有任务都能估百分比。"""
    d = make("delegate")
    evt = make("progress", body={"text": "还在跑"}, thread=env.parse_envelope(d).thread,
               reply_to=d["id"])
    parsed = env.parse_envelope(evt)
    assert parsed.is_progress
    assert parsed.pct() == 0
    assert parsed.body["text"] == "还在跑"


def test_progress_is_not_an_envelope_so_it_never_expects_a_reply():
    d = make("delegate")
    evt = make("progress", body=_progress_body(),
               thread=env.parse_envelope(d).thread, reply_to=d["id"])
    parsed = env.parse_envelope(evt)
    assert parsed.expects == ""
    assert not parsed.is_root


def test_progress_carries_the_same_anti_forgery_guarantees():
    d = make("delegate")
    th, pid = env.parse_envelope(d).thread, d["id"]
    evt = make("progress", body=_progress_body(), thread=th, reply_to=pid)
    assert events.verify_event(evt)
    forged = json.loads(json.dumps(evt))
    forged["content"] = forged["content"].replace(PK_A, PK_B)
    with pytest.raises(env.EnvelopeError):
        env.parse_envelope(forged)


# --------------------------------------------------------------------------- #
# 隐私红线：信封是明文公开的，构建期就得拒收
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("body", [
    {"text": r"工作目录在 G:\dswork\duan-light-merge"},
    {"text": "联系我 workbuddy@192.168.0.88"},
    {"text": "password=hunter2"},
    {"data": {"host": "DESKTOP-6LFQUO8"}},
    {"data": {"ssh_user": "workbuddy"}},
])
def test_envelope_rejects_private_or_internal_content(body):
    with pytest.raises(env.EnvelopeError):
        make("request", body=body)


def test_envelope_contains_no_secrets_or_paths():
    evt = make("delegate", body={"text": "跑一下 pytest", "task": "T-0747"},
               subject="子任务")
    blob = json.dumps(evt, ensure_ascii=False).lower()
    for needle in ("nsec1", "password", "token", "skywalk", "c:\\\\", "g:\\\\"):
        assert needle not in blob
    assert SK_A not in evt["content"]


# --------------------------------------------------------------------------- #
# 与 relay 往返（内存假 relay，离线）
# --------------------------------------------------------------------------- #
class FakeRelay:
    """内存 relay：按 kind / #p 过滤；publish 前验签。"""

    def __init__(self):
        self.events: list[dict] = []

    def publish(self, event: dict) -> None:
        assert events.verify_event(event), "坏事件不该被发出来"
        self.events.append(event)

    def query(self, filters):
        out = []
        for flt in filters:
            for e in self.events:
                if "kinds" in flt and int(e["kind"]) not in flt["kinds"]:
                    continue
                if "#p" in flt:
                    ps = events.tag_values(e, "p")
                    if not set(ps) & set(flt["#p"]):
                        continue
                out.append(e)
        return out


def test_envelope_roundtrips_through_a_relay():
    relay = FakeRelay()
    evt = make("delegate", body={"text": "跑测试", "task": "T-0747"})
    relay.publish(evt)
    got = relay.query([{"kinds": env.kinds(), "#p": [PK_B]}])
    assert len(got) == 1
    parsed = env.parse_envelope(got[0], expect_to=PK_B)
    assert parsed.type == "delegate" and parsed.body["task"] == "T-0747"


def test_relay_filter_excludes_envelopes_for_other_agents():
    relay = FakeRelay()
    relay.publish(make("request", to=(PK_B,)))
    relay.publish(make("request", to=(PK_C,), sk=SK_A))
    assert len(relay.query([{"kinds": env.kinds(), "#p": [PK_B]}])) == 1


def test_new_thread_id_is_unique():
    ids = {env.new_thread_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(len(i) == 32 for i in ids)
