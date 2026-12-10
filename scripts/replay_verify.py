#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""证据复现（T-0762）：换一台机器，能不能得到与 `audit.json` 一样的结论。

流程：
  1. 读 `results/<task_ref>/evidence.json`（base_commit / commit / verify / log_hashes / diff_hash）；
  2. `git worktree add --detach` 到 `commit`（干净的树，不带当前工作区改动）；
  3. 重跑卡面 `verify`，日志按 `audit_diff.normalize_log` 归一化后取 sha256；
  4. 比对每条 `log_hash` 与总 `diff_hash`。

退出码：0 = 全一致；1 = 有差异或被篡改；2 = 用法/证据缺失。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import audit_diff  # noqa: E402


def _git(repo, args):
    return subprocess.run(["git"] + args, cwd=str(repo), capture_output=True, text=True)


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def replay(repo, evidence, log=print):
    base = str(evidence.get("base_commit") or "")
    commit = str(evidence.get("commit") or "")
    if not base or not commit:
        raise SystemExit(2)
    root = tempfile.mkdtemp(prefix="hive-replay-")
    wt = os.path.join(root, "wt")
    problems = []
    try:
        proc = _git(repo, ["worktree", "add", "--detach", wt, commit])
        if proc.returncode != 0:
            log("worktree 创建失败：%s" % (proc.stderr or "").strip())
            return 2, ["worktree: " + (proc.stderr or "").strip()[:300]]

        current = audit_diff.diff_hash(wt, base, commit)
        if current != evidence.get("diff_hash"):
            problems.append("diff_hash 不一致：evidence=%s 重算=%s"
                            % (str(evidence.get("diff_hash"))[:12], current[:12]))
            log(problems[-1])
        else:
            log("diff_hash 一致：%s" % current[:12])

        commands = evidence.get("verify") or []
        want = evidence.get("log_hashes") or {}
        if not commands:
            problems.append("证据里没有 verify 命令，无法复现")
        logs, codes = audit_diff.run_verify(wt, commands)
        for cmd in commands:
            info = logs.get(cmd) or {}
            if info.get("rc") != 0:
                problems.append("verify 重跑失败（rc=%s）：%s" % (info.get("rc"), cmd))
                continue
            if info.get("hash") != want.get(cmd):
                problems.append("log_hash 不一致：%s（evidence=%s 重算=%s）"
                                % (cmd, str(want.get(cmd))[:12], str(info.get("hash"))[:12]))
        for cmd in commands:
            status = "OK" if not any(cmd in p for p in problems) else "DIFF"
            log("  [%s] %s" % (status, cmd))
        return (1 if problems else 0), problems
    finally:
        _git(repo, ["worktree", "remove", "--force", wt])
        shutil.rmtree(root, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description="证据复现（T-0762）")
    ap.add_argument("task_ref", nargs="?", default="")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--evidence", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not args.task_ref and not args.evidence:
        print("用法：replay_verify.sh <task_ref> [--repo .] [--evidence path]", file=sys.stderr)
        return 2
    path = args.evidence or os.path.join("results", args.task_ref, "evidence.json")
    if not os.path.isfile(path):
        print("缺证据文件：%s（先跑 audit_diff.py）" % path, file=sys.stderr)
        return 2
    code, problems = replay(args.repo, _load(path))
    if args.json:
        print(json.dumps({"ok": code == 0, "problems": problems}, ensure_ascii=False, indent=2))
    elif code == 0:
        print("复现一致：证据可被别人独立验证")
    else:
        print("复现失败（%d 处差异）" % len(problems))
    return code


if __name__ == "__main__":
    sys.exit(main())
