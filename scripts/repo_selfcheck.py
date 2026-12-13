#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发布自检（`dashboard-release-check` 技能跑的就是它）。

七项，全部本地静态/离线，不联网、不改仓：

1. contract      — `scripts/validate_contract.py`
2. skills        — `scripts/validate_skills.py`
3. dashboard     — 看板单文件完好（textContent、fetch、闭合标签）
4. docs          — 技能注册表文档与收录规则在位
5. py-compile    — 三个核心脚本能编译
6. skills-tests  — `tests/test_skills_manifest.py`
7. tree-hygiene  — skills/ 与 scripts/ 的**已提交**文件里没有缓存/临时/备份垃圾

`--selftest` 只校验这张表本身（七项、命令目标都在），不执行 —— 给技能声明做
「我声明的命令是真实存在且可解析的」这一层证明；`--run` 才真跑七项。
"""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CORE_SCRIPTS = ["scripts/validate_skills.py", "scripts/repo_selfcheck.py",
                "scripts/validate_contract.py"]
DOCS = ["docs/p4-技能注册表.md", "skills/README.md", "docs/事件映射契约.md"]
DASHBOARD = "web/dashboard.html"
DASHBOARD_MARKERS = ["textContent", "fetch(", "</html>"]
HYGIENE_DIRS = ["skills", "scripts"]
HYGIENE_BAD = ("__pycache__", ".pyc", ".pyo", ".orig", ".rej", ".bak", ".DS_Store")


def _exists(rel: str) -> bool:
    return os.path.exists(os.path.join(ROOT, rel))


def check_contract() -> tuple[bool, str]:
    p = subprocess.run([sys.executable, "scripts/validate_contract.py"],
                       cwd=ROOT, capture_output=True, text=True)
    return p.returncode == 0, "validate_contract.py rc=%d" % p.returncode


def check_skills() -> tuple[bool, str]:
    p = subprocess.run([sys.executable, "scripts/validate_skills.py"],
                       cwd=ROOT, capture_output=True, text=True)
    return p.returncode == 0, "validate_skills.py rc=%d" % p.returncode


def check_dashboard() -> tuple[bool, str]:
    path = os.path.join(ROOT, DASHBOARD)
    if not os.path.isfile(path):
        return False, "缺 %s" % DASHBOARD
    with open(path, encoding="utf-8") as fh:
        html = fh.read()
    missing = [m for m in DASHBOARD_MARKERS if m not in html]
    return not missing, ("缺标记 " + ", ".join(missing)) if missing else "看板标记齐全"


def check_docs() -> tuple[bool, str]:
    missing = [d for d in DOCS if not _exists(d)]
    return not missing, ("缺文档 " + ", ".join(missing)) if missing else "文档齐全"


def check_compile() -> tuple[bool, str]:
    """只编译不落盘：别在仓里留 .pyc，也别往 nul 写（Windows 上会炸）。"""
    bad = []
    for rel in CORE_SCRIPTS:
        try:
            src = open(os.path.join(ROOT, rel), encoding="utf-8").read()
            compile(src, rel, "exec")
        except SyntaxError as exc:
            bad.append("%s:%s %s" % (rel, exc.lineno, exc.msg))
        except OSError as exc:
            bad.append("%s: %s" % (rel, exc))
    return not bad, "; ".join(bad) if bad else "%d 个脚本编译通过" % len(CORE_SCRIPTS)


def _pytest(rel: str) -> tuple[bool, str]:
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", rel],
                       cwd=ROOT, capture_output=True, text=True)
    tail = (p.stdout or "").strip().splitlines()
    return p.returncode == 0, (tail[-1] if tail else "pytest rc=%d" % p.returncode)


def check_skills_tests() -> tuple[bool, str]:
    return _pytest("tests/test_skills_manifest.py")


def check_hygiene() -> tuple[bool, str]:
    """看**已提交**的文件，不看工作区 —— 跑测试本身就会落 __pycache__，
    那不是仓库脏，是正常产物（.gitignore 已挡）。这里抓的是「垃圾进了版本库」。"""
    bad = []
    p = subprocess.run(["git", "ls-files", "--", *HYGIENE_DIRS],
                       cwd=ROOT, capture_output=True, text=True)
    if p.returncode != 0:
        return False, "git ls-files 失败：%s" % (p.stderr or "").strip()
    for rel in p.stdout.splitlines():
        if any(tok in rel for tok in HYGIENE_BAD):
            bad.append(rel)
    for name in os.listdir(os.path.join(ROOT, "skills")):
        d = os.path.join(ROOT, "skills", name)
        if not os.path.isdir(d):
            continue
        for need in ("SKILL.md", "skill.json"):
            if not os.path.isfile(os.path.join(d, need)):
                bad.append("skills/%s 缺 %s" % (name, need))
    return not bad, ("卫生问题：" + ", ".join(bad[:6])) if bad else "库内无垃圾文件、技能包齐全"


CHECKS = [
    ("contract", check_contract, ["scripts/validate_contract.py"]),
    ("skills", check_skills, ["scripts/validate_skills.py"]),
    ("dashboard", check_dashboard, [DASHBOARD]),
    ("docs", check_docs, DOCS),
    ("py-compile", check_compile, CORE_SCRIPTS),
    ("skills-tests", check_skills_tests, ["tests/test_skills_manifest.py"]),
    ("tree-hygiene", check_hygiene, HYGIENE_DIRS),
]


def selftest() -> int:
    errs = []
    if len(CHECKS) != 7:
        errs.append("检查项必须是 7 个，当前 %d" % len(CHECKS))
    for name, _fn, needs in CHECKS:
        for rel in needs:
            if not _exists(rel):
                errs.append("%s 依赖的文件不存在：%s" % (name, rel))
            else:
                print("OK   %-14s -> %s" % (name, rel))
    if errs:
        for e in errs:
            print("FAIL " + e)
        return 1
    print("OK 七项检查声明完整（--run 才真跑）")
    return 0


def run() -> int:
    bad = 0
    for name, fn, _needs in CHECKS:
        try:
            ok, detail = fn()
        except Exception as exc:  # 单项炸了不该拖垮整轮
            ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
        print("%s %-14s %s" % ("PASS" if ok else "FAIL", name, detail))
        bad += 0 if ok else 1
    print("%d/%d 项通过" % (len(CHECKS) - bad, len(CHECKS)))
    return 1 if bad else 0


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] == "--selftest":
        return selftest()
    if argv[0] == "--run":
        return run()
    print("用法: scripts/repo_selfcheck.py [--selftest|--run]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
