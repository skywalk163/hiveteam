# -*- coding: utf-8 -*-
"""T-0747 CLI 接线：命令行参数真的能拼出合法信封（离线，不联网）。

跑法：python -m pytest -q tests/test_comms_cli.py

CLI 最容易出的错是「参数拼错但没人发现」——所以这里只测参数→body 的映射
与离线子命令，不测网络路径（网络路径由 test_comms_l3 的内存 relay 覆盖）。
"""

from __future__ import annotations

import json
import os

import pytest

from comms import cli, envelope as env, keys

SK_A = "11" * 32
PK_A = keys.pubkey_from_secret(SK_A)
PK_B = "466d7fcae563e5cb09a0d1870bb580344804617879a14949cf22285f1bae3f27"


class Args:
    """最小 argparse 替身：只带 _body_from_args 会读到的字段。"""

    def __init__(self, **kw):
        self.text = ""
        self.data = ""
        self.task = ""
        self.status = ""
        self.artifact = None
        self.__dict__.update(kw)


def test_body_maps_text_task_status():
    body = cli._body_from_args(Args(text="跑测试", task="T-0747", status="ok"))
    assert body == {"text": "跑测试", "task": "T-0747", "status": "ok"}


def test_body_parses_json_data():
    body = cli._body_from_args(Args(data='{"capability": "pytest"}'))
    assert body["data"] == {"capability": "pytest"}


@pytest.mark.parametrize("bad", ["not json", "[1,2,3]", '"a string"', "42"])
def test_body_rejects_non_object_data(bad):
    with pytest.raises(SystemExit):
        cli._body_from_args(Args(data=bad))


def test_body_merges_artifact_fields_into_one_entry():
    body = cli._body_from_args(
        Args(status="ok", artifact=["kind=commit", "ref=abc123", "note=已合入"]))
    assert body["artifacts"] == [
        {"kind": "commit", "ref": "abc123", "note": "已合入"}]


def test_body_rejects_unknown_artifact_keys():
    with pytest.raises(SystemExit):
        cli._body_from_args(Args(artifact=["path=/etc/passwd"]))
    with pytest.raises(SystemExit):
        cli._body_from_args(Args(artifact=["no-equals-sign"]))


def test_body_is_empty_when_nothing_given():
    assert cli._body_from_args(Args()) == {}


def test_cli_body_builds_a_valid_envelope():
    """命令行拼出来的 body 必须能过信封校验，不是「看起来对」。"""
    body = cli._body_from_args(
        Args(text="跑一下 pytest", task="T-0747", status="ok",
             artifact=["kind=commit", "ref=abc123"]))
    root = env.build_envelope(secret=SK_A, envelope_type="delegate",
                              to=[PK_B], body={"text": body["text"],
                                               "task": body["task"]})
    th = env.parse_envelope(root).thread
    result = env.build_envelope(secret=SK_A, envelope_type="result", to=[PK_B],
                                body={"status": body["status"],
                                      "artifacts": body["artifacts"]},
                                thread=th, reply_to=root["id"])
    parsed = env.parse_envelope(result)
    assert parsed.status() == "ok"
    assert parsed.body["artifacts"][0]["ref"] == "abc123"


def test_parser_accepts_all_four_envelope_types():
    p = cli.build_parser()
    for etype in env.TYPE_ORDER:
        argv = ["send", "--type", etype, "--text", "x"]
        if etype in env.NEEDS_REPLY_TO:
            argv += ["--thread", "ab" * 16]
        else:
            argv += ["--to", PK_B]
        args = p.parse_args(argv)
        assert args.type == etype


def test_parser_rejects_unknown_envelope_type():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["send", "--type", "shout", "--text", "x"])


def test_parser_requires_thread_for_reply():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["reply", "--status", "ok"])


def test_envelope_selftest_passes_offline(capsys):
    assert cli.main(["envelope-selftest"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["types"] == ["delegate", "progress", "reply", "request", "result"]
    assert out["delegate_state"] == "done"
    assert out["progress_pct"] == 40
    assert out["restored_messages"] == 3


def test_body_maps_pct_for_progress():
    body = cli._body_from_args(Args(pct=40, text="正在跑"))
    assert body == {"pct": 40, "text": "正在跑"}


def test_body_omits_pct_when_not_given():
    assert "pct" not in cli._body_from_args(Args(text="x"))


def test_parser_accepts_progress_type():
    args = cli.build_parser().parse_args(
        ["send", "--type", "progress", "--thread", "ab" * 16, "--pct", "40"])
    assert args.type == "progress" and args.pct == 40


def test_progress_requires_thread():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["progress", "--pct", "40"])


def test_resume_reads_only_the_local_directory(tmp_path, monkeypatch, capsys):
    """resume 不联网：relay 地址故意给一个连不上的，仍然要成功。"""
    monkeypatch.setenv("HIVE_COMMS_SESSIONS", str(tmp_path))
    keyfile = tmp_path / "a.hex"
    keyfile.write_text(SK_A, encoding="utf-8")
    rc = cli.main(["resume", "--relay", "ws://127.0.0.1:1",
                   "--secret-file", str(keyfile)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["open_threads"] == 0
    assert out["resume"] == []


def test_thread_reports_missing_session_as_json_error(tmp_path, capsys):
    keyfile = tmp_path / "a.hex"
    keyfile.write_text(SK_A, encoding="utf-8")
    rc = cli.main(["thread", "--relay", "ws://127.0.0.1:1",
                   "--sessions", str(tmp_path),
                   "--secret-file", str(keyfile), "--thread", "ab" * 16])
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["error"] == "SessionError"
    assert "ab" * 16 in out["message"]


def test_selftest_still_works_after_m2(capsys):
    """M1 的自检不能被 M2 改坏。"""
    assert cli.main(["selftest"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["event_kind"] == 30078
