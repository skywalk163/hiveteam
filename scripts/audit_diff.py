#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付审计（T-0762）：`card.landed` 之外，第三个人怎么核实「真的只改了这些」。

输入：一张卡的范围（paths / needs / 声明体量）+ 一次交付的 base..commit。
输出：`{verdict: pass|warn|fail, checks: [{name, verdict, detail}], generated_at}`
（schema 固定，落 `results/<task_ref>/audit.json`；另写 `evidence.json` 供复现）。

五条规则（任一 fail 即整体 fail）：

  paths       改动全落在卡面 `paths` 内
  size        文件数/行数不超过卡面声明（超了 warn，因为「拆卡」是人的决定）
  intent      改动集合与 `needs` 明显不匹配（docs 任务改 scripts/）→ warn
  sensitive   `hive.py` / `deploy/` / `.github/` / `*.key` / `.env` → fail
  non_empty   diff 为空 → fail（空交付不算交付）

`--llm` 只在有本地 LLM CLI 时追加一段人话摘要，**不影响 verdict**；缺依赖时明确说「未启用」。

用法：
    python scripts/audit_diff.py --repo . --base <sha> --commit <sha> \
        --task-ref ht_xxx --paths docs --needs docs --max-files 8 --max-lines 200 \
        --out results/ht_xxx/audit.json
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

SENSITIVE_EXACT = ("hive.py",)
SENSITIVE_PREFIXES = ("deploy/", ".github/")
SENSITIVE_SUFFIXES = (".key", ".pem", ".env")
SENSITIVE_NAMES = (".env",)
NEEDS_TO_PATHS = {
    "docs": ("docs/",),
    "code": ("scripts/", "bridge/", "client/", "web/"),
    "verify": ("tests/", "scripts/"),
    "web": ("web/",),
}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HIVE_LOG = re.compile(r"^\[hive \d\d:\d\d:\d\d\]\s?")
_FLOAT_S = re.compile(r"\b\d+\.\d+s\b")
_TMPISH = re.compile(r"(?:[A-Za-z]:\\[^\s:'\"]+|/(?:tmp|var/folders|private/var)/[^\s:'\"]+)")


def _git(repo, args, check=False):
    proc = subprocess.run(["git"] + args, cwd=str(repo), capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s 失败：%s" % (" ".join(args), (proc.stderr or "").strip()))
    return proc


def normalize_log(text):
    """日志归一化：抹掉时间戳/耗时/临时目录，只留「发生了什么」。

    这样「同一 commit 干净重跑」哈希一致，而把 `passed` 改成 `failed` 一定变。
    """
    lines = []
    for line in _ANSI.sub("", str(text or "")).splitlines():
        line = _HIVE_LOG.sub("", line.rstrip())
        line = _FLOAT_S.sub("<dur>", line)
        line = _TMPISH.sub("<path>", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def hash_text(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def hash_log(text):
    return hash_text(normalize_log(text))


def diff_hash(repo, base, commit):
    """同一 (base, commit) 永远同一个哈希；带 --binary 以防二进制/换行被规范化掉。"""
    proc = _git(repo, ["diff", "--no-color", "--binary", "%s..%s" % (base, commit)], check=True)
    return hash_text(proc.stdout)


def changed_files(repo, base, commit):
    proc = _git(repo, ["diff", "--name-status", "--no-renames", "%s..%s" % (base, commit)], check=True)
    out = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            out.append((parts[0].strip(), parts[-1].strip()))
    return out


def changed_lines(repo, base, commit):
    proc = _git(repo, ["diff", "--numstat", "--no-renames", "%s..%s" % (base, commit)], check=True)
    added = removed = 0
    for line in proc.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) < 3:
            continue
        for idx in (0, 1):
            try:
                value = int(cols[idx])
            except ValueError:
                continue  # 二进制文件是 "-"
            if idx == 0:
                added += value
            else:
                removed += value
    return added + removed


def _in_paths(path, paths):
    for root in paths or ():
        root = str(root).strip().strip("/")
        if root and (path == root or path.startswith(root + "/")):
            return True
    return False


def is_sensitive(path):
    name = path.rsplit("/", 1)[-1]
    if name in SENSITIVE_EXACT or name in SENSITIVE_NAMES:
        return True
    if any(path.startswith(prefix) for prefix in SENSITIVE_PREFIXES):
        return True
    if any(name.endswith(suffix) for suffix in SENSITIVE_SUFFIXES):
        return True
    return False


def check_paths(files, paths):
    outside = [p for _s, p in files if not _in_paths(p, paths)]
    if outside:
        return "fail", "越界文件 %d 个：%s（卡面 paths=%s）" % (
            len(outside), ", ".join(outside[:5]), list(paths))
    return "pass", "改动 %d 个文件，全在 paths 内" % len(files)


def check_size(files, lines, max_files, max_lines):
    if max_files and len(files) > max_files:
        return "warn", "改动 %d 个文件，超过声明 %d" % (len(files), max_files)
    if max_lines and lines > max_lines:
        return "warn", "改动 %d 行，超过声明 %d" % (lines, max_lines)
    return "pass", "%d 文件 / %d 行，未超声明" % (len(files), lines)


def check_intent(files, needs):
    if not needs:
        return "pass", "卡面没声明 needs，跳过意图判断"
    roots = []
    for need in needs:
        roots.extend(NEEDS_TO_PATHS.get(str(need), ()))
    if not roots:
        return "pass", "needs=%s 没有对应目录规则，跳过" % list(needs)
    stray = [p for _s, p in files if not any(p.startswith(root) for root in roots)]
    if stray:
        return "warn", "needs=%s 期望落在 %s，但有 %d 个文件在外：%s" % (
            list(needs), roots, len(stray), ", ".join(stray[:5]))
    return "pass", "改动与 needs=%s 一致" % list(needs)


def check_sensitive(files):
    hits = [p for _s, p in files if is_sensitive(p)]
    if hits:
        return "fail", "命中敏感文件：%s" % ", ".join(hits[:5])
    return "pass", "没有敏感文件"


def check_non_empty(files, lines):
    if not files:
        return "fail", "diff 为空：空交付不算交付"
    if lines == 0:
        return "warn", "只有 0 行增删（可能只是改权限/空文件）"
    return "pass", "%d 文件 / %d 行有实质改动" % (len(files), lines)


def aggregate(checks):
    verdicts = [c["verdict"] for c in checks]
    if "fail" in verdicts:
        return "fail"
    if "warn" in verdicts:
        return "warn"
    return "pass"


def llm_summary(repo, base, commit):
    """可选：本地有 `llm`/`ollama` 才出摘要；**不参与判定**。"""
    binary = shutil.which("llm") or shutil.which("ollama")
    if not binary:
        return {"enabled": False, "note": "未启用：本机没有 llm / ollama（不影响判定）"}
    diff = _git(repo, ["diff", "--no-color", "%s..%s" % (base, commit)]).stdout[:8000]
    try:
        if binary.endswith("ollama"):
            proc = subprocess.run([binary, "run", "llama3", "用两句话概括这个 diff：\n" + diff],
                                  capture_output=True, text=True, timeout=60)
        else:
            proc = subprocess.run([binary, "-m", "gpt-4o-mini", "用两句话概括这个 diff：\n" + diff],
                                  capture_output=True, text=True, timeout=60)
        return {"enabled": True, "summary": (proc.stdout or "").strip()[:1000]}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"enabled": False, "note": "未启用：LLM 调用失败（%s）" % exc}


def audit(repo, base, commit, *, paths, needs=(), max_files=0, max_lines=0, llm=False, now=None):
    files = changed_files(repo, base, commit)
    lines = changed_lines(repo, base, commit)
    checks = []
    for name, verdict, detail in (
        ("paths",) + check_paths(files, paths),
        ("size",) + check_size(files, lines, max_files, max_lines),
        ("intent",) + check_intent(files, needs),
        ("sensitive",) + check_sensitive(files),
        ("non_empty",) + check_non_empty(files, lines),
    ):
        checks.append({"name": name, "verdict": verdict, "detail": detail})
    result = {
        "verdict": aggregate(checks),
        "checks": checks,
        "generated_at": (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    evidence = {
        "base_commit": base,
        "commit": commit,
        "diff_hash": diff_hash(repo, base, commit),
        "files": [{"status": status, "path": path} for status, path in files],
        "lines": lines,
        "verify": [],       # 由 --verify 写入（replay 用）
        "log_hashes": {},
    }
    if llm:
        result["llm"] = llm_summary(repo, base, commit)
    return result, evidence


# --------------------------------------------------------------------------- #
# 与 replay 共用的「跑 verify + 归一化哈希」
# --------------------------------------------------------------------------- #
def run_verify(repo, commands, timeout=1200):
    logs = {}
    codes = {}
    for cmd in commands or []:
        proc = subprocess.run(cmd, cwd=str(repo), shell=True, capture_output=True, text=True,
                              timeout=timeout)
        raw = (proc.stdout or "") + (proc.stderr or "")
        logs[cmd] = {"hash": hash_log(raw), "rc": proc.returncode, "tail": normalize_log(raw)[-800:]}
        codes[cmd] = proc.returncode
    return logs, codes


def write_json(path, payload):
    path = str(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description="交付审计（T-0762）")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--base", required=True)
    ap.add_argument("--commit", required=True)
    ap.add_argument("--task-ref", default="")
    ap.add_argument("--paths", default="", help="逗号分隔，卡面 paths")
    ap.add_argument("--needs", default="", help="逗号分隔，卡面 needs")
    ap.add_argument("--max-files", type=int, default=0)
    ap.add_argument("--max-lines", type=int, default=0)
    ap.add_argument("--verify", action="append", default=[], help="要重跑并记日志哈希的验收命令")
    ap.add_argument("--out", default="", help="audit.json 路径")
    ap.add_argument("--evidence-out", default="", help="evidence.json 路径")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    paths = [p.strip() for p in args.paths.split(",") if p.strip()]
    needs = [n.strip() for n in args.needs.split(",") if n.strip()]
    result, evidence = audit(args.repo, args.base, args.commit, paths=paths, needs=needs,
                             max_files=args.max_files, max_lines=args.max_lines, llm=args.llm)
    if args.verify:
        logs, _codes = run_verify(args.repo, args.verify)
        evidence["verify"] = list(args.verify)
        evidence["log_hashes"] = dict((cmd, info["hash"]) for cmd, info in logs.items())
        evidence["log_rc"] = dict((cmd, info["rc"]) for cmd, info in logs.items())
        result["verify_rc"] = dict((cmd, info["rc"]) for cmd, info in logs.items())

    out = args.out or (os.path.join("results", args.task_ref or "unknown", "audit.json")
                       if args.task_ref else "")
    if out:
        write_json(out, result)
        ev = args.evidence_out or os.path.join(os.path.dirname(out), "evidence.json")
        write_json(ev, evidence)
    if args.json or not out:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("[%s] %s" % (result["verdict"], out))
        for check in result["checks"]:
            print("  %-10s %-5s %s" % (check["name"], check["verdict"], check["detail"]))
    bad = result["verdict"] == "fail" or any(rc != 0 for rc in (result.get("verify_rc") or {}).values())
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

