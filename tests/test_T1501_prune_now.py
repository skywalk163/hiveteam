# -*- coding: utf-8 -*-
"""T-1501 验收：business_audit_prune.py CLI --now ISO8601 + 判据相对日期。"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "business_audit_prune.py"


def _run_prune(*args, env_map=None):
    env = dict(os.environ)
    if env_map:
        env.update(env_map)
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60, env=env)


def _write_lines(path: Path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def test_cli_now_boundary_equal_delete_and_plus_one_second_keep(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _write_lines(audit, [
        # cutoff = 2026-12-29T00:00:00+08:00 - 7d = 2026-12-22T00:00:00+08:00
        {"at": "2026-12-22T00:00:00+08:00", "jti": "edge-eq", "series": "a", "ok": True},
        {"at": "2026-12-22T00:00:01+08:00", "jti": "edge-plus1s", "series": "a", "ok": True},
        {"at": "2026-12-21T23:59:59+08:00", "jti": "before", "series": "a", "ok": True},
    ])
    p = _run_prune("--audit", str(audit), "--days", "7",
                   "--now", "2026-12-29T00:00:00+08:00", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["total"] == 3 and out["delete"] == 2 and out["keep"] == 1 and out["skipped"] == 0
    assert out["dry_run"] is True

    # --apply 同样按 --now 判定
    p2 = _run_prune("--audit", str(audit), "--days", "7",
                    "--now", "2026-12-29T00:00:00+08:00", "--apply", "--json")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    remaining = [json.loads(x)["jti"] for x in audit.read_text(encoding="utf-8").splitlines()
                 if x.strip()]
    assert remaining == ["edge-plus1s"]


def test_cli_default_now_is_current_time(tmp_path):
    audit = tmp_path / "audit.jsonl"
    now = datetime.datetime.now().astimezone()
    recent = (now - datetime.timedelta(hours=1)).isoformat(timespec="seconds")
    stale = (now - datetime.timedelta(days=40)).isoformat(timespec="seconds")
    _write_lines(audit, [
        {"at": recent, "jti": "recent", "series": "a", "ok": True},
        {"at": stale, "jti": "stale", "series": "a", "ok": True},
    ])
    p = _run_prune("--audit", str(audit), "--days", "7", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["keep"] == 1 and out["delete"] == 1 and out["skipped"] == 0

    # 同一个文件换一个足够早的 --now，两条都保留 → 说明 --now 确实生效
    p2 = _run_prune("--audit", str(audit), "--days", "7",
                    "--now", "2020-01-01T00:00:00+08:00", "--json")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    out2 = json.loads(p2.stdout)
    assert out2["keep"] == 2 and out2["delete"] == 0


def test_cli_invalid_now_exit_2(tmp_path):
    audit = tmp_path / "audit.jsonl"
    _write_lines(audit, [{"at": "2026-12-25T00:00:00+08:00", "jti": "x"}])
    for bad in ("not-a-date", "2026-13-40", "", "  "):
        p = _run_prune("--audit", str(audit), "--days", "7", "--now", bad, "--json")
        assert p.returncode == 2, (bad, p.stdout, p.stderr)
        assert json.loads(p.stdout)["error"] == "bad_now"

    # 非法 --now 时不应修改文件
    p_apply = _run_prune("--audit", str(audit), "--days", "1",
                         "--now", "garbage", "--apply", "--json")
    assert p_apply.returncode == 2
    assert "x" in audit.read_text(encoding="utf-8")