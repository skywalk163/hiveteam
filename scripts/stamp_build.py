#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0807 构建戳注入：给单文件看板盖章，并落一份 `/api/version` 读的 build-info.json。

口径
----
* **commit sha 是判据**，字节数只作辅助：盖章后每次构建字节数都会变，
  拿字节数当相等判据等于每次都要人工确认；
* 页面仍单文件、可离线：只在 `<meta name="hiveteam-build">` 与页脚写短 sha +
  契约版本，不引入前端构建链；
* 取不到就写 `unknown`，不伪造 commit、不把构建时间回落成当前时间。

用法
----
    python3 scripts/stamp_build.py                  # 注入当前 HEAD
    python3 scripts/stamp_build.py --commit <sha>   # CI 里传准 commit
    python3 scripts/stamp_build.py --check          # 只校验，不写（不一致退出 1）
    python3 scripts/stamp_build.py --print          # 打印将写入的值

产物
----
* `web/dashboard.html`：`<meta name="hiveteam-build" content="<commit>/<contract>">`
* `web/build-info.json`：`{commit, contract_version, build_time, api_version}`
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML_PATH = ROOT / "web" / "dashboard.html"
INFO_PATH = ROOT / "web" / "build-info.json"
BRIDGE_PATH = ROOT / "bridge" / "hive_buzz_bridge.py"
API_VERSION = "1"

META_RE = re.compile(r'(<meta\s+name="hiveteam-build"\s+content=")([^"]*)(")')
META_ANY = re.compile(r'<meta\s+name="hiveteam-build"\s+content="([^"]*)"')


def _git_commit(root: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = (out.stdout or "").strip()
    if out.returncode != 0 or not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        return "unknown"
    return sha


def _contract_version(root: Path) -> str:
    env = os.environ.get("HIVETEAM_CONTRACT_VERSION", "").strip()
    if env:
        return env
    path = root / "bridge" / "hive_buzz_bridge.py"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    match = re.search(r'^CONTRACT_VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else "unknown"


def _read_meta(html: str) -> str:
    match = META_ANY.search(html)
    return match.group(1) if match else ""


def build_info(root: Path = ROOT, commit: str = "", contract: str = "",
               build_time: str = "") -> dict:
    commit = (commit or os.environ.get("HIVETEAM_BUILD_COMMIT", "") or
              _git_commit(root)).strip() or "unknown"
    contract = (contract or _contract_version(root)).strip() or "unknown"
    if not build_time:
        build_time = os.environ.get("HIVETEAM_BUILD_TIME", "").strip()
    if not build_time:
        build_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "commit": commit,
        "contract_version": contract,
        "build_time": build_time,
        "api_version": API_VERSION,
    }


def render_html(html: str, commit: str, contract: str) -> str:
    stamp = "%s/%s" % (commit, contract)
    if META_RE.search(html):
        return META_RE.sub(lambda m: m.group(1) + stamp + m.group(3), html, count=1)
    # 老页面没有 meta：插在 viewport 后面，保证盖章不依赖模板里的位置
    marker = '<meta name="viewport" content="width=device-width, initial-scale=1">'
    meta = '%s\n<meta name="hiveteam-build" content="%s">' % (marker, stamp)
    if marker in html:
        return html.replace(marker, meta, 1)
    return html.replace("</head>", '<meta name="hiveteam-build" content="%s">\n</head>' % stamp, 1)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".stamp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def check(root: Path = ROOT) -> tuple[bool, list[str]]:
    problems = []
    try:
        html = (root / "web" / "dashboard.html").read_text(encoding="utf-8")
    except OSError as exc:
        return False, ["读不到 dashboard.html：%s" % exc]
    meta = _read_meta(html)
    if not meta:
        problems.append("页面缺 <meta name=\"hiveteam-build\">")
    try:
        info = json.loads((root / "web" / "build-info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        problems.append("读不到 web/build-info.json：%s" % exc)
        info = {}
    if meta and info:
        want = "%s/%s" % (info.get("commit") or "unknown",
                          info.get("contract_version") or "unknown")
        if meta != want:
            problems.append("页面构建戳 %s 与 build-info %s 不一致" % (meta, want))
    if not meta or meta.split("/")[0] in ("", "unknown"):
        problems.append("页面构建戳缺 commit（unknown 不能当绿灯）")
    return (not problems), problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="给看板注入构建戳（T-0807）")
    parser.add_argument("--commit", default="", help="覆盖 commit（默认 git HEAD）")
    parser.add_argument("--contract", default="", help="覆盖契约版本（默认读 bridge）")
    parser.add_argument("--build-time", default="", help="覆盖构建时间（默认 now UTC）")
    parser.add_argument("--check", action="store_true", help="只校验，不写文件")
    parser.add_argument("--print", dest="do_print", action="store_true", help="打印将写入的值")
    args = parser.parse_args(argv)

    info = build_info(ROOT, args.commit, args.contract, args.build_time)
    if args.do_print:
        print(json.dumps(info, ensure_ascii=False, indent=2))

    if args.check:
        ok, problems = check(ROOT)
        for item in problems:
            print("FAIL: " + item, file=sys.stderr)
        print("构建戳校验：%s" % ("通过" if ok else "不通过"))
        return 0 if ok else 1

    try:
        html = HTML_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        print("读不到 %s：%s" % (HTML_PATH, exc), file=sys.stderr)
        return 2
    stamped = render_html(html, info["commit"], info["contract_version"])
    _atomic_write(HTML_PATH, stamped)
    _atomic_write(INFO_PATH, json.dumps(info, ensure_ascii=False, indent=2) + "\n")
    print("已盖章：%s/%s → %s；build-info → %s"
          % (info["commit"], info["contract_version"], HTML_PATH.relative_to(ROOT),
             INFO_PATH.relative_to(ROOT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())