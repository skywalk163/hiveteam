"""T-0871 验收：24h 门禁取样器 + 新鲜度断/恢复演练。

全部离线：采样文件是 tests/fixtures 下的两行 JSONL，演练只在临时副本上改时间戳。
    python -m pytest -q tests/test_windows_gate.py

覆盖点：
  * max 语义（末尾补一条 ok 不许把 red 洗白）
  * 样本不足 / 坏行 → 退 2（样本不够不许判 ok）
  * 演练三段顺序：critical → ok → critical，任一段不对就不给 pass
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import drill_freshness as drill  # noqa: E402
import windows_gate as gate  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
OK_SAMPLES = str(FIX / "gate_samples_ok.jsonl")
RED_SAMPLES = str(FIX / "gate_samples_red.jsonl")
FRESH = str(FIX / "status_fresh.json")


def run(capsys, fn, *argv):
    code = fn.main(list(argv))
    out = capsys.readouterr().out.strip()
    return code, (json.loads(out) if out else None)


def test_ok_samples_pass(capsys):
    code, payload = run(capsys, gate, "--samples", OK_SAMPLES, "--max-age", "600", "--json")
    assert code == 0
    assert payload["verdict"] in ("ok", "warn")
    assert payload["max"] == 540
    assert payload["rounds"] == 24
    assert payload["span_hours"] == 23.0


def test_red_samples_fail_and_not_whitened(capsys):
    code, payload = run(capsys, gate, "--samples", RED_SAMPLES, "--max-age", "600", "--json")
    assert code == 1
    assert payload["max"] == 7200
    # 最后一条是 120s（刚写的），但 max 仍是 7200 —— 不许被末尾洗白
    assert payload["rounds"] == 25
    assert payload["over_max"] == 1


def test_min_rounds_gate(capsys, tmp_path):
    tiny = tmp_path / "tiny.jsonl"
    tiny.write_text('{"ts":"2026-12-14T00:00:00+00:00","data_age_s":100}\n', encoding="utf-8")
    code, payload = run(capsys, gate, "--samples", str(tiny), "--min-rounds", "12", "--json")
    assert code == 2
    assert payload["rounds"] == 1


def test_bad_lines_gate(capsys, tmp_path):
    bad = tmp_path / "bad.jsonl"
    # 第一行 ts 解析不出来、第二行不是 JSON —— 两行都算坏行（缺 ts 也算，见 T-0879 第三方审计）
    bad.write_text('{"ts":"x","data_age_s":120}\nnot-json\n', encoding="utf-8")
    code, payload = run(capsys, gate, "--samples", str(bad), "--json")
    assert code == 2
    assert payload["bad_lines"] == 2


def test_missing_ts_is_not_green(capsys, tmp_path):
    """T-0879 第三方（trae-win）报的绕过点：15 行全绿但全省略 ts，第一版判 ok。

    没有时间戳 → 无窗口、无相位、avg_gap 不算 → 判据放弃一半检查。现在缺 ts 记坏行、退 2。
    """
    f = tmp_path / "nots.jsonl"
    f.write_text("\n".join('{"data_age_s":30}' for _ in range(15)) + "\n", encoding="utf-8")
    code, payload = run(capsys, gate, "--samples", str(f), "--json")
    assert code == 2
    assert payload["bad_lines"] == 15
    assert payload["rounds"] == 0
    assert payload["verdict"] == "bad-input"


def test_missing_file(capsys):
    code, payload = run(capsys, gate, "--samples", str(FIX / "nope.jsonl"), "--json")
    assert code == 2
    assert "error" in payload


def test_drill_three_stages(capsys):
    code, payload = run(capsys, drill, "--status-file", FRESH, "--json")
    assert code == 0, payload
    assert payload == {"stage1": "critical", "stage2": "ok", "stage3": "critical", "pass": True}


def test_drill_missing_status_file(capsys):
    code, payload = run(capsys, drill, "--status-file", str(FIX / "nope.json"), "--json")
    assert code == 1
    assert payload["pass"] is False


def test_drill_does_not_touch_source(capsys):
    before = Path(FRESH).read_bytes()
    run(capsys, drill, "--status-file", FRESH, "--json")
    after = Path(FRESH).read_bytes()
    assert before == after


def test_window_hours_drops_old_spike(capsys, tmp_path):
    """24h 窗口：昨天的尖刺不该把今天永远判红（T-0874）。"""
    f = tmp_path / "mixed.jsonl"
    lines = ['{"ts":"2026-12-12T10:00:00+00:00","data_age_s":7200}']
    lines += ['{"ts":"2026-12-14T%02d:%02d:00+00:00","data_age_s":120}' % (h, m)
              for h in (8, 9) for m in range(0, 60, 5)]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")

    code, payload = run(capsys, gate, "--samples", str(f), "--window-hours", "24", "--min-rounds", "12", "--json")
    assert payload["rows_total"] == 25
    assert payload["rounds"] == 24
    assert payload["max"] == 120
    assert code == 0

    # 不过滤窗口时，那条 7200 仍然算数（默认行为没变）
    code_all, payload_all = run(capsys, gate, "--samples", str(f), "--json")
    assert payload_all["max"] == 7200
    assert code_all == 1


def test_stalled_sampler_is_not_green(capsys, tmp_path):
    """采样器停摆：样本都好看，但全都过期，必须退 2（不许判绿）。"""
    f = tmp_path / "old.jsonl"
    f.write_text("\n".join('{"ts":"2020-01-01T00:%02d:00+00:00","data_age_s":60}' % m for m in range(15)) + "\n",
                 encoding="utf-8")
    code, payload = run(capsys, gate, "--samples", str(f), "--max-sample-gap", "180", "--json")
    assert code == 2
    assert payload["verdict"] == "stalled"
    assert payload["sample_gap_s"] > 180


def test_faked_timestamps_are_not_green(capsys, tmp_path):
    """T-0879 审计绕过点：20 行全绿、时间戳全塞同一分钟（span=0），旧版判绿。

    新版要求样本平均间隔不小于采样周期的量级，一坨挤在一起 = 采样文件被伪造/拼接。
    """
    f = tmp_path / "faked.jsonl"
    f.write_text("\n".join('{"ts":"2026-12-14T12:00:00+00:00","data_age_s":30}' for _ in range(20)) + "\n",
                 encoding="utf-8")
    code, payload = run(capsys, gate, "--samples", str(f), "--json")
    assert code == 2
    assert payload["verdict"] == "bad-timing"
    assert payload["avg_gap_s"] == 0.0


def test_real_60s_cadence_still_green(capsys, tmp_path):
    """正常 60s 采样不能因为这条新判据被误判。"""
    f = tmp_path / "ok60.jsonl"
    f.write_text("\n".join('{"ts":"2026-12-14T12:%02d:00+00:00","data_age_s":30}' % m for m in range(15)) + "\n",
                 encoding="utf-8")
    code, payload = run(capsys, gate, "--samples", str(f), "--json")
    assert payload["avg_gap_s"] == 60.0
    assert code == 0
