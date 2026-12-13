# -*- coding: utf-8 -*-
"""T-0822 验收（运行时部分）。

验收口径：
1. 两个真实技能都能被运行时在干净 fixture 上跑起来（或至少通过 manifest 校验）；
2. 失败一律"就地停"，六类原因各给下一步，不静默重试；
3. 证据包可复核，篡改产物必须被抓到；
4. 证据包里不出现环境密钥。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))

import skill_runner as sr  # noqa: E402

SKILLS = ROOT / "skills"


def _fake_skill(tmp_path, verify, *, tools=("python3",), outputs=None, inputs=None,
                name="fake-skill"):
    d = tmp_path / name
    d.mkdir()
    manifest = {
        "id": name, "version": "1.0.0", "capabilities": ["test"],
        "inputs": inputs or {"type": "object", "properties": {}},
        "outputs": outputs or {"type": "object",
                               "properties": {"ok": {"type": "boolean"}},
                               "required": ["ok"]},
        "required_tools": list(tools),
        "safety": {"network": False, "mutates": False, "executes": True,
                   "human_review": True},
        "owner": "test", "files_sha256": {},
        "evidence": {"docs": [], "verify": list(verify)},
    }
    (d / "skill.json").write_text(json.dumps(manifest), encoding="utf-8")
    return d


def test_real_manifests_pass_selftest(capsys):
    for name in ("contract-event-check", "dashboard-release-check"):
        assert sr.main(["--skill", str(SKILLS / name), "--selftest"]) == 0
        assert "OK" in capsys.readouterr().out


def test_real_skill_runs_end_to_end(tmp_path):
    """真跑一个技能：contract-event-check 的两条 verify 命令都要真执行。"""
    out = tmp_path / "run"
    code = sr.main(["--skill", str(SKILLS / "contract-event-check"),
                    "--inputs", '{"task_id": "T-0822"}', "--out", str(out)])
    assert code == 0
    pack = json.loads((out / "evidence.json").read_text(encoding="utf-8"))
    assert len(pack["steps"]) == 2
    assert all(s["exit_code"] == 0 for s in pack["steps"])
    assert pack["output"]["ok"] is True
    assert pack["idem"].startswith("skill.used:contract-event-check:")
    assert pack["sig_mode"] == "dry-run"
    assert sr.verify_evidence(pack) == []


def test_generic_execution_and_evidence_written(tmp_path):
    d = _fake_skill(tmp_path, ['python3 -c "print(42)"'])
    pack = sr.run_skill(d, {})
    assert pack["steps"][0]["stdout_tail"].strip() == "42"
    assert sr.verify_evidence(pack) == []


def test_denied_tool_fails_closed_before_running(tmp_path):
    """required_tools 之外的命令：连跑都不跑。"""
    d = _fake_skill(tmp_path, ['python3 -c "print(1)" && curl http://x'])
    with pytest.raises(sr.SkillFailure) as ei:
        sr.run_skill(d, {})
    assert ei.value.kind == "tool_denied"
    assert "curl" in ei.value.detail
    assert ei.value.next_step()


def test_network_tool_in_manifest_rejected(tmp_path):
    d = _fake_skill(tmp_path, ['python3 -c "print(1)"'], tools=("python3", "wget"))
    with pytest.raises(sr.SkillFailure) as ei:
        sr.run_skill(d, {})
    assert ei.value.kind == "tool_denied"
    assert "wget" in ei.value.detail


def test_input_invalid_stops_before_execution(tmp_path):
    d = _fake_skill(tmp_path, ['python3 -c "print(1)"'],
                    inputs={"type": "object",
                            "properties": {"task_id": {"type": "string"}},
                            "required": ["task_id"]})
    with pytest.raises(sr.SkillFailure) as ei:
        sr.run_skill(d, {})
    assert ei.value.kind == "input_invalid"
    assert "task_id" in ei.value.detail


def test_tool_failed_carries_command_and_exit(tmp_path):
    d = _fake_skill(tmp_path, ['python3 -c "import sys; sys.exit(3)"'])
    with pytest.raises(sr.SkillFailure) as ei:
        sr.run_skill(d, {})
    assert ei.value.kind == "tool_failed"
    assert "退出 3" in ei.value.detail


def test_output_invalid_when_schema_unsatisfied(tmp_path):
    d = _fake_skill(tmp_path, ['python3 -c "print(1)"'],
                    outputs={"type": "object", "properties": {"verdict": {"type": "string"}},
                             "required": ["verdict"]})
    with pytest.raises(sr.SkillFailure) as ei:
        sr.run_skill(d, {})
    assert ei.value.kind == "output_invalid"
    assert "verdict" in ei.value.detail


def test_timeout_is_classified(tmp_path):
    d = _fake_skill(tmp_path, ['python3 -c "import time; time.sleep(5)"'])
    with pytest.raises(sr.SkillFailure) as ei:
        sr.run_skill(d, {}, timeout=0.5)
    assert ei.value.kind == "timeout"


def test_evidence_tamper_detected(tmp_path):
    art = tmp_path / "artifact.txt"
    art.write_text("original", encoding="utf-8")
    d = _fake_skill(tmp_path, ['python3 -c "print(1)"'])
    pack = sr.run_skill(d, {}, artifact_paths=[art])
    assert sr.verify_evidence(pack) == []
    art.write_text("tampered", encoding="utf-8")
    errs = sr.verify_evidence(pack)
    assert errs and "产物哈希不符" in errs[0]
    art.unlink()
    assert any("不见了" in e for e in sr.verify_evidence(pack))


def test_no_secrets_in_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_TOKEN", "sup3r-s3cret-token")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "also-secret")
    d = _fake_skill(tmp_path, ['python3 -c "print(1)"'])
    blob = json.dumps(sr.run_skill(d, {}), ensure_ascii=False)
    assert "sup3r-s3cret-token" not in blob
    assert "also-secret" not in blob
    assert "environ" not in blob


def test_cli_reports_kind_and_next_step(tmp_path, capsys):
    d = _fake_skill(tmp_path, ['python3 -c "import sys; sys.exit(4)"'])
    assert sr.main(["--skill", str(d)]) == 1
    err = capsys.readouterr().err
    assert "FAIL tool_failed" in err
    assert "下一步：" in err


def test_skill_used_event_is_explicitly_not_relayed(tmp_path):
    """不假装已投影：v0 没有这个分型，事件体必须自带 relay=false 和阻塞原因。"""
    d = _fake_skill(tmp_path, ['python3 -c "print(1)"'])
    ev = sr.to_skill_used_event(sr.run_skill(d, {}), room="r1", card="T-0822")
    assert ev["kind"] == 45003                      # 不新增 kind
    assert ev["content"]["event"] == "skill.used"
    assert ev["relay"] is False
    assert "契约" in ev["relay_blocker"]
    assert ev["content"]["sig_mode"] == "dry-run"
