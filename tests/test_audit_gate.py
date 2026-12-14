"""`scripts/audit_gate.py` 的用例：把「判据的牙」和「判据的软肋」都钉成测试。

要点：
  * 前六类攻击必须命中（否则说明门禁能被真事故放过）；
  * 第七类（调宽 --max-age）必须**打不中**，并且输出里带 note 留痕——
    这是判据的固有限度，不是 bug，所以测试要求它「诚实承认」；
  * 报告必须自标 `simulated-external` + `independent: False`，不许冒充第三方。
"""

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import audit_gate  # noqa: E402

REAL = os.path.join(ROOT, "tests", "fixtures", "gate_samples_ok.jsonl")


def test_six_attacks_hit_and_seventh_is_known_limit():
    report = audit_gate.audit(REAL)
    by = {c["attack"][0]: c for c in report["cases"]}
    for key in ("A", "B", "C", "D", "E", "F", "H"):
        assert by[key]["hit"] is True, by[key]
    g = by["G"]
    assert g["hit"] is None, "G 类是已知软肋，不该计为命中"
    assert g["note"], "调宽阈值必须在输出里留痕（note）"
    assert report["hit"] == 7 and report["checked"] == 7


def test_report_does_not_claim_independence():
    report = audit_gate.audit(REAL)
    assert report["mode"] == "simulated-external"
    assert report["independent"] is False


def test_baseline_must_be_green_before_attacking():
    """基线要是红的，后面的红就没有信息量——审计必须能看出来。"""
    report = audit_gate.audit(REAL)
    a = report["cases"][0]
    assert a["verdict"] in ("ok", "warn")
    assert a["got_exit"] == 0


def test_short_real_input_refuses(tmp_path):
    tiny = tmp_path / "tiny.jsonl"
    tiny.write_text('{"ts":"2026-12-14T00:00:00+00:00","data_age_s":60}\n', encoding="utf-8")
    try:
        audit_gate.audit(str(tiny))
    except ValueError as exc:
        assert "不足 12 条" in str(exc)
    else:
        raise AssertionError("样本不足时应当拒绝审计，而不是给一份假报告")


def test_cli_reports_json(tmp_path, capsys):
    rc = audit_gate.main(["--real", REAL, "--json"])
    out = capsys.readouterr().out
    payload = json.loads(out[out.index("{"):])
    assert rc == 0
    assert payload["hit"] == 7