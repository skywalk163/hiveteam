#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`scripts/sample_freshness.py` 的用例。

要钉住的三件事：
  1. 好快照落出来的 age 与 `healthcheck.py` 同口径（否则「采样说 60s、验收说 600s」）；
  2. 坏输入写一行 999999 的崩坏行，**不许留空/不许跳过**（跳过等于让门禁看不见事故）；
  3. `--keep` 真截断、重复采样是 append 不是覆盖。
"""

import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import healthcheck  # noqa: E402
import sample_freshness as sf  # noqa: E402

FRESH = os.path.join(ROOT, "tests", "fixtures", "status_fresh.json")


def rows(path):
    with open(path, "r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_ok_sample_matches_healthcheck(tmp_path):
    out = tmp_path / "s.jsonl"
    rc = sf.main(["--status-file", FRESH, "--samples", str(out),
                  "--now", "2026-12-14T00:05:00+00:00", "--json"])
    assert rc == 0
    row = rows(str(out))[0]
    assert row["level"] == "ok"
    assert row["source"] == "generated_at"
    # 与 healthcheck 的口径对照：同一时刻、同一文件，age 必须一致
    gen, _ = healthcheck.load_status(FRESH)
    now = healthcheck.parse_ts("2026-12-14T00:05:00+00:00")
    assert row["data_age_s"] == round(healthcheck.age_from_status(now, FRESH, gen), 1)


def test_missing_file_writes_broken_row(tmp_path):
    out = tmp_path / "s.jsonl"
    rc = sf.main(["--status-file", str(tmp_path / "nope.json"), "--samples", str(out),
                  "--now", "2026-12-14T00:05:00+00:00"])
    assert rc == 0, "坏输入不报错退出，而是落一条崩坏行交给门禁"
    row = rows(str(out))[0]
    assert row["data_age_s"] == sf.BROKEN_AGE
    assert row["level"] == "critical"
    assert "不存在" in row["error"]


def test_bad_json_and_empty_list_are_broken(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    empty = tmp_path / "empty.json"
    empty.write_text("[]", encoding="utf-8")
    out = tmp_path / "s.jsonl"
    for f in (bad, empty):
        assert sf.main(["--status-file", str(f), "--samples", str(out),
                        "--now", "2026-12-14T00:05:00+00:00"]) == 0
    rs = rows(str(out))
    assert [r["data_age_s"] for r in rs] == [sf.BROKEN_AGE, sf.BROKEN_AGE]
    assert rs[1]["level"] == "critical"


def test_append_not_overwrite(tmp_path):
    out = tmp_path / "s.jsonl"
    for ts in ("2026-12-14T00:05:00+00:00", "2026-12-14T00:06:00+00:00"):
        sf.main(["--status-file", FRESH, "--samples", str(out), "--now", ts])
    rs = rows(str(out))
    assert len(rs) == 2
    # ts 统一归一到 UTC 落盘，便于不同时区采样直接比较
    assert rs[0]["ts"] == "2026-12-14T00:05:00+00:00"
    assert rs[0]["ts"] < rs[1]["ts"]


def test_keep_truncates_to_half(tmp_path):
    out = tmp_path / "s.jsonl"
    for i in range(8):
        sf.main(["--status-file", FRESH, "--samples", str(out), "--keep", "4",
                 "--now", "2026-12-14T00:%02d:00+00:00" % i])
    rs = rows(str(out))
    assert 2 <= len(rs) <= 4, "超过 keep 后应截到 keep 以内（实现上留最后一半）"
    assert rs[-1]["ts"] == "2026-12-14T00:07:00+00:00", "截断必须留最新的尾巴，不能留旧头"


def test_samples_feed_windows_gate(tmp_path):
    """端到端：采样器吐的 JSONL 必须能被门禁读，不许出现「格式不认」的坏行。"""
    import windows_gate
    out = tmp_path / "s.jsonl"
    for i in range(12):
        sf.main(["--status-file", FRESH, "--samples", str(out),
                 "--now", "2026-12-14T00:%02d:00+00:00" % i])
    items, bad = windows_gate.load_samples(str(out))
    assert bad == 0
    assert len(items) == 12


def test_bad_now_is_rejected(tmp_path):
    out = tmp_path / "s.jsonl"
    assert sf.main(["--status-file", FRESH, "--samples", str(out), "--now", "昨天"]) == 1
    assert not out.exists()