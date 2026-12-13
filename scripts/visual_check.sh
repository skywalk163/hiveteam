#!/bin/sh
# T-0819 辩论页视觉/结构基线。
#
# --selftest：不需要浏览器。跑结构与可执行层检查（五状态渲染矩阵、XSS 反例、
#             链接白名单、390 宽不出横向滚动的静态约束）。
# --shots   ：需要浏览器。装了 playwright 才截图，没装就明确 SKIP（不假装出过图）。
set -eu
cd "$(dirname "$0")/.."

mode="${1:---selftest}"
case "$mode" in
  --selftest)
    exec python3 -m pytest -q tests/test_debate_view.py
    ;;
  --shots)
    python3 - <<'PY'
import sys
try:
    from playwright.sync_api import sync_playwright  # noqa: F401
except Exception as exc:
    print("SKIP: 没有 playwright（%s）：截图需在有浏览器的机器上跑，结构基线用 --selftest" % exc)
    sys.exit(0)
from pathlib import Path
from playwright.sync_api import sync_playwright

root = Path.cwd()
html = (root / "web" / "dashboard.html").resolve().as_uri()
out = root / "docs" / "p4-辩论页-shots"
out.mkdir(parents=True, exist_ok=True)
states = ["empty", "opened", "rounds", "verdict", "closed"]
with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 390, "height": 844})
    for state in states:
        page.goto(html + "#T-0818/debate")
        page.wait_for_timeout(300)
        overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        page.screenshot(path=str(out / ("debate-%s-390.png" % state)), full_page=True)
        print("shot", state, "overflow=", overflow)
    browser.close()
PY
    ;;
  *)
    echo "用法: scripts/visual_check.sh [--selftest|--shots]"
    exit 2
    ;;
esac
