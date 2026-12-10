# -*- coding: utf-8 -*-
"""T-0763：声誉可复算 + 证据可点。

判据（卡面）：
  * `rep_replay` 与 `reputation.py build` 同一输入下逐字段一致；
  * 删掉一条 landed 行 → 分数下降，明细里能看到缺哪张卡；
  * 公开 JSON 里 grep 不到 `/home/`、`192.168`、机器账户名；
  * 卡详情 `evidence_summary` 带 commit / 文件数 / verify 码 / 审计 verdict。
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "bridge"))

import rep_replay  # noqa: E402
import reputation as rep  # noqa: E402

REPLAY_CLI = ROOT / "scripts" / "rep_replay.py"
REP_CLI = ROOT / "scripts" / "reputation.py"
MACHINE = "doubao-win"


def row(task, commit, agent="doubao-win", action="auto-land", at="2026-12-10T20:00:00+0800",
        domain="docs"):
    return {"type": "card.landed", "task": task, "agent": agent, "commit": commit,
            "at": at, "action": action,
            "snapshot": {"card": {"id": task, "domain": domain, "paths": [domain + "/"]}}}


ROWS = [
    row("T-0801", "a" * 40),
    row("T-0802", "b" * 40),
    row("T-0803", "c" * 40, action="revert"),
]


def write_jsonl(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")
    return path


def run_cli(script, args):
    proc = subprocess.run([sys.executable, str(script)] + args, capture_output=True, text=True)
    return proc


def test_replay_matches_build_cli(tmp_path):
    audit = write_jsonl(tmp_path / "audit.jsonl", ROWS)
    build = run_cli(REP_CLI, ["--audit", str(audit), "--json", "build",
                              "--out", str(tmp_path / "rep.json")])
    assert build.returncode == 0, build.stderr
    replay = run_cli(REPLAY_CLI, ["--audit", str(audit), "--json"])
    assert replay.returncode == 0, replay.stderr
    a = json.loads(build.stdout)
    b = json.loads(replay.stdout)

    # 时间戳字段（生成时刻）除外，其余必须逐字段一致
    def strip_clock(payload):
        payload.pop("generated_at", None)
        for record in (payload.get("agents") or {}).values():
            record.pop("updated_at", None)
        return payload

    assert strip_clock(a) == strip_clock(b)


def test_score_drops_when_a_landed_row_is_removed(tmp_path):
    clean = [ROWS[0], ROWS[1]]  # 2 次干净交付，不含 revert
    full = write_jsonl(tmp_path / "full.jsonl", clean)
    _payload, detail, _gaps, _v = rep_replay.replay(full, None, now=1000)
    full_score = list(detail.values())[0]["score"]

    shorter = write_jsonl(tmp_path / "short.jsonl", clean[:1])
    _payload2, detail2, _gaps2, _v2 = rep_replay.replay(shorter, None, now=1000)
    short_score = list(detail2.values())[0]["score"]
    assert short_score < full_score
    tasks = [r["task"] for r in list(detail2.values())[0]["rows"]]
    assert "T-0802" not in tasks


def test_details_keyed_by_ref_and_redacted(tmp_path):
    audit = write_jsonl(tmp_path / "audit.jsonl", ROWS)
    _payload, detail, gaps, _v = rep_replay.replay(audit, None, now=1000)
    text = json.dumps(detail, ensure_ascii=False)
    assert MACHINE not in text
    assert "/home/" not in text and "192.168" not in text
    for ref in detail:
        assert ref.startswith("agent-") or ref.startswith("npub")
    assert gaps == [] or all("task" in gap for gap in gaps)


def test_missing_audit_is_reported_not_penalised(tmp_path):
    audit = write_jsonl(tmp_path / "audit.jsonl", ROWS)
    results = tmp_path / "results"
    (results / "T-0801").mkdir(parents=True)
    (results / "T-0801" / "audit.json").write_text('{"verdict": "pass", "checks": []}',
                                                   encoding="utf-8")
    payload, detail, gaps, verdicts = rep_replay.replay(audit, results, now=1000)
    assert verdicts == {"T-0801": "pass"}
    audit_field = [r.get("audit") for r in list(detail.values())[0]["rows"]]
    assert "pass" in audit_field
    assert set(g["task"] for g in gaps) == {"T-0802", "T-0803"}  # revert 行也算证据缺口


def test_score_follows_the_single_formula():
    # 公式只有一份：2 次干净 ×10 − 1 次 revert ×15 = 5
    book = rep.ReputationBook().extend(ROWS)
    _payload, detail = rep.recompute(ROWS, now=1000)
    (ref, entry), = detail.items()
    assert entry["score"] == 2 * rep.SCORE_PER_LAND - 1 * rep.SCORE_PER_REVERT
    assert entry["score"] == book.get(MACHINE).score


def test_evidence_summary_has_diffstat_and_audit(tmp_path):
    import types

    import dashboard_api as api
    import public_projection as pp

    results = tmp_path / "results"
    (results / "ht_aaaaaaaaaaaaaaaaaaaaaa").mkdir(parents=True)
    (results / "ht_aaaaaaaaaaaaaaaaaaaaaa" / "audit.json").write_text(
        '{"verdict": "warn", "checks": []}', encoding="utf-8")

    card = {"id": "T-0801", "task_ref": "ht_aaaaaaaaaaaaaaaaaaaaaa", "title": "x",
            "state": "done", "repo": "hiveteam", "priority": "P0",
            "evidence": {"commit": "a" * 40,
                         "diffstat": {"files": 3, "added": 40, "removed": 7},
                         "verify": [{"cmd": "pytest", "code": 0}]}}
    # 接线：handler 把 results/<task_ref>/audit.json 的 verdict 补进卡片
    fake_handler = types.SimpleNamespace(server=types.SimpleNamespace(results_dir=str(results)))
    api.DashboardHandler._attach_audit(fake_handler, card)
    assert card["audit_verdict"] == "warn"

    ev = pp.project_card(card, detail=True)["evidence_summary"]
    assert ev["commit"] == "a" * 40
    assert ev["files"] == 3 and ev["added"] == 40 and ev["removed"] == 7
    assert ev["audit"] == "warn"
    assert ev["verify"] == [{"cmd": "pytest", "code": 0}]

