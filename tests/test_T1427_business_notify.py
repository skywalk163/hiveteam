# -*- coding: utf-8 -*-
"""T-1427 验收：业务周报订阅 subscribe/list/run + 通知 outbox + 去重/--dry-run。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_notify as bn  # noqa: E402

SCRIPT = ROOT / "scripts" / "business_notify.py"


def _run_cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60)


def _write_task(coord: Path, tid: str, series: str, state: str,
                demo_ref: str = "", outcome: str = ""):
    folder = coord / "tasks" / "hiveteam"
    folder.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"id: {tid}", f"title: 任务 {tid}", "repo: hiveteam", "base: main",
             f"state: {state}", f"series: {series}", "owner: alice"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    if outcome:
        lines.append(f"business_outcome: {outcome}")
    lines += ["---", "", f"# {tid}", ""]
    (folder / f"{tid}.md").write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    subs = tmp_path / "subs.json"
    outbox = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("HIVE_BUSINESS_SUBSCRIPTIONS", str(subs))
    monkeypatch.setenv("HIVE_BUSINESS_OUTBOX", str(outbox))
    coord = tmp_path / "coord"
    _write_task(coord, "T-2001", "alpha", "done",
                "https://example.com/demo/a", "周报里能一眼看到可用结果")
    _write_task(coord, "T-2002", "alpha", "blocked")
    _write_task(coord, "T-2003", "beta", "done", "docs/demo.md", "另一组结果")
    return {"tmp": tmp_path, "subs": subs, "outbox": outbox, "coord": coord}


# ---------------- subscribe / list ----------------
def test_subscribe_dry_run_idempotent_and_list(env):
    p1 = _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run",
                  "--label", "周报", "--json")
    assert p1.returncode == 0, p1.stdout + p1.stderr
    rec = json.loads(p1.stdout)
    assert rec["series"] == "alpha" and rec["channel"] == "dry-run"
    assert rec["active"] is True and rec["id"].startswith("sub_")
    assert rec["target"] == "" and rec["label"] == "周报"

    p2 = _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run",
                  "--label", "周报", "--json")
    assert p2.returncode == 0
    assert json.loads(p2.stdout)["id"] == rec["id"]

    data = json.loads(env["subs"].read_text(encoding="utf-8"))
    assert data["schema"] == "hiveteam.business-subscriptions/v1"
    assert len(data["subscriptions"]) == 1
    assert data["subscriptions"][0]["id"] == rec["id"]

    pl = _run_cli("list", "--json")
    assert pl.returncode == 0
    listed = json.loads(pl.stdout)
    assert listed["schema"] == "hiveteam.business-subscriptions/v1"
    assert len(listed["subscriptions"]) == 1
    assert listed["subscriptions"][0]["id"] == rec["id"]

    # 空台账 list 不崩
    env["subs"].unlink()
    pl2 = _run_cli("list", "--json")
    assert pl2.returncode == 0
    assert json.loads(pl2.stdout) == {"schema": "hiveteam.business-subscriptions/v1", "subscriptions": []}


def test_subscribe_webhook_valid(env):
    p = _run_cli("subscribe", "--series", "alpha", "--channel", "webhook",
                 "--target", "https://hooks.example.com/hive", "--json")
    assert p.returncode == 0, p.stdout
    rec = json.loads(p.stdout)
    assert rec["channel"] == "webhook"
    assert rec["target"] == "https://hooks.example.com/hive"


@pytest.mark.parametrize("args, code", [
    (["--series", "Bad Series", "--channel", "dry-run"], "bad_series"),
    (["--series", "alpha", "--channel", "email"], "bad_channel"),
    (["--series", "alpha", "--channel", "webhook"], "target_required"),
    (["--series", "alpha", "--channel", "webhook", "--target", "ftp://x.example/hook"], "bad_target"),
    (["--series", "alpha", "--channel", "webhook", "--target", "/local/path"], "bad_target"),
    (["--series", "alpha", "--channel", "webhook", "--target", "not a url"], "bad_target"),
])
def test_subscribe_validation_rejects(env, args, code):
    p = _run_cli("subscribe", *args, "--json")
    assert p.returncode != 0
    assert json.loads(p.stdout)["error"] == code
    assert not env["subs"].exists()


# ---------------- run / outbox ----------------
def test_run_generates_outbox_and_dedupes(env):
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--json")
    _run_cli("subscribe", "--series", "alpha", "--channel", "webhook",
             "--target", "https://hooks.example.com/hive", "--json")

    p = _run_cli("run", "--week", "2026-W52", "--hive-dir", str(env["coord"]), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["schema"] == "hiveteam.business-notify-run/v1"
    assert out["week"] == "2026-W52" and out["dry_run"] is False
    assert out["written"] == 2 and out["duplicates"] == 0
    assert all(r["status"] == "written" for r in out["results"])

    rows = [json.loads(x) for x in env["outbox"].read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) == 2
    for row in rows:
        assert row["series"] == "alpha" and row["week"] == "2026-W52"
        assert row["status"] == "draft" and row["attempts"] == 0
        assert row["id"].startswith("ob_")
        assert row["subscription_id"].startswith("sub_")
        # 复用既有 report 模板：抬头+三问章节
        assert "【alpha 业务进展 · 2026-W52】" in row["markdown"]
        assert "一、正在验证什么" in row["markdown"]
        assert "已经能用什么" in row["markdown"]
        # 不写密钥/token
        assert "token" not in json.dumps(row, ensure_ascii=False).lower()

    # 同周重复 run → duplicate，不重复写
    p2 = _run_cli("run", "--week", "2026-W52", "--hive-dir", str(env["coord"]), "--json")
    assert p2.returncode == 0
    out2 = json.loads(p2.stdout)
    assert out2["written"] == 0 and out2["duplicates"] == 2
    assert all(r["status"] == "duplicate" for r in out2["results"])
    lines = [x for x in env["outbox"].read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 2


def test_run_dry_run_does_not_write(env):
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--json")
    p = _run_cli("run", "--week", "2026-W01", "--hive-dir", str(env["coord"]),
                 "--dry-run", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    out = json.loads(p.stdout)
    assert out["dry_run"] is True
    assert out["written"] == 0
    assert out["results"][0]["status"] == "dry_run"
    assert len(out["previews"]) == 1
    assert out["previews"][0]["markdown"].startswith("【alpha 业务进展 · 2026-W01】")
    assert not env["outbox"].exists()

    # 真 run 才落盘
    p2 = _run_cli("run", "--week", "2026-W01", "--hive-dir", str(env["coord"]), "--json")
    assert json.loads(p2.stdout)["written"] == 1
    assert env["outbox"].exists()


def test_run_series_filter_inactive_and_validation(env):
    _run_cli("subscribe", "--series", "alpha", "--channel", "dry-run", "--json")
    _run_cli("subscribe", "--series", "beta", "--channel", "dry-run", "--json")

    # 只跑指定 series
    p = _run_cli("run", "--week", "2026-W02", "--series", "alpha",
                 "--hive-dir", str(env["coord"]), "--json")
    assert p.returncode == 0
    out = json.loads(p.stdout)
    assert out["written"] == 1
    assert [r["series"] for r in out["results"]] == ["alpha"]

    # 把 beta 订阅置为 inactive
    data = json.loads(env["subs"].read_text(encoding="utf-8"))
    for s in data["subscriptions"]:
        if s["series"] == "beta":
            s["active"] = False
    env["subs"].write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p2 = _run_cli("run", "--week", "2026-W03", "--hive-dir", str(env["coord"]), "--json")
    assert p2.returncode == 0
    out2 = json.loads(p2.stdout)
    statuses = {r["series"]: r["status"] for r in out2["results"]}
    assert statuses["beta"] == "inactive"
    assert out2["written"] == 1

    # 非法 week / series
    bad_week = _run_cli("run", "--week", "2026-52", "--hive-dir", str(env["coord"]), "--json")
    assert bad_week.returncode != 0
    assert json.loads(bad_week.stdout)["error"] == "bad_week"
    bad_series = _run_cli("run", "--week", "2026-W04", "--series", "Bad!", "--json")
    assert bad_series.returncode != 0
    assert json.loads(bad_series.stdout)["error"] == "bad_series"


def test_run_empty_subscriptions_no_crash(env):
    p = _run_cli("run", "--week", "2026-W05", "--hive-dir", str(env["coord"]), "--json")
    assert p.returncode == 0
    out = json.loads(p.stdout)
    assert out["results"] == [] and out["written"] == 0 and out["duplicates"] == 0
    assert not env["outbox"].exists()


def test_python_api_env_paths(env):
    rec = bn.subscribe("alpha", "dry-run", label="api")
    assert rec["id"].startswith("sub_")
    assert env["subs"].is_file()
    out = bn.run_week("2026-W10", hive_dir=str(env["coord"]))
    assert out["written"] == 1
    rows = bn.read_outbox()
    assert len(rows) == 1 and rows[0]["status"] == "draft"
