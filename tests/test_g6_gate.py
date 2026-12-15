# -*- coding: utf-8 -*-
"""T-0902 验收：G6 六段门禁。

判据的重点是「SKIP 不算 PASS」：没有 node、没有线上接口，都不能悄悄变绿。

跑法：python -m pytest -q tests/test_g6_gate.py
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "g6_gate.py"
DASH = ROOT / "web" / "dashboard.html"
HAS_NODE = shutil.which("node") is not None


def load_module():
    spec = importlib.util.spec_from_file_location("g6_gate_under_test", MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


gg = load_module()

PAD = "<!-- " + ("x" * 600) + " -->"


def page(body: str, *, viewport: bool = True, script: str = "") -> str:
    vp = '<meta name="viewport" content="width=device-width, initial-scale=1">' if viewport else ""
    js = f"<script>{script}</script>" if script else ""
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            + vp + "<title>t</title></head><body>" + body + PAD + js + "</body></html>")


def good_pages() -> dict[str, str]:
    return {
        "dashboard": page('<a href="/try.html">5 分钟试一次</a><section id="leaderboard">榜</section>'),
        "try": page('这是演示：不会真的派活。<a href="/proof.html?tid=T-1">验</a><code>#p=</code>', script="var g6 = 1;"),
        "proof": page('验卡 /api/card/ 该卡无此段记录'),
        "report": page('<button id="share">分享</button>分享不带你 utm 参数'),
    }


def status_of(g, key: str) -> str:
    return next(i["status"] for i in g.items if i["id"] == key)


def test_all_good_passes(tmp_path):
    if not HAS_NODE:
        pytest.skip("没有 node，console 段必然 SKIP")
    for name, body in good_pages().items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert len(g.items) == 6
    assert all(i["status"] == "PASS" for i in g.items), g.render()
    assert g.failed is False


def test_missing_viewport_fails_mobile(tmp_path):
    pages = good_pages()
    pages["try"] = page("这是演示 /proof.html #p=", viewport=False)
    for name, body in pages.items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert status_of(g, "mobile") == "FAIL"
    assert "viewport" in next(i["evidence"] for i in g.items if i["id"] == "mobile")


def test_broken_loop_fails(tmp_path):
    pages = good_pages()
    pages["dashboard"] = page('<section id="leaderboard">榜</section>')
    for name, body in pages.items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert status_of(g, "loop") == "FAIL"


def test_tracking_param_fails_share(tmp_path):
    pages = good_pages()
    pages["report"] = page('<button id="share">分享</button>?utm_source=x')
    for name, body in pages.items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert status_of(g, "share") == "FAIL"


def test_proof_without_marker_fails(tmp_path):
    pages = good_pages()
    pages["proof"] = page("什么都没有")
    for name, body in pages.items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert status_of(g, "proof") == "FAIL"


@pytest.mark.skipif(not HAS_NODE, reason="需要 node")
def test_broken_script_fails_console(tmp_path):
    pages = good_pages()
    pages["try"] = page("这是演示 /proof.html #p=", script="function (){ return ; ")
    for name, body in pages.items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert status_of(g, "console") == "FAIL"


def test_missing_node_is_skip_not_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(gg.shutil, "which", lambda name: None)
    for name, body in good_pages().items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert status_of(g, "console") == "SKIP"
    assert g.failed is True  # SKIP 不算 PASS


def test_missing_file_fails_links(tmp_path):
    (tmp_path / "dashboard.html").write_text(page("x"), encoding="utf-8")
    g = gg.run_gate(web_dir=tmp_path)
    assert len(g.items) == 1
    assert g.items[0]["status"] == "FAIL"
    assert "缺文件" in g.items[0]["evidence"]


def test_cli_allow_skip_vs_strict(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gg.shutil, "which", lambda name: None)
    for name, body in good_pages().items():
        (tmp_path / f"{name}.html").write_text(body, encoding="utf-8")
    J = str(tmp_path / "gate.json")

    assert gg.main(["--web-dir", str(tmp_path), "--allow-skip", "--json", J]) == 0
    out = capsys.readouterr().out
    assert "SKIP" in out and "演练" in out
    data = json.loads(Path(J).read_text(encoding="utf-8"))
    assert data["ok"] is False  # 即使放行，结果里仍记着不 ok

    assert gg.main(["--web-dir", str(tmp_path)]) == 1


def test_real_dashboard_scripts_parse():
    if not HAS_NODE:
        pytest.skip("需要 node")
    text = DASH.read_text(encoding="utf-8")
    g = gg.Gate()
    gg.check_console({"dashboard": text, "try": "", "proof": "", "report": ""}, g)
    assert g.items[0]["status"] == "PASS", g.items[0]["evidence"]