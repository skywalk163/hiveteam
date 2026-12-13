# -*- coding: utf-8 -*-
"""T-0819 验收：辩论页（轮次时间线 / 立场分组 / 异议保留 / 深链 / XSS / 宽度）。

两层检查：

1. **静态**：`web/dashboard.html` 里辩论面板的渲染路径不得出现 `innerHTML`、
   链接必须走 `dbSafeHref` 白名单、`.db-*` 样式没有超过 390px 的固定宽度；
2. **可执行**：把页面里 `HIVE_DEBATE_LOGIC` 标记段抽出来交给 node 跑纯函数，
   用 T-0818 的实录形状做 fixture，核对轮次/立场/引用/异议与 fixture 逐项一致。

宽度与「不出视口」不靠截图谎报：这里卡的是「没有固定像素宽 + 有 480 断点」，
真实浏览器截图由 `scripts/visual_check.py --shots` 在有浏览器的机器上补。
（`scripts/visual_check.sh` 归 T-0810 的看板五状态基线，两者名字像但范围不同。）
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "web" / "dashboard.html").read_text(encoding="utf-8")
BEGIN = "/* ==== HIVE_DEBATE_LOGIC:BEGIN ==== */"
END = "/* ==== HIVE_DEBATE_LOGIC:END ==== */"


def _logic_block() -> str:
    start = HTML.index(BEGIN) + len(BEGIN)
    end = HTML.index(END)
    return HTML[start:end]


def _row(rnd, role, claims, refs, idem_suffix=""):
    return {
        "round": rnd, "role": role, "pubkey": "a" * 64,
        "claim_ids": claims, "refs": refs,
        "idem": "debate:T-0818:%d:%s:1%s" % (rnd, role, idem_suffix),
        "ts": 1797000100 + rnd, "sig_ok": True,
    }


CLAIMS = {
    "c-1-1": {"round": 1, "text": "线程根仍是 card.created", "kind": "proposal", "role": "proposer"},
    "c-2-1": {"round": 2, "text": "迁移成本缺基线", "kind": "risk", "role": "challenger"},
    "c-2-2": {"round": 2, "text": "回滚方案没写", "kind": "counter", "role": "challenger"},
    "c-3-1": {"round": 3, "text": "已补基线，回滚分两步", "kind": "evidence", "role": "proposer"},
    "c-4-1": {"round": 4, "text": "收敛为两步迁移", "kind": "synthesis", "role": "synthesizer"},
}

ROWS = [
    _row(1, "proposer", ["c-1-1"], []),
    _row(2, "challenger", ["c-2-1", "c-2-2"], ["c-1-1"]),
    _row(3, "proposer", ["c-3-1"], ["c-2-1"]),
    _row(4, "synthesizer", ["c-4-1"], ["c-3-1"]),
    _row(5, "judge", [], ["c-4-1"]),
    _row(6, "judge", [], []),
]

FIXTURE = {
    "jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in ROWS) + "\n",
    "claims": CLAIMS,
}

HARNESS = """
const fs = require("fs");
const fx = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const rows = dbParseJsonl(fx.jsonl);
const view = dbBuildView(rows, fx.claims);
const out = {
  rounds: view.rounds.map(function (r) { return r.round; }),
  support: view.groups.support.map(function (i) { return i.id; }),
  oppose: view.groups.oppose.map(function (i) { return i.id; }),
  undecided: view.groups.undecided.map(function (i) { return i.id; }),
  refs: view.refs.map(function (r) { return [r.round, r["to"]]; }),
  dissents: view.dissents.map(function (d) { return d.id; }),
  verdict: view.verdict !== null,
  closed: view.closed !== null,
  total: view.total,
  safe: [
    dbSafeHref("javascript:alert(1)"),
    dbSafeHref("data:text/html,<b>x</b>"),
    dbSafeHref("vbscript:msgbox"),
    dbSafeHref("https://example.com/x"),
    dbSafeHref("docs/辩论机制.md"),
    dbSafeHref("//evil.example/x"),
    dbSafeHref("#claim-c-1-1")
  ],
  stance: [dbStanceOf("risk"), dbStanceOf("proposal"), dbStanceOf("synthesis"), dbStanceOf("")]
};
process.stdout.write(JSON.stringify(out));
"""


def _run_view(rows, claims):
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node：可执行层检查需要 node（静态层已覆盖结构约束）")
    # 落临时目录：不让用例往仓里写运行产物（也免得只读检出直接 PermissionError）
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="debate-view-"))
    fx = tmp / "fixture.json"
    fx.write_text(json.dumps({"jsonl": "\n".join(json.dumps(r, ensure_ascii=False)
                                                 for r in rows) + "\n",
                              "claims": claims}, ensure_ascii=False), encoding="utf-8")
    js = tmp / "view.js"
    js.write_text(_logic_block() + "\n" + HARNESS, encoding="utf-8")
    proc = subprocess.run([node, str(js), str(fx)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture(scope="module")
def view():
    return _run_view(ROWS, CLAIMS)


# ------------------------------------------------------------------ 静态 ---


def test_页签结构就位():
    assert 'data-db-tab="debate"' in HTML
    assert 'id="dbPaneDebate"' in HTML
    assert "function detailMountTabs(" in HTML
    assert "未采纳的异议（保留）" in HTML


def test_辩论渲染不用innerHTML():
    start = HTML.index("  function debateRender(tid) {")
    end = HTML.index("  function debateMergeRows(")
    body = HTML[start:end]
    assert "innerHTML" not in body, "辩论面板必须走 DOM API + textContent"
    assert "textContent" in body


def test_链接白名单函数存在且被使用():
    assert "function dbSafeHref(" in HTML
    assert HTML.count("dbSafeHref(") >= 3        # 定义 + 渲染引用 + 键盘证据


def test_移动宽度无固定像素():
    css = HTML[HTML.index("<style>"):HTML.index("</style>")]
    assert "@media (max-width:480px)" in css
    wide = [int(m) for m in re.findall(r"\.db-[^{]*\{[^}]*?width:\s*(\d{3,})px", css)]
    assert all(w <= 390 for w in wide), "辩论样式出现超过 390px 的固定宽度：%r" % wide


def test_深链支持debate页签():
    assert "hashTarget" in HTML
    assert "/\\/debate$/i" in HTML
    assert 'debateOpenTab = target.tab' in HTML or 'debateOpenTab = boot ? boot.tab' in HTML


def test_SSE增量不整页刷新():
    assert "debateMergeRows" in HTML
    assert "payload.debate && payload.tid" in HTML


# ---------------------------------------------------------------- 可执行 ---


def test_fixture逐项对齐(view):
    assert view["rounds"] == [1, 2, 3, 4, 5, 6]
    assert view["total"] == 6
    assert view["support"] == ["c-1-1", "c-3-1"]
    assert view["oppose"] == ["c-2-1", "c-2-2"]
    assert view["undecided"] == ["c-4-1"]
    assert view["refs"] == [[2, "c-1-1"], [3, "c-2-1"], [4, "c-3-1"], [5, "c-4-1"]]
    assert view["verdict"] is True and view["closed"] is True


def test_未采纳异议单独成块且有数(view):
    # c-2-2（counter）没有任何后续轮次引用它 → 必须留在异议块里，不因综合稿消失
    assert view["dissents"] == ["c-2-2"]


def test_xss反例被拒(view):
    assert view["safe"][:3] == ["", "", ""]
    assert view["safe"][3] == "https://example.com/x"
    assert view["safe"][4] == "docs/辩论机制.md"
    assert view["safe"][5] == ""
    assert view["safe"][6] == "#claim-c-1-1"


def test_立场映射(view):
    assert view["stance"] == ["oppose", "support", "undecided", "undecided"]


# ------------------------------------------------------- 五状态（视觉基线） ---


@pytest.mark.parametrize("state,rows,rounds,dissents", [
    ("empty", [], [], 0),
    ("opened", ROWS[:1], [1], 0),
    ("rounds", ROWS[:4], [1, 2, 3, 4], 1),
    ("verdict", ROWS[:5], [1, 2, 3, 4, 5], 1),
    ("closed", ROWS, [1, 2, 3, 4, 5, 6], 1),
])
def test_five_states_matrix(state, rows, rounds, dissents):
    got = _run_view(rows, CLAIMS)
    assert got["rounds"] == rounds, state
    assert got["total"] == len(rows), state
    assert len(got["dissents"]) == dissents, state
    if state in ("verdict", "closed"):
        assert got["verdict"] is True
    if state == "closed":
        assert got["closed"] is True
