#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G6 组门禁：赛前六段彩排（T-0902）。

六段：链接 / 闭环 / 移动端 / 分享 / 验卡 / 无 console 错。
每段给一条证据（状态码、命中的字符串、node 的检查结果）；**SKIP 不算 PASS**。

用法
    python scripts/g6_gate.py --base https://hiveteam.quye.com     # 线上门禁
    python scripts/g6_gate.py --web-dir web                        # 离线彩排（HTTP 段会 SKIP）
    python scripts/g6_gate.py --web-dir web --allow-skip           # 演练用：SKIP 也放行

退出码：0 全 PASS；1 有 FAIL 或 SKIP。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

PAGES = {
    # 必须打 /dashboard：根域 / 只对 Accept 含 text/html 的浏览器请求 302，
    # 门禁发的是 Accept: */*，会落到 relay 的 Web 端，于是整段误判成「看板缺 doctype」。
    "dashboard": "/dashboard",
    "try": "/try.html",
    "proof": "/proof.html",
    "report": "/report.html",
}
FILES = {
    "dashboard": "dashboard.html",
    "try": "try.html",
    "proof": "proof.html",
    "report": "report.html",
}
MIN_BODY = 500


class Gate:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, key: str, name: str, status: str, evidence: str) -> None:
        self.items.append({"id": key, "name": name, "status": status, "evidence": evidence})

    @property
    def failed(self) -> bool:
        return any(i["status"] in ("FAIL", "SKIP") for i in self.items)

    def render(self) -> str:
        icon = {"PASS": "PASS", "FAIL": "FAIL", "SKIP": "SKIP"}
        lines = ["G6 门禁：六段彩排", ""]
        for i in self.items:
            lines.append(f"[{icon[i['status']]}] {i['id']}. {i['name']}")
            lines.append(f"       证据：{i['evidence']}")
        passed = sum(1 for i in self.items if i["status"] == "PASS")
        lines.append("")
        lines.append(f"合计：{passed}/{len(self.items)} PASS；SKIP 不计入 PASS。")
        return "\n".join(lines)


def http_get(url: str, timeout: float = 15.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "hiveteam-g6-gate/1", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 门禁只访问显式传入的地址
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"__error__{exc}"


def load_pages(web_dir: Path | None, base: str, tid: str, g: Gate) -> dict[str, str]:
    """取四页内容；取不到就记 FAIL，而不是空字符串继续往下跑。"""
    pages: dict[str, str] = {}
    for key, rel in FILES.items():
        if base:
            code, body = http_get(base.rstrip("/") + PAGES[key])
            if code != 200:
                g.add("links", "链接", "FAIL", f"{PAGES[key]} → HTTP {code}")
                return {}
            pages[key] = body
            if key == "proof":
                code2, card = http_get(base.rstrip("/") + f"/api/card/{tid}")
                pages["__card__"] = card if code2 == 200 else ""
        else:
            path = (web_dir or Path("web")) / rel
            if not path.exists():
                g.add("links", "链接", "FAIL", f"缺文件：{path}")
                return {}
            pages[key] = path.read_text(encoding="utf-8")
    return pages


def check_links(pages: dict[str, str], g: Gate, online: bool) -> None:
    if not pages:
        return
    bad = []
    for key in FILES:
        body = pages.get(key, "")
        if len(body) < MIN_BODY:
            bad.append(f"{key} 只有 {len(body)} 字节")
        if "<!doctype html" not in body[:200].lower():
            bad.append(f"{key} 缺 doctype")
    if bad:
        g.add("links", "链接", "FAIL", "；".join(bad))
    else:
        where = "HTTP 200" if online else "本地文件"
        g.add("links", "链接", "PASS", f"四个页面均可达（{where}），最小 {min(len(pages[k]) for k in FILES)} 字节")


def check_loop(pages: dict[str, str], g: Gate) -> None:
    dash = pages.get("dashboard", "")
    trypage = pages.get("try", "")
    proof = pages.get("proof", "")
    problems = []
    if "/try.html" not in dash:
        problems.append("看板没有指向 /try.html 的入口")
    if "这是演示" not in trypage:
        problems.append("沙盒页没有「这是演示」声明")
    if "#p=" not in trypage:
        problems.append("沙盒页生成的回放链接不落地")
    if "/proof.html" not in trypage and "/proof.html" not in dash:
        problems.append("链路里找不到 /proof.html")
    if "/try.html" in proof and "无" in proof:
        pass
    if problems:
        g.add("loop", "闭环", "FAIL", "；".join(problems))
    else:
        g.add("loop", "闭环", "PASS", "看板 → 沙盒（演示声明 + #p= 回放）→ 验卡，指针齐全")


def check_mobile(pages: dict[str, str], g: Gate) -> None:
    missing = [k for k in FILES if 'name="viewport"' not in pages.get(k, "")]
    if missing:
        g.add("mobile", "移动端", "FAIL", "缺 viewport：" + ", ".join(missing))
    else:
        g.add("mobile", "移动端", "PASS", "四页都有 viewport meta")


def check_share(pages: dict[str, str], g: Gate) -> None:
    report = pages.get("report", "")
    dash = pages.get("dashboard", "")
    problems = []
    if 'id="share"' not in report:
        problems.append("战报卡没有分享按钮")
    if "utm_" in report.lower() or "?ref=" in report.lower():
        problems.append("分享链接带追踪参数")
    if 'id="leaderboard"' not in dash:
        problems.append("看板没有榜单锚点")
    if problems:
        g.add("share", "分享", "FAIL", "；".join(problems))
    else:
        g.add("share", "分享", "PASS", "战报卡有分享按钮且不带 utm/ref；看板有 #leaderboard")


def check_proof(pages: dict[str, str], g: Gate, online: bool) -> None:
    proof = pages.get("proof", "")
    problems = []
    if "/api/card/" not in proof:
        problems.append("验卡页不读 /api/card")
    if "该卡无此段记录" not in proof:
        problems.append("验卡页缺「该卡无此段记录」")
    if online:
        card = pages.get("__card__", "")
        if not card:
            problems.append("线上 /api/card 取不到")
        elif '"state"' not in card or '"id"' not in card:
            problems.append("线上单卡缺 id/state")
    if problems:
        g.add("proof", "验卡", "FAIL", "；".join(problems))
    elif online:
        g.add("proof", "验卡", "PASS", "页面读 /api/card，线上单卡返回 id+state")
    else:
        g.add("proof", "验卡", "PASS", "页面结构齐全（离线不校验线上接口）")


def extract_scripts(html: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)]


def check_console(pages: dict[str, str], g: Gate) -> None:
    node = shutil.which("node")
    if not node:
        g.add("console", "无 console 错", "SKIP", "本机没有 node，无法做语法检查（SKIP 不算 PASS）")
        return
    bad = []
    checked = 0
    with tempfile.TemporaryDirectory() as tmp:
        for key in FILES:
            for idx, code in enumerate(extract_scripts(pages.get(key, ""))):
                if not code.strip():
                    continue
                checked += 1
                path = Path(tmp) / f"{key}-{idx}.js"
                path.write_text(code, encoding="utf-8")
                proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
                if proc.returncode != 0:
                    first = (proc.stderr or "").strip().splitlines()
                    bad.append(f"{key}#{idx}: {(first[0] if first else 'syntax error')[:120]}")
    if bad:
        g.add("console", "无 console 错", "FAIL", "；".join(bad[:4]))
    elif checked == 0:
        g.add("console", "无 console 错", "SKIP", "四页都没有内联脚本，未做检查")
    else:
        g.add("console", "无 console 错", "PASS", f"node --check 通过 {checked} 段内联脚本")


def run_gate(*, base: str = "", web_dir: Path | None = None, tid: str = "T-0890") -> Gate:
    g = Gate()
    pages = load_pages(web_dir, base, tid, g)
    if not pages:
        return g
    check_links(pages, g, online=bool(base))
    check_loop(pages, g)
    check_mobile(pages, g)
    check_share(pages, g)
    check_proof(pages, g, online=bool(base))
    check_console(pages, g)
    return g


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="G6 六段门禁；SKIP 不算 PASS")
    ap.add_argument("--base", default="", help="线上基地址，例如 https://hiveteam.quye.com")
    ap.add_argument("--web-dir", default="web", help="离线模式下的页面目录")
    ap.add_argument("--tid", default="T-0890")
    ap.add_argument("--json", default="", help="把结果写成 JSON")
    ap.add_argument("--allow-skip", action="store_true", help="演练用：SKIP 也放行（不等于上线门禁通过）")
    args = ap.parse_args(argv)

    g = run_gate(base=args.base, web_dir=Path(args.web_dir), tid=args.tid)
    print(g.render())

    if args.json:
        Path(args.json).write_text(json.dumps({"items": g.items, "ok": not g.failed}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写：{args.json}")

    if args.allow_skip and not any(i["status"] == "FAIL" for i in g.items):
        print("\n（--allow-skip）没有 FAIL，本次按演练放行；SKIP 段仍未验证。")
        return 0
    return 1 if g.failed else 0


if __name__ == "__main__":
    sys.exit(main())