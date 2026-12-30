# -*- coding: utf-8 -*-
"""T-1561 验收：business_audit_prune.py --archive <path>。

覆盖：默认 dry-run 不写归档也不裁剪；--apply 先把待删条目写归档 JSONL（含
archived_at）再裁剪；归档写失败 exit 非零且原审计文件不变；保持 --now 与既有语义。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "business_audit_prune.py"
NOW = "2026-12-30T10:00:00+08:00"


def _rows():
    return [
        {"at": "2026-12-10T10:00:00+08:00", "jti": "old1", "series": "fde-v06", "ok": True},
        {"at": "2026-12-11T10:00:00+08:00", "jti": "old2", "series": "fde-v06", "ok": False},
        {"at": "2026-12-29T10:00:00+08:00", "jti": "new1", "series": "fde-v06", "ok": True},
    ]


def _write_audit(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                    encoding="utf-8")


def _read_jsonl(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=30)


def test_dry_run_does_not_write_archive_or_prune(tmp_path):
    audit = tmp_path / "audit.jsonl"
    archive = tmp_path / "archive.jsonl"
    _write_audit(audit, _rows())
    r = _run("--audit", str(audit), "--days", "7", "--now", NOW,
             "--archive", str(archive), "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["dry_run"] is True and out["delete"] == 2 and out["keep"] == 1
    assert out["archived"] == 0
    assert not archive.exists()
    assert len(_read_jsonl(audit)) == 3


def test_apply_archives_before_prune(tmp_path):
    audit = tmp_path / "audit.jsonl"
    archive = tmp_path / "archive.jsonl"
    _write_audit(audit, _rows())
    r = _run("--audit", str(audit), "--days", "7", "--now", NOW,
             "--archive", str(archive), "--apply", "--json")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["dry_run"] is False and out["delete"] == 2 and out["archived"] == 2
    archived = _read_jsonl(archive)
    assert [x["jti"] for x in archived] == ["old1", "old2"]
    assert all(x.get("archived_at") for x in archived)
    assert [x["jti"] for x in _read_jsonl(audit)] == ["new1"]


def test_archive_write_failure_does_not_prune(tmp_path):
    audit = tmp_path / "audit.jsonl"
    # 归档路径指向一个已存在目录，导致写入失败
    archive = tmp_path / "dir_as_archive"
    archive.mkdir()
    _write_audit(audit, _rows())
    before = audit.read_text(encoding="utf-8")
    r = _run("--audit", str(audit), "--days", "7", "--now", NOW,
             "--archive", str(archive), "--apply", "--json")
    assert r.returncode != 0
    assert json.loads(r.stdout)["error"] == "archive_write_failed"
    assert audit.read_text(encoding="utf-8") == before
