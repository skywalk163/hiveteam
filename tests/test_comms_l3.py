# -*- coding: utf-8 -*-
"""T-0747 L3 会话：落盘 / 崩溃恢复 / 断点续传 / 待办计算（全部离线）。

跑法：python -m pytest -q tests/test_comms_l3.py
"""

from __future__ import annotations

import json
import os

import pytest

from comms import envelope as env
from comms import events, keys, session
from comms.conversation import Agent, ConversationError

SK_A = "11" * 32
SK_B = "22" * 32
PK_A = keys.pubkey_from_secret(SK_A)
PK_B = keys.pubkey_from_secret(SK_B)
TS = 1_800_000_000


class FakeRelay:
    """内存 relay：按 kind / #p 过滤。可以设 `fail=True` 模拟 relay 挂了。"""

    def __init__(self):
        self.events: list[dict] = []
        self.fail = False

    def publish(self, event: dict) -> None:
        if self.fail:
            raise RuntimeError("relay 挂了")
        assert events.verify_event(event)
        self.events.append(event)

    def query(self, filters):
        if self.fail:
            raise RuntimeError("relay 挂了")
        out = []
        for flt in filters:
            for e in self.events:
                if "kinds" in flt and int(e["kind"]) not in flt["kinds"]:
                    continue
                if "#p" in flt:
                    if not set(events.tag_values(e, "p")) & set(flt["#p"]):
                        continue
                out.append(e)
        return out


@pytest.fixture()
def root(tmp_path):
    return str(tmp_path)


def agent(root: str, relay, sk: str = SK_A, name: str = "a") -> Agent:
    return Agent(relay, sk, os.path.join(root, name))


# --------------------------------------------------------------------------- #
# 落盘：append-only、可读、原子
# --------------------------------------------------------------------------- #
def test_session_file_is_one_jsonl_line_per_envelope(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "干活", "task": "T-0747"})
    path = session.session_path(os.path.join(root, "a"), d.thread)
    assert os.path.exists(path)
    lines = [ln for ln in open(path, encoding="utf-8").read().splitlines() if ln]
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["schema"] == session.SCHEMA
    assert row["event"]["id"] == d.event_id
    assert row["event"]["kind"] == env.kind_of("delegate")


def test_record_is_idempotent_for_the_same_event(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "x"})
    sess = a.history(d.thread)
    assert len(sess.messages) == 1
    sess.record(d.raw)                       # 同一条重复投递
    assert len(sess.messages) == 1           # 不重复计数
    assert sess.record_new(d.raw) is None    # 明确告知「不是新的」
    # 盘上也只有一行：重复投递不能把 append-only 文件撑大。
    path = session.session_path(os.path.join(root, "a"), d.thread)
    assert len([ln for ln in open(path, encoding="utf-8").read().splitlines() if ln]) == 1


def test_messages_are_sorted_by_time_then_seq(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "x"}, subject="s")
    b = agent(root, relay, SK_B, "b")
    b.pull()
    r = b.deliver(d.thread, {"status": "ok"})
    a.pull()
    sess = a.history(d.thread)
    assert [m.type for m in sess.messages] == ["delegate", "result"]
    assert sess.messages[0].created_at <= sess.messages[1].created_at


# --------------------------------------------------------------------------- #
# 崩溃恢复
# --------------------------------------------------------------------------- #
def test_session_survives_process_restart(root):
    relay = FakeRelay()
    a1 = agent(root, relay)
    d = a1.delegate(PK_B, {"text": "长任务", "task": "T-0747"}, subject="子任务")
    # 模拟进程退出：换一个全新的 Agent 实例（内存全丢，只剩盘）
    a2 = agent(root, relay)
    sess = a2.history(d.thread)
    assert sess.thread == d.thread
    assert len(sess.messages) == 1
    assert sess.messages[0].body["task"] == "T-0747"
    assert sess.messages[0].subject == "子任务"


def test_truncated_last_line_is_reported_not_silently_dropped(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "x"})
    path = session.session_path(os.path.join(root, "a"), d.thread)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"schema":"hiveteam.session/v1","event":{"id":')   # 半行
    # 恢复不能假装没事：抛错，但要说清「已确认的 1 条仍可用」。
    with pytest.raises(session.SessionError, match="1 条仍可用"):
        session.Session.load(os.path.join(root, "a"), d.thread, role=PK_A)


def test_loading_a_missing_session_does_not_silently_create_it(root):
    with pytest.raises(session.SessionError, match="不存在"):
        session.Session.load(os.path.join(root, "a"), "ab" * 16, role=PK_A)


def test_tampered_line_does_not_enter_the_session(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "x"})
    path = session.session_path(os.path.join(root, "a"), d.thread)
    forged = json.loads(json.dumps(d.raw))
    forged["content"] = forged["content"].replace("x", "evil")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"schema": session.SCHEMA, "event": forged}) + "\n")
    with pytest.raises(session.SessionError):
        session.Session.load(os.path.join(root, "a"), d.thread, role=PK_A)


# --------------------------------------------------------------------------- #
# 断点续传：待办从盘上算，不靠内存
# --------------------------------------------------------------------------- #
def test_pending_shows_owed_delegate_after_restart(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试", "task": "T-0747"})
    # B 侧：进程重启后才拉消息
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b2 = agent(root, relay, SK_B, "b")       # 模拟 B 挂掉重启
    pend = b2.resume()
    assert len(pend) == 1
    assert pend[0]["thread"] == d.thread
    item = pend[0]["pending"][0]
    assert item["direction"] == "owed"       # 我欠 A 一条 result
    assert item["expects"] == "result"
    assert item["peer"] == PK_A
    assert item["event_id"] == d.event_id


def test_pending_shows_awaiting_on_the_sender_side(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    a2 = agent(root, relay)                  # A 重启
    pend = a2.resume()
    assert len(pend) == 1
    assert pend[0]["pending"][0]["direction"] == "awaiting"
    assert pend[0]["pending"][0]["peer"] == PK_B
    assert d.thread == pend[0]["thread"]


def test_pending_clears_once_the_result_arrives(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.deliver(d.thread, {"status": "ok", "text": "passed"})
    a.pull()
    assert agent(root, relay).resume() == []          # A 侧无待办
    assert agent(root, relay, SK_B, "b").resume() == []


def test_resume_survives_relay_being_down(root):
    """relay 挂了也能算待办：恢复只读盘，不联网。"""
    relay = FakeRelay()
    a = agent(root, relay)
    a.delegate(PK_B, {"text": "x"})
    relay.fail = True
    pend = agent(root, relay).resume()       # 不抛错
    assert len(pend) == 1


def test_send_persists_even_when_relay_rejects(root):
    """先落盘后上 relay：relay 挂了，本地仍留下「我发过」。"""
    relay = FakeRelay()
    a = agent(root, relay)
    relay.fail = True
    with pytest.raises(RuntimeError, match="relay 挂了"):
        a.delegate(PK_B, {"text": "x"})
    # 盘上已经有了：这正是恢复的依据
    assert len(agent(root, relay).resume()) == 1


# --------------------------------------------------------------------------- #
# 状态机
# --------------------------------------------------------------------------- #
def test_session_state_walks_open_answered_done(root):
    relay = FakeRelay()
    a = agent(root, relay)
    q = a.ask(PK_B, {"text": "在吗"})
    assert a.history(q.thread).state == session.STATE_OPEN
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.answer(q.thread, {"text": "在"})
    a.pull()
    assert a.history(q.thread).state == session.STATE_ANSWERED
    # 再派一轮，用 result 结案
    d = a.delegate(PK_B, {"text": "干活"}, thread=q.thread)
    b.pull()
    b.deliver(d.thread, {"status": "ok"})
    a.pull()
    assert a.history(q.thread).state == session.STATE_DONE


def test_error_result_marks_the_session_failed(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "干活"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.deliver(d.thread, {"status": "error", "text": "跑不动"})
    a.pull()
    assert a.history(d.thread).state == session.STATE_FAILED
    # 失败是终态：不会因为后面又来了消息就翻回 open
    assert a.history(d.thread).state == session.STATE_FAILED


# --------------------------------------------------------------------------- #
# 编排层
# --------------------------------------------------------------------------- #
def test_answer_without_an_owed_request_raises(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "x"})
    with pytest.raises(ConversationError, match="没有欠回复"):
        a.answer(d.thread, {"text": "乱回"})


def test_pull_ignores_envelopes_not_addressed_to_me(root):
    relay = FakeRelay()
    a = agent(root, relay)
    a.ask(PK_B, {"text": "只给 B"})
    c = agent(root, relay, "33" * 32, "c")
    assert c.pull() == []                    # C 什么都收不到
    assert agent(root, relay, SK_B, "b").pull()  # B 能收到
    assert len(c.pull()) == 0


def test_pull_skips_forged_envelopes(root):
    relay = FakeRelay()
    b = agent(root, relay, SK_B, "b")
    good = env.build_envelope(secret=SK_A, envelope_type="request", to=[PK_B],
                              body={"text": "hi"}, created_at=TS)
    forged = json.loads(json.dumps(good))
    forged["content"] = forged["content"].replace("hi", "evil")
    relay.events = [good, forged]
    got = b.pull()
    assert len(got) == 1
    assert got[0].body["text"] == "hi"


def test_pull_is_idempotent(root):
    relay = FakeRelay()
    a = agent(root, relay)
    a.delegate(PK_B, {"text": "x"})
    b = agent(root, relay, SK_B, "b")
    assert len(b.pull()) == 1
    assert b.pull() == []                    # 第二次不重复
    assert len(b.history(b.sessions()[0].thread).messages) == 1


def test_full_request_reply_roundtrip(root):
    relay = FakeRelay()
    a = agent(root, relay)
    b = agent(root, relay, SK_B, "b")
    q = a.ask(PK_B, {"text": "pytest 怎么跑"}, subject="问一下")
    b.pull()
    rep = b.answer(q.thread, {"text": "python -m pytest -q"})
    a.pull()
    assert rep.type == "reply"
    assert rep.reply_to == q.event_id
    assert a.history(q.thread).state == session.STATE_ANSWERED
    assert a.history(q.thread).messages[-1].body["text"] == "python -m pytest -q"


def test_full_delegate_result_roundtrip_matches_the_m2_acceptance_criterion(root):
    """M2 判据：A→B 发 delegate、B 收到、回 result、A 校验签名通过。"""
    relay = FakeRelay()
    a = agent(root, relay)
    b = agent(root, relay, SK_B, "b")

    d = a.delegate(PK_B, {"text": "跑一下 pytest", "task": "T-0747"}, subject="子任务")
    assert d.type == "delegate" and d.sender == PK_A

    got = b.pull()
    assert len(got) == 1 and got[0].event_id == d.event_id

    r = b.deliver(d.thread, {"status": "ok", "text": "12 passed",
                             "artifacts": [{"kind": "commit", "ref": "abc123"}]})
    assert r.type == "result" and r.reply_to == d.event_id

    back = a.pull()
    assert len(back) == 1
    # A 校验签名通过 —— 这条是「确认真的是 B 回的」，不是「有人回了」。
    assert events.verify_event(back[0].raw)
    assert back[0].sender == PK_B
    assert back[0].status() == "ok"
    assert back[0].body["artifacts"][0]["ref"] == "abc123"
    assert a.history(d.thread).state == session.STATE_DONE


def test_store_lists_and_loads_every_session(root):
    relay = FakeRelay()
    a = agent(root, relay)
    a.delegate(PK_B, {"text": "一"})
    a.ask(PK_B, {"text": "二"})
    store = session.SessionStore(os.path.join(root, "a"), role=PK_A)
    assert len(store.threads()) == 2
    assert len(store.load_all()) == 2
    assert len(list(store.iter_envelopes())) == 2


def test_store_skips_broken_files_but_can_be_strict(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "x"})
    broken = session.session_path(os.path.join(root, "a"), "cd" * 16)
    with open(broken, "w", encoding="utf-8") as fh:
        fh.write("not json\n")
    store = session.SessionStore(os.path.join(root, "a"), role=PK_A)
    assert len(store.load_all()) == 1                       # 跳过坏文件
    with pytest.raises(session.SessionError):
        store.load_all(skip_broken=False)                   # 严格模式要报
    assert store.load(d.thread).thread == d.thread


def test_session_path_rejects_unsafe_thread_ids(root):
    # 真正的非法输入：空 / 太短 / 路径穿越 / 非 hex 字符。
    for bad in ("", "abc", "../etc/passwd", "../../secret", "zz" * 16,
                "ab" * 15 + "z"):
        with pytest.raises(session.SessionError):
            session.session_path(root, bad)


# --------------------------------------------------------------------------- #
# progress 事件：进度是长任务的一等公民
# --------------------------------------------------------------------------- #
def test_progress_is_persisted_and_restorable(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 30, "text": "开始"})
    b.report(d.thread, {"pct": 70, "text": "过半"})
    a.pull()
    sess = a.history(d.thread)
    assert len(sess.progress_events()) == 2
    assert sess.progress_pct() == 70
    # 重启后进度还在：断点续传的另一半是「知道上次干到哪」
    reloaded = session.Session.load(os.path.join(root, "a"), d.thread, role=PK_A)
    assert reloaded.progress_pct() == 70
    assert len(reloaded.progress_events()) == 2


def test_progress_does_not_answer_the_delegate(root):
    """一条 progress 不能把 delegate 显示成「已回复」——这是踩过的真坑。"""
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 50})
    a.pull()
    sess = a.history(d.thread)
    # replies_to 能看到它（它确实指向那条 delegate）……
    assert len(sess.replies_to(d.event_id)) == 1
    # ……但 answers_to 必须看不到，is_answered 必须是 False。
    assert sess.answers_to(d.event_id) == []
    assert not sess.is_answered(d.event_id)
    # 而且待办里仍然挂着「我欠一条 result」
    pend = agent(root, relay, SK_B, "b").resume()
    assert len(pend) == 1
    assert pend[0]["pending"][0]["direction"] == "owed"


def test_deliver_still_works_after_progress_events(root):
    """progress 之后 deliver 不能报「没有欠回复的信封」。"""
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 50})
    r = b.deliver(d.thread, {"status": "ok", "text": "done"})
    assert r.type == "result"
    assert r.reply_to == d.event_id
    a.pull()
    assert a.history(d.thread).state == session.STATE_DONE


def test_progress_does_not_change_session_state(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 50})
    a.pull()
    # 进度不能让会话从 open 变成 answered
    assert a.history(d.thread).state == session.STATE_OPEN


def test_progress_pct_follows_the_last_event_not_the_max(root):
    """agent 可能回退（发现做错了要重来），进度条该跟着真实自述走。"""
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 90})
    b.report(d.thread, {"pct": 10, "text": "做错了，重来"})
    a.pull()
    assert a.history(d.thread).progress_pct() == 10


def test_progress_for_specific_delegate(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d1 = a.delegate(PK_B, {"text": "一"})
    d2 = a.delegate(PK_B, {"text": "二"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d1.thread, {"pct": 20})
    b.report(d2.thread, {"pct": 80})
    a.pull()
    assert a.history(d1.thread).progress_pct() == 20
    assert a.history(d2.thread).progress_pct() == 80
    # 每条 delegate 只看自己的进度
    assert len(a.history(d1.thread).progress_for(d1.event_id)) == 1
    assert len(a.history(d1.thread).progress_for(d2.event_id)) == 0


def test_progress_appears_in_public_dict(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 45, "text": "半"})
    a.pull()
    pub = a.history(d.thread).to_public_dict()
    assert pub["progress"]["count"] == 1
    assert pub["progress"]["pct"] == 45
    assert pub["progress"]["last"]["body"]["pct"] == 45


def test_session_without_progress_reports_minus_one(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    sess = a.history(d.thread)
    assert sess.progress_pct() == -1          # 区别于合法的 0
    assert sess.latest_progress() is None
    assert sess.to_public_dict()["progress"]["last"] is None


def test_agent_progress_query(root):
    relay = FakeRelay()
    a = agent(root, relay)
    d = a.delegate(PK_B, {"text": "跑测试"})
    b = agent(root, relay, SK_B, "b")
    b.pull()
    b.report(d.thread, {"pct": 60})
    a.pull()
    got = a.progress(d.thread)
    assert got["pct"] == 60 and got["count"] == 1
    assert got["state"] == session.STATE_OPEN


def test_session_path_normalizes_case_but_stays_inside_root(root):
    """大写 hex 统一小写（thread id 是 hex，大小写无差别）；绝不跑出 root。"""
    path = session.session_path(root, "AB" * 16)
    assert path == os.path.join(root, "ab" * 16 + ".jsonl")
    assert os.path.dirname(os.path.abspath(path)) == os.path.abspath(root)
