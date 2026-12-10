#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部 agent 写入面护栏（T-0752 交付物 1 的 git 侧硬门禁）。

装成裸仓的 pre-receive 钩子即可用（零依赖，只用标准库）：

    cp scripts/agent_push_guard.py /srv/git/hiveteam.git/hooks/pre-receive
    chmod +x /srv/git/hiveteam.git/hooks/pre-receive

角色由推送方环境决定（钩子进程环境，不是提交里的自称）：

    HIVE_PUSH_ROLE   agent（缺省）| human | bridge
    HIVE_PUSH_ACTOR  推送者名字，仅用于拒绝文案

规则（外部 agent 视角，人类/bridge 不受限）：

  1. 永远不能 push `refs/heads/main`（合入只走主控侧 `hive land`，见
     bridge/auto_land.py）；也不能 push 任何非 `refs/heads/task/<ID>` 的分支；
  2. 不能删分支（new 全 0），不能动别人的卡目录（`tasks/*/T-xxxx.md` 只允许
     与本分支任务号同名的那一张）；
  3. 改动不得落进硬禁区：`hive.py`、`deploy/`、`.github/`、`scripts/`、
     `bridge/`（与 auto_land 的 HARD_DENY 同一口径，含改名/删除）；
  4. 一次 push 只允许一个 ref（单 PR 单意图，方便审计与 revert）。

退出码：0 = 全部放行；1 = 有 ref 被拒（pre-receive 非 0 即整次 push 失败）。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

ZERO = "0" * 40
TASK_REF_RE = re.compile(r"^refs/heads/task/([A-Za-z0-9][A-Za-z0-9._-]*)$")
CARD_RE = re.compile(r"^tasks/(?:[^/]+/)?(T-[0-9]{4})\.md$")

HARD_DENY = ("hive.py", "deploy/", ".github/", "scripts/", "bridge/")
MAX_REFS = 1


class RefVerdict:
    def __init__(self, ref: str, allow: bool, reason: str):
        self.ref = ref
        self.allow = allow
        self.reason = reason

    def __repr__(self) -> str:  # 便于测试断言
        return "RefVerdict(%r, %r, %r)" % (self.ref, self.allow, self.reason)


def _git(repo: str, args: list[str]) -> tuple[int, str]:
    proc = subprocess.run(["git", "-C", repo] + args,
                          capture_output=True, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    return proc.returncode, (proc.stdout or b"").decode("utf-8", "replace")


def changed_files(repo: str, old: str, new: str) -> tuple[bool, list[str]]:
    """返回 (是否取到, 改动文件列表)。新分支用 merge-base 对照，避免把整仓当改动。"""
    if old and set(old) != {"0"}:
        rc, out = _git(repo, ["diff", "--name-only", "%s..%s" % (old, new)])
    else:
        rc, out = _git(repo, ["diff", "--name-only", "--diff-filter=ACDMR",
                             "%s^..%s" % (new, new)])
        if rc != 0:
            rc, out = _git(repo, ["ls-tree", "-r", "--name-only", new])
    if rc != 0:
        return False, []
    return True, [line.strip() for line in out.splitlines() if line.strip()]


def evaluate(repo: str, refs: list[tuple[str, str, str]],
             role: str = "agent") -> list[RefVerdict]:
    """refs: [(old, new, ref)]，直接来自 pre-receive 的标准输入。"""
    role = (role or "agent").strip().lower()
    verdicts: list[RefVerdict] = []
    if role in ("human", "bridge", "maintainer", "owner"):
        for _old, _new, ref in refs:
            verdicts.append(RefVerdict(ref, True, "主控/人类推送，不走外部护栏"))
        return verdicts

    if len(refs) > MAX_REFS:
        for _old, _new, ref in refs:
            verdicts.append(RefVerdict(ref, False,
                                       "外部 agent 一次只能推 1 个 ref（收到 %d 个）" % len(refs)))
        return verdicts

    for old, new, ref in refs:
        m = TASK_REF_RE.match(ref)
        if ref == "refs/heads/main":
            verdicts.append(RefVerdict(ref, False,
                                       "外部 agent 不能 push main：合入只走主控侧 hive land"))
            continue
        if not m:
            verdicts.append(RefVerdict(ref, False,
                                       "外部 agent 只能推 refs/heads/task/<ID>，收到 %s" % ref))
            continue
        if new == ZERO or set(new or "0") == {"0"}:
            verdicts.append(RefVerdict(ref, False, "外部 agent 不能删除分支"))
            continue
        tid = m.group(1)

        ok, files = changed_files(repo, old, new)
        if not ok:
            verdicts.append(RefVerdict(ref, False, "取不到 diff，拒绝（宁可退回人工）"))
            continue

        bad = [f for f in files if f.startswith(HARD_DENY)]
        if bad:
            verdicts.append(RefVerdict(ref, False,
                                       "改动落进硬禁区：%s" % ", ".join(bad[:5])))
            continue

        stolen = []
        for f in files:
            cm = CARD_RE.match(f)
            if cm and cm.group(1) != tid:
                stolen.append(f)
        if stolen:
            verdicts.append(RefVerdict(ref, False,
                                       "动了别人的任务卡：%s" % ", ".join(stolen[:5])))
            continue

        if not files:
            verdicts.append(RefVerdict(ref, False, "空改动，没有可合的内容"))
            continue

        verdicts.append(RefVerdict(ref, True, "%d 个文件，未触碰硬禁区与他人卡" % len(files)))
    return verdicts


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    repo = os.environ.get("HIVE_PUSH_REPO") or (argv[0] if argv else ".")
    role = os.environ.get("HIVE_PUSH_ROLE", "agent")
    actor = os.environ.get("HIVE_PUSH_ACTOR", "external-agent")

    refs = []
    for line in sys.stdin.read().splitlines():
        parts = line.split()
        if len(parts) == 3:
            refs.append((parts[0], parts[1], parts[2]))

    verdicts = evaluate(repo, refs, role=role)
    denied = [v for v in verdicts if not v.allow]
    for v in verdicts:
        tag = "ALLOW" if v.allow else "DENY"
        sys.stdout.write("[%s] %s — %s\n" % (tag, v.ref, v.reason))
    if denied:
        sys.stderr.write("push 被拒：%s 有 %d 个 ref 未过外部 agent 护栏。"
                         "交付请走 task 分支 + hive submit，由主控侧 hive land 合入。\n"
                         % (actor, len(denied)))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
