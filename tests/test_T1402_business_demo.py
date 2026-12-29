# -*- coding: utf-8 -*-
"""T-1402 验收：demo_ref 形状分类 + 业务视图 pending_demo 分流 + 离线检查 CLI。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_view as bv  # noqa: E402
import business_demo_check as dc  # noqa: E402


# --------------------------------------------------------------------------- #
# classify_demo_ref
# --------------------------------------------------------------------------- #
def test_classify_demo_ref_shapes():
    ok_url = bv.classify_demo_ref("https://example.com/demo/alpha")
    assert ok_url == {"kind": "url", "shape_ok": True, "reason": ""}
    assert bv.classify_demo_ref("http://example.com/x")["kind"] == "url"
    ok_path = bv.classify_demo_ref("docs/demo/index.html")
    assert ok_path == {"kind": "path", "shape_ok": True, "reason": ""}

    for bad in (r"C:\x\demo.html", "C:/x/demo.html", "../x/demo.html",
                "a/../b", "javascript:alert(1)", "data:text/html,hi",
                "https://", "//server/share", r"\\server\share\demo",
                "docs/带 空格.html", "/etc/passwd", "demo\\.html"):
        info = bv.classify_demo_ref(bad)
        assert info["kind"] == "invalid", (bad, info)
        assert info["shape_ok"] is False
        assert info["reason"], (bad, info)

    empty = bv.classify_demo_ref("")
    assert empty["kind"] == "empty" and empty["shape_ok"] is False
    assert bv.classify_demo_ref(None)["kind"] == "empty"


# --------------------------------------------------------------------------- #
# 业务视图：非法 demo_ref → pending_demo
# --------------------------------------------------------------------------- #
def _card(tid, **extra):
    card = {
        "id": tid,
        "title": "任务 " + tid,
        "state": "done",
        "owner": "doubao-mac",
        "series": "alpha",
        "updated_at": "2026-12-28T12:00:00+08:00",
    }
    card.update(extra)
    return card


def test_invalid_demo_ref_not_ready_but_pending_demo(tmp_path):
    cards = [
        _card("T-1701", business_outcome="合法 URL 结果",
              demo_ref="https://example.com/demo/alpha", result_agent="周明"),
        _card("T-1702", business_outcome="合法路径结果",
              demo_ref="docs/demo/alpha.md"),
        _card("T-1703", business_outcome="非法形状结果",
              demo_ref=r"C:\Users\skywalk\demo.html"),
        _card("T-1704", business_outcome="待补 demo 结果", demo_ref=""),
    ]
    view = bv.build_business_view(cards, tmp_path, None, series="alpha")
    ready_ids = [r["id"] for r in view["ready"]]
    assert ready_ids == ["T-1701", "T-1702"]
    assert "T-1703" not in ready_ids
    r = view["ready"][0]
    assert r["demo_status"] == {"kind": "url", "shape_ok": True}
    assert view["ready"][1]["demo_status"] == {"kind": "path", "shape_ok": True}

    pending = {p["id"]: p for p in view["pending_demo"]}
    assert set(pending) == {"T-1703", "T-1704"}
    bad = pending["T-1703"]
    assert bad["demo_ref_invalid"] is True
    assert bad["demo_status"]["shape_ok"] is False
    assert bad["demo_status"]["kind"] == "invalid"
    assert bad["status"] == "待补 demo" and bad["status_label"] == "待补 demo"
    # 空 demo_ref 的卡沿用原待补语义，不打非法标
    assert "demo_ref_invalid" not in pending["T-1704"]
    assert pending["T-1704"]["status"] == "待补 demo"
    assert view["what_ready"] == ["合法 URL 结果", "合法路径结果"]


def test_external_projection_marks_invalid_pending(tmp_path):
    cards = [_card("T-1705", business_outcome="坏链接", demo_ref="javascript:alert(1)")]
    view = bv.build_business_view(cards, tmp_path, None, series="alpha")
    ext = bv.external_projection(view)
    assert ext["ready"] == []
    p = ext["pending_demo"][0]
    assert p["demo_ref_invalid"] is True
    assert p["demo_status"]["kind"] == "invalid"


# --------------------------------------------------------------------------- #
# demo_check CLI
# --------------------------------------------------------------------------- #
def _write_task(hive: Path, tid: str, demo_ref: str):
    d = hive / "tasks" / "demo-proj"
    d.mkdir(parents=True, exist_ok=True)
    text = f"---\nid: {tid}\ntitle: 测试卡\nrepo: hiveteam\ndemo_ref: {demo_ref}\n---\n# 卡\n"
    (d / f"{tid}.md").write_text(text, encoding="utf-8")


def _run_cli(args):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "business_demo_check.py")] + args,
                          capture_output=True, text=True, encoding="utf-8", timeout=30)


def test_demo_check_cli_valid_and_missing(tmp_path):
    hive = tmp_path / "hive"
    repo = tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "demo.md").write_text("demo", encoding="utf-8")
    _write_task(hive, "T-1801", "https://example.com/demo/a")
    _write_task(hive, "T-1802", "docs/demo.md")
    _write_task(hive, "T-1803", "docs/not-there.md")

    # 不带 root：只按形状分类，全部形状合法
    r = _run_cli(["--hive-dir", str(hive), "--json"])
    assert r.returncode == 0
    data = json.loads(r.stdout)
    items = {x["id"]: x for x in data["items"]}
    assert items["T-1801"]["kind"] == "url" and items["T-1801"]["ok"] is True
    assert items["T-1802"]["kind"] == "path" and items["T-1802"]["ok"] is True
    assert items["T-1803"]["ok"] is True  # 没给 root 不检查存在性
    assert data["summary"]["total"] == 3

    # 带 root：缺失路径标 missing，--check 非零
    r2 = _run_cli(["--hive-dir", str(hive), "--root", str(repo), "--json", "--check"])
    assert r2.returncode == 1
    data2 = json.loads(r2.stdout)
    items2 = {x["id"]: x for x in data2["items"]}
    assert items2["T-1802"]["ok"] is True
    assert items2["T-1803"]["ok"] is False and items2["T-1803"]["reason"] == "missing"
    assert data2["summary"]["missing"] == 1

    # 全部存在时 --check 通过
    (repo / "docs" / "not-there.md").write_text("ok", encoding="utf-8")
    r3 = _run_cli(["--hive-dir", str(hive), "--root", str(repo), "--check"])
    assert r3.returncode == 0
    assert "T-1802" in r3.stdout and "ok" in r3.stdout


def test_demo_check_cli_invalid_exit_code(tmp_path):
    hive = tmp_path / "hive"
    _write_task(hive, "T-1810", r"C:\\Users\\x\\demo.html")
    _write_task(hive, "T-1811", "docs/ok.md")
    r = _run_cli(["--hive-dir", str(hive), "--json", "--check"])
    assert r.returncode == 1
    data = json.loads(r.stdout)
    items = {x["id"]: x for x in data["items"]}
    assert items["T-1810"]["kind"] == "invalid" and items["T-1810"]["ok"] is False
    assert items["T-1811"]["ok"] is True
    assert data["summary"]["invalid"] == 1


def test_check_demos_probe_unreachable_no_raise(monkeypatch):
    hive = Path(__file__)
    monkeypatch.setattr(dc, "_iter_task_cards", lambda base: [
        ("T-1", "https://example.invalid/demo", {}),
    ])
    monkeypatch.setattr(dc, "_probe_url", lambda url: False)
    res = dc.check_demos(hive, probe=True)
    assert res["items"][0]["ok"] is False
    assert res["items"][0]["reason"] == "unreachable"