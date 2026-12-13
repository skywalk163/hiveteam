# -*- coding: utf-8 -*-
"""辩论页五状态截图（T-0819）。

一段一段截图没有意义，所以这里不连后端：直接把 `web/dashboard.html` 里的
`<style>` 与 `HIVE_DEBATE_LOGIC` 逻辑块抽出来，套进一个最小夹具页，再用真实的
`detailMountTabs()` 渲染真样式、真逻辑 —— 渲的是产品代码，只是数据是 fixture。

驱动优先级：playwright（可量 scrollWidth）→ Edge/Chrome headless（截图 + `--dump-dom`
读 title 里的 scrollWidth）→ 都没有则 SKIP 并退 0，不伪造图片。

用法：
    python3 scripts/debate_view_shots.py [--out docs/p4-辩论页-shots] [--width 390]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
BEGIN = "/* ==== HIVE_DEBATE_LOGIC:BEGIN ==== */"
END = "/* ==== HIVE_DEBATE_LOGIC:END ==== */"

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/usr/bin/chromium", "/usr/local/bin/chromium", "/usr/bin/google-chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
]


def _extract() -> tuple[str, str]:
    html = HTML_PATH.read_text(encoding="utf-8")
    css = html[html.index("<style>") + 7:html.index("</style>")]
    # 取「纯函数块 + 辩论渲染/页签/键盘/增量」整段：从 BEGIN 一直到 debateKeydown 之后的
    # 下一个顶层函数之前。纯逻辑块只到 dbSafeHref 结束，渲染函数在主页面里。
    start = html.index(BEGIN) + len(BEGIN)
    key = html.index("function debateKeydown(ev) {", start)
    nxt = html.find("\n  function ", html.index("}\n", key))
    logic = html[start:nxt if nxt > 0 else len(html)]
    return css, logic


def _row(rnd, role, claims, refs):
    return {"round": rnd, "role": role, "pubkey": "a" * 64, "claim_ids": claims,
            "refs": refs, "idem": "debate:T-0818:%d:%s:1" % (rnd, role),
            "ts": 1797000100 + rnd, "sig_ok": True}


CLAIMS = {
    "c-1-1": {"round": 1, "text": "线程根仍是 card.created，不改事件拓扑", "kind": "proposal", "role": "proposer"},
    "c-2-1": {"round": 2, "text": "迁移成本没有基线，82 张卡要重放一遍", "kind": "risk", "role": "challenger"},
    "c-2-2": {"round": 2, "text": "回滚方案没写，出事只能整库回退", "kind": "counter", "role": "challenger"},
    "c-3-1": {"round": 3, "text": "已补基线：重放 3 分钟；回滚分两步，先停投影再回退快照", "kind": "evidence", "role": "proposer"},
    "c-4-1": {"round": 4, "text": "收敛为两步迁移，保留两周双写窗口", "kind": "synthesis", "role": "synthesizer"},
}

ROWS = [
    _row(1, "proposer", ["c-1-1"], []),
    _row(2, "challenger", ["c-2-1", "c-2-2"], ["c-1-1"]),
    _row(3, "proposer", ["c-3-1"], ["c-2-1"]),
    _row(4, "synthesizer", ["c-4-1"], ["c-3-1"]),
    _row(5, "judge", [], ["c-4-1"]),
    _row(6, "judge", [], []),
]

STATES = [
    ("empty", []),
    ("opened", ROWS[:1]),
    ("rounds", ROWS[:4]),
    ("verdict", ROWS[:5]),
    ("closed", ROWS),
]


def _harness(css: str, logic: str, rows) -> str:
    payload = {"jsonl": "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
               "claims": CLAIMS}
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>debate-shot</title>
<style>%s</style>
<style>body{margin:0;background:#0f1115;color:#e6e6e6}
#detailBody{width:%dpx;max-width:100%%;padding:8px;box-sizing:border-box}
.detail-sec{padding:12px 0;color:#8a8f98}</style></head><body>
<div id="detailBody"></div>
<script>window.HIVE_DEBATE_ROWS=%s;</script>
<script>
function $(id){return document.getElementById(id);}
%s
</script>
<script>
var tid="T-0818";
try {
  detailMountTabs(tid, '<div class="detail-sec">概览页签（截图夹具占位；本图只看辩论页签）</div>');
  debateSelectTab("debate", tid, false);
} catch (e) {
  document.getElementById("detailBody").textContent = "渲染失败：" + e;
}
var box = document.getElementById("detailBody");
var sw = box.scrollWidth, iw = box.clientWidth;
document.title = "SW:" + sw + "/IW:" + iw + "/OK:" + (sw <= iw ? 1 : 0);
</script></body></html>""" % (css, 390, json.dumps({"T-0818": payload}, ensure_ascii=False), logic)


def _find_browser():
    for cand in BROWSERS:
        if os.path.exists(cand):
            return cand
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/p4-辩论页-shots")
    ap.add_argument("--width", type=int, default=390)
    args = ap.parse_args()

    css, logic = _extract()
    out = (ROOT / args.out)
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="debateshots-"))
    pages = {}
    for name, rows in STATES:
        p = work / ("%s.html" % name)
        p.write_text(_harness(css, logic, rows), encoding="utf-8")
        pages[name] = p

    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        sync_playwright = None

    bad = []
    if sync_playwright is not None:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": args.width, "height": 900})
            for name, path in pages.items():
                page.goto(path.resolve().as_uri())
                page.wait_for_timeout(250)
                sw = page.evaluate("document.getElementById('detailBody').scrollWidth")
                iw = page.evaluate("document.getElementById('detailBody').clientWidth")
                ok = sw <= iw
                page.screenshot(path=str(out / ("debate-%s-%d.png" % (name, args.width))),
                                full_page=True)
                print("%-8s scrollWidth=%d innerWidth=%d %s" % (name, sw, iw, "OK" if ok else "溢出"))
                if not ok:
                    bad.append(name)
            browser.close()
    else:
        exe = _find_browser()
        if not exe:
            print("SKIP: 既没有 playwright 也没有 Edge/Chrome，截图需在有浏览器的环境跑")
            return 0
        for name, path in pages.items():
            shot = out / ("debate-%s-%d.png" % (name, args.width))
            profile = work / ("profile-%s" % name)
            base = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                    "--no-first-run", "--no-default-browser-check",
                    "--user-data-dir=%s" % profile, "--window-size=%d,2600" % args.width]
            dom = subprocess.run(base + ["--dump-dom", path.resolve().as_uri()],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=120).stdout
            title = ""
            i = dom.find("<title>")
            if i >= 0:
                title = dom[i + 7:dom.find("</title>", i)]
            subprocess.run(base + ["--screenshot=%s" % shot, path.resolve().as_uri()],
                           capture_output=True, timeout=120)
            print("%-8s %s -> %s" % (name, title or "title 缺失", shot.name))
            if "/OK:1" not in title:
                bad.append(name)
        print("浏览器：%s" % exe)

    if bad:
        print("横向溢出/渲染异常：%s" % ", ".join(bad))
        return 1
    print("%d 张截图已写入 %s" % (len(pages), out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
