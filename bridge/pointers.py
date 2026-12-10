#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""任务指针（task_ref）：对外身份，与 hive 的 T-xxxx 解耦。

为什么要它（开发计划 v2 §3.1）：

- `T-xxxx` 只在一个 hive 实例里唯一，第二个执行域一接就撞号；
- 卡号会进 URL / 频道名 / 事件 tag，改名或迁移就是断链；
- 对外 payload 不该带内部编号。

契约：

    task_ref = "ht_" + base32(blake2b("<repo_namespace>:<tid>", 16))[:22]

- 小写、无填充、定长 25 字符（3 前缀 + 22 主体）；
- 只由 repo 命名空间 + 内部卡号决定，**与 project 无关**，卡换 project 不变；
- 不可反推，反查靠映射表。

映射表 `bridge/pointers.json` 只增不改：同一 task_ref 重复 bind 保留首次
`bound_at`，但允许补 `base_commit`。文件写入走「临时文件 + os.replace」，
避免半截 JSON。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

PREFIX = "ht_"
BODY_LEN = 22
SCHEMA_VERSION = 1


def task_ref_for(repo_namespace: str, tid: str) -> str:
    """稳定指针。同一 (repo, tid) 永远得到同一个值。"""
    repo = str(repo_namespace or "").strip().lower()
    task = str(tid or "").strip().upper()
    if not repo or not task:
        raise ValueError("task_ref 需要 repo_namespace 与 tid")
    digest = hashlib.blake2b(("%s:%s" % (repo, task)).encode("utf-8"), digest_size=16).digest()
    body = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return PREFIX + body[:BODY_LEN]


def is_task_ref(value: str) -> bool:
    text = str(value or "")
    return text.startswith(PREFIX) and len(text) == len(PREFIX) + BODY_LEN \
        and all(ch in "abcdefghijklmnopqrstuvwxyz234567" for ch in text[len(PREFIX):])


def default_book_path() -> Path:
    override = os.environ.get("HIVE_POINTERS_FILE", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / "pointers.json"


class PointerBook:
    """task_ref ↔ (hive_instance, project, tid) 的只增映射。"""

    def __init__(self, path=None, hive_instance: str = ""):
        self.path = Path(path) if path else default_book_path()
        self.hive_instance = str(hive_instance or os.environ.get("HIVE_INSTANCE") or "local")

    # ---- 读写 ---------------------------------------------------------
    def load(self) -> dict:
        if not self.path.exists():
            return {"schema": SCHEMA_VERSION, "pointers": {}}
        with open(self.path, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("pointers 文件不是对象：%s" % self.path)
        data.setdefault("schema", SCHEMA_VERSION)
        data.setdefault("pointers", {})
        return data

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".pointers.", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # ---- 语义 ---------------------------------------------------------
    def bind(self, task_ref: str, *, tid: str, project: str, base_commit: str = "",
             repo: str = "", bound_at: str | None = None) -> dict:
        """登记一条指针；重复 bind 不覆盖首次 bound_at。返回该条记录。"""
        if not is_task_ref(task_ref):
            raise ValueError("不合法的 task_ref：%r" % (task_ref,))
        data = self.load()
        items = data["pointers"]
        entry = items.get(task_ref)
        if entry is None:
            entry = {
                "hive_instance": self.hive_instance,
                "repo": str(repo or ""),
                "project": str(project or ""),
                "tid": str(tid or ""),
                "base_commit": str(base_commit or ""),
                "bound_at": bound_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            items[task_ref] = entry
        else:
            # 只补空字段，绝不改已绑定的身份
            if base_commit and not entry.get("base_commit"):
                entry["base_commit"] = str(base_commit)
            if project and not entry.get("project"):
                entry["project"] = str(project)
            if repo and not entry.get("repo"):
                entry["repo"] = str(repo)
        self._save(data)
        return dict(entry)

    def lookup(self, task_ref: str) -> dict | None:
        entry = (self.load().get("pointers") or {}).get(str(task_ref))
        return dict(entry) if entry else None

    def reverse(self, *, tid: str, project: str = "", repo: str = "") -> str | None:
        for ref, entry in (self.load().get("pointers") or {}).items():
            if str(entry.get("tid") or "").upper() != str(tid or "").upper():
                continue
            if project and str(entry.get("project") or "") != project:
                continue
            if repo and str(entry.get("repo") or "") != repo:
                continue
            return ref
        return None


# ---------------------------------------------------------------------------
# 证据包
# ---------------------------------------------------------------------------
def _sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def evidence_from_result(result: dict | None) -> dict | None:
    """把 `hive result --json` 折成对外 evidence。

    只搬运结果里**真实存在**的字段：缺 head 就返回 None（宁可不发证据，
    也不发一条看起来像证据的空壳）。
    """
    if not isinstance(result, dict):
        return None
    commit = str(result.get("head") or "").strip()
    if not commit:
        return None
    evidence: dict = {"commit": commit}
    base = str(result.get("base") or "").strip()
    if base:
        evidence["base"] = base

    files = [str(p) for p in (result.get("changed_files") or []) if str(p).strip()]
    if files:
        evidence["diffstat"] = {"files": len(files)}

    checks = []
    for item in result.get("verify") or []:
        if not isinstance(item, dict) or not item.get("cmd"):
            continue
        check = {"cmd": str(item["cmd"])[:512], "code": int(item.get("code", 0) or 0)}
        tail = item.get("tail")
        if isinstance(tail, list) and tail:
            check["log_hash"] = _sha256_text("\n".join(str(x) for x in tail))
        checks.append(check)
    if checks:
        evidence["verify"] = checks

    env = result.get("env")
    if isinstance(env, dict) and env:
        evidence["env"] = {str(k): str(v)[:64] for k, v in sorted(env.items())}

    artifacts = []
    for item in result.get("artifacts") or []:
        if isinstance(item, dict) and item.get("name") and item.get("hash"):
            artifacts.append({"name": str(item["name"])[:256], "hash": str(item["hash"])[:128]})
    if artifacts:
        evidence["artifacts"] = artifacts

    return evidence


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="task_ref 指针工具")
    parser.add_argument("--file", default="", help="pointers.json 路径")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_get = sub.add_parser("get", help="由 repo + tid 算指针（不落盘）")
    p_get.add_argument("--repo", required=True)
    p_get.add_argument("--tid", required=True)

    p_bind = sub.add_parser("bind", help="登记指针")
    p_bind.add_argument("--repo", required=True)
    p_bind.add_argument("--tid", required=True)
    p_bind.add_argument("--project", default="default")
    p_bind.add_argument("--base-commit", default="")

    p_look = sub.add_parser("lookup", help="按指针反查")
    p_look.add_argument("ref")

    args = parser.parse_args(argv)
    book = PointerBook(args.file or None)
    if args.cmd == "get":
        print(task_ref_for(args.repo, args.tid))
        return 0
    if args.cmd == "bind":
        ref = task_ref_for(args.repo, args.tid)
        entry = book.bind(ref, tid=args.tid, project=args.project,
                          base_commit=args.base_commit, repo=args.repo)
        print(json.dumps({"task_ref": ref, **entry}, ensure_ascii=False, indent=2))
        return 0
    entry = book.lookup(args.ref)
    if entry is None:
        print("not found", file=os.sys.stderr)
        return 1
    print(json.dumps({args.ref: entry}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
