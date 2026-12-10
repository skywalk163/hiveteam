# -*- coding: utf-8 -*-
"""T-0747 崩溃恢复：真的杀进程再重启，不是「模拟」重启。

跑法：python -m pytest -q tests/test_comms_recovery.py

为什么必须真起子进程：同进程里「重建一个 Agent 对象」只验证了「内存对象可重建」，
验证不了「进程死掉后盘上留下什么」。这里用 subprocess + os._exit(1) 硬杀，
不给 atexit / finally / 缓冲刷盘任何机会——这才是卡面说的「中途杀掉进程」。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 子进程里跑的脚本：按 phase 执行一段，共用同一份文件 relay。
WORKER = textwrap.dedent(r'''
    import json, os, sys
    ROOT = sys.argv[1]; PHASE = sys.argv[2]
    RELAY_FILE = os.path.join(ROOT, "relay.jsonl")
    SK_A = "11" * 32; SK_B = "22" * 32

    from comms import envelope as env, events, keys, session
    from comms.conversation import Agent

    PK_A = keys.pubkey_from_secret(SK_A)
    PK_B = keys.pubkey_from_secret(SK_B)

    class FileRelay:
        """跨进程共享的 relay：publish 追加一行，query 读全部。"""
        def publish(self, evt):
            assert events.verify_event(evt)
            with open(RELAY_FILE, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        def query(self, filters):
            if not os.path.exists(RELAY_FILE):
                return []
            out = []
            for line in open(RELAY_FILE, encoding="utf-8"):
                if not line.strip():
                    continue
                e = json.loads(line)
                for flt in filters:
                    if "kinds" in flt and int(e["kind"]) not in flt["kinds"]:
                        continue
                    if "#p" in flt and not set(events.tag_values(e, "p")) & set(flt["#p"]):
                        continue
                    out.append(e); break
            return out

    relay = FileRelay()

    if PHASE == "a-send":
        a = Agent(relay, SK_A, os.path.join(ROOT, "a"))
        d = a.delegate(PK_B, {"text": "跑一次长回归", "task": "T-0747"}, subject="长任务")
        print(json.dumps({"thread": d.thread, "event_id": d.event_id}))

    elif PHASE == "b-crash":
        b = Agent(relay, SK_B, os.path.join(ROOT, "b"))
        got = b.pull()
        assert got and got[0].type == "delegate"
        b.report(got[0].thread, {"pct": 35, "text": "跑到一半"})
        print("about-to-crash", flush=True)
        os._exit(1)          # 硬杀：不给任何清理机会

    elif PHASE == "b-resume":
        b = Agent(relay, SK_B, os.path.join(ROOT, "b"))
        pend = b.resume()
        assert pend, "重启后应该有待办"
        assert pend[0]["pending"][0]["direction"] == "owed"
        sess = b.history(pend[0]["thread"])
        assert sess.progress_pct() == 35, "进度必须从盘上恢复"
        r = b.deliver(pend[0]["thread"], {"status": "ok", "text": "跑完了"})
        print(json.dumps({"resumed_pct": sess.progress_pct(),
                          "result_id": r.event_id}))

    elif PHASE == "a-finish":
        a = Agent(relay, SK_A, os.path.join(ROOT, "a"))
        got = a.pull()
        res = [g for g in got if g.type == "result"]
        assert res, "A 应该收到 result"
        assert events.verify_event(res[0].raw), "A 必须能验签确认真是 B"
        assert res[0].sender == PK_B
        sess = a.history(res[0].thread)
        print(json.dumps({"state": sess.state, "pct": sess.progress_pct(),
                          "count": len(sess.messages)}))
''')


@pytest.fixture()
def workdir(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    script = tmp_path / "worker.py"
    script.write_text(WORKER, encoding="utf-8")
    return d, script


def _run(script, workdir, phase, *, expect_rc=0):
    env = dict(os.environ, PYTHONPATH=REPO)
    proc = subprocess.run(
        [sys.executable, str(script), str(workdir), phase],
        capture_output=True, text=True, env=env, timeout=180)
    assert proc.returncode == expect_rc, (
        "phase=%s rc=%d\nstdout=%s\nstderr=%s"
        % (phase, proc.returncode, proc.stdout, proc.stderr))
    return proc.stdout.strip()


def test_session_recovers_after_a_hard_process_kill(workdir):
    """卡面判据：中途杀掉进程再重启，未完成会话能恢复继续。"""
    d, script = workdir

    sent = json.loads(_run(script, d, "a-send"))
    thread = sent["thread"]

    # B 收到 delegate、写了一条 progress，然后 os._exit(1) 硬杀
    killed = _run(script, d, "b-crash", expect_rc=1)
    assert "about-to-crash" in killed

    # 全新进程：从盘上恢复出 owed 待办 + 35% 进度，接着把活干完
    resumed = json.loads(_run(script, d, "b-resume"))
    assert resumed["resumed_pct"] == 35

    # 又一个全新进程：A 收到 result 并验签通过
    final = json.loads(_run(script, d, "a-finish"))
    assert final["state"] == "done"
    assert final["pct"] == 35
    assert final["count"] == 3        # delegate + progress + result


def test_hard_kill_does_not_corrupt_the_session_file(workdir):
    """硬杀之后盘上不能有半行 JSON —— 否则整条 thread 恢复不了。"""
    d, script = workdir
    _run(script, d, "a-send")
    _run(script, d, "b-crash", expect_rc=1)

    files = [p for p in os.listdir(d / "b") if p.endswith(".jsonl")]
    assert len(files) == 1
    path = d / "b" / files[0]
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln]
    assert lines, "至少 delegate + progress 两行"
    for ln in lines:
        row = json.loads(ln)               # 任何半行都会在这里炸
        assert row["schema"] == "hiveteam.session/v1"
        assert "event" in row


def test_resume_reports_progress_so_the_next_run_knows_where_it_stopped(workdir):
    """光知道「我欠一条 result」不够，还要知道欠的是哪一段。"""
    d, script = workdir
    sent = json.loads(_run(script, d, "a-send"))
    _run(script, d, "b-crash", expect_rc=1)

    env = dict(os.environ, PYTHONPATH=REPO)
    probe = textwrap.dedent(r'''
        import json, os, sys
        ROOT = sys.argv[1]
        from comms import keys, session
        store = session.SessionStore(os.path.join(ROOT, "b"),
                                     role=keys.pubkey_from_secret("22" * 32))
        pend = store.resume()
        sess = store.load(pend[0]["thread"])
        print(json.dumps({"pct": sess.progress_pct(),
                          "last_text": sess.latest_progress().body.get("text", ""),
                          "owed": pend[0]["pending"][0]["event_id"]}))
    ''')
    script2 = d / "probe.py"
    script2.write_text(probe, encoding="utf-8")
    proc = subprocess.run([sys.executable, str(script2), str(d)],
                          capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout.strip())
    assert got["pct"] == 35
    assert got["last_text"] == "跑到一半"
    assert got["owed"] == sent["event_id"]
