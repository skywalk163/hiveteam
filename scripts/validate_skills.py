#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""技能注册表校验器（T-0820）。

`skills/<name>/skill.json` 是机器权威，`SKILL.md` 只给人读。这里做五件事：

1. 必填字段齐全（id / version / capabilities / inputs / outputs / required_tools /
   safety / owner / files_sha256 / evidence），且类型对；
2. `id` 与目录名一致，`version` 是 `x.y.z`；
3. `files_sha256` 覆盖技能目录下除 `skill.json` 外的**每一个**文件，哈希与磁盘一致
   （多一个、少一个、改一个字节都算失败，并指名是哪个文件）；
4. `inputs` / `outputs` 是合法 JSON Schema 子集（type 合法、properties 每项有 type、
   required 必须是 properties 的子集）；
5. `required_tools` 只能落在白名单内（默认无网络：白名单里没有 curl/wget/ssh 之类）。

退出码：0 = 全部通过；1 = 有失败。纯标准库，不联网，不执行技能。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS_DIR = os.path.join(ROOT, "skills")
MANIFEST = "skill.json"

REQUIRED_FIELDS = ["id", "version", "capabilities", "inputs", "outputs",
                   "required_tools", "safety", "owner", "files_sha256", "evidence"]

# 技能能声明的外部工具；默认无网络，所以没有 curl / wget / ssh / git-push 类
TOOL_WHITELIST = {"python3", "pytest", "node", "bash", "git"}

SCHEMA_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}
VERSION_RX = re.compile(r"^\d+\.\d+\.\d+$")


def sha256_of(path: str) -> str:
    """按 **LF 规范化**后的字节算哈希。

    检出时 core.autocrlf=true（Windows）会把工作区改成 CRLF，若直接对磁盘字节
    求哈希，「同一份 blob」在 Windows 与 FreeBSD 上会得到不同值 —— 那不是篡改，
    是换行。哈希只该证明「内容没被改」，所以先把 CRLF 压成 LF 再算。
    """
    with open(path, "rb") as fh:
        data = fh.read()
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _schema_errors(schema, where: str) -> list[str]:
    """JSON Schema 只收我们用到的那一小撮：够校验、不引第三方依赖。"""
    errs: list[str] = []
    if not isinstance(schema, dict):
        return [f"{where} 不是对象"]
    t = schema.get("type")
    if t is None and "properties" not in schema and "items" not in schema:
        return [f"{where} 缺 type"]
    if t is not None:
        types = t if isinstance(t, list) else [t]
        for one in types:
            if one not in SCHEMA_TYPES:
                errs.append(f"{where}.type 不合法：{one!r}")
    props = schema.get("properties")
    if props is not None:
        if not isinstance(props, dict):
            errs.append(f"{where}.properties 不是对象")
        else:
            for name, sub in props.items():
                errs.extend(_schema_errors(sub, f"{where}.properties.{name}"))
            req = schema.get("required")
            if req is not None:
                if not isinstance(req, list) or not all(isinstance(x, str) for x in req):
                    errs.append(f"{where}.required 必须是字符串数组")
                else:
                    missing = [x for x in req if x not in props]
                    if missing:
                        errs.append(f"{where}.required 里的字段没在 properties 声明："
                                    + ", ".join(missing))
    if "items" in schema:
        errs.extend(_schema_errors(schema["items"], f"{where}.items"))
    return errs


def _files_in(skill_dir: str) -> list[str]:
    out: list[str] = []
    for base, _dirs, files in os.walk(skill_dir):
        for name in files:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, skill_dir).replace(os.sep, "/")
            if rel == MANIFEST:
                continue
            out.append(rel)
    return sorted(out)


def validate_skill(skill_dir: str) -> list[str]:
    name = os.path.basename(skill_dir.rstrip(os.sep))
    mpath = os.path.join(skill_dir, MANIFEST)
    if not os.path.isfile(mpath):
        return [f"{name}: 缺 {MANIFEST}"]
    try:
        with open(mpath, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return [f"{name}: {MANIFEST} 读不了（{exc}）"]
    if not isinstance(data, dict):
        return [f"{name}: {MANIFEST} 顶层必须是对象"]

    errs: list[str] = []
    for field in REQUIRED_FIELDS:
        if field not in data or data[field] in (None, "", [], {}):
            errs.append(f"{name}: 缺字段 {field}")
    if errs:
        return errs

    if data["id"] != name:
        errs.append(f"{name}: id={data['id']!r} 与目录名不一致")
    if not isinstance(data["version"], str) or not VERSION_RX.match(data["version"]):
        errs.append(f"{name}: version 必须是 x.y.z，当前 {data['version']!r}")
    if not isinstance(data["capabilities"], list) or not all(
            isinstance(x, str) and x for x in data["capabilities"]):
        errs.append(f"{name}: capabilities 必须是非空字符串数组")
    if not isinstance(data["owner"], str) or "@" in data["owner"]:
        errs.append(f"{name}: owner 必须写人名（不是邮箱/@handle）")

    safety = data["safety"]
    if not isinstance(safety, dict) or "network" not in safety:
        errs.append(f"{name}: safety 缺 network 声明")
    elif not isinstance(safety.get("network"), bool):
        errs.append(f"{name}: safety.network 必须是布尔")

    tools = data["required_tools"]
    if not isinstance(tools, list) or not all(isinstance(x, str) for x in tools):
        errs.append(f"{name}: required_tools 必须是字符串数组")
    else:
        outside = [t for t in tools if t not in TOOL_WHITELIST]
        if outside:
            errs.append(f"{name}: required_tools 里有白名单外的工具："
                        + ", ".join(outside))

    for key in ("inputs", "outputs"):
        errs.extend(f"{name}: {e}" for e in _schema_errors(data[key], key))

    evidence = data["evidence"]
    if not isinstance(evidence, dict) or not evidence:
        errs.append(f"{name}: evidence 必须是对象（docs / verify 至少一项）")
    else:
        for k, v in evidence.items():
            if not isinstance(v, list) or not v:
                errs.append(f"{name}: evidence.{k} 必须是非空数组")

    hashes = data["files_sha256"]
    if not isinstance(hashes, dict):
        errs.append(f"{name}: files_sha256 必须是对象")
    else:
        actual = _files_in(skill_dir)
        for rel in actual:
            if rel not in hashes:
                errs.append(f"{name}: files_sha256 漏了文件 {rel}")
                continue
            got = sha256_of(os.path.join(skill_dir, rel))
            if got != hashes[rel]:
                errs.append(f"{name}: 文件 {rel} 的 sha256 与实际不符"
                            f"（manifest {hashes[rel][:12]}… / 实际 {got[:12]}…）")
        for rel in hashes:
            if rel not in actual:
                errs.append(f"{name}: files_sha256 里有不存在的文件 {rel}")
    return errs


def collect(skills_dir: str) -> list[str]:
    if not os.path.isdir(skills_dir):
        return [f"技能目录不存在：{skills_dir}"]
    dirs = sorted(d for d in os.listdir(skills_dir)
                  if os.path.isdir(os.path.join(skills_dir, d)) and not d.startswith("."))
    if not dirs:
        return ["skills/ 下没有任何技能"]
    errs: list[str] = []
    for name in dirs:
        errs.extend(validate_skill(os.path.join(skills_dir, name)))
    ids = {}
    for name in dirs:
        mpath = os.path.join(skills_dir, name, MANIFEST)
        if not os.path.isfile(mpath):
            continue
        try:
            with open(mpath, encoding="utf-8") as fh:
                sid = (json.load(fh) or {}).get("id")
        except (OSError, ValueError):
            continue
        if sid in ids:
            errs.append(f"{name}: id 与 {ids[sid]} 重复")
        ids[sid] = name
    return errs


def main() -> int:
    ap = argparse.ArgumentParser(description="校验 skills/*/skill.json")
    ap.add_argument("--root", default=SKILLS_DIR)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    errs = collect(args.root)
    if args.json:
        print(json.dumps({"ok": not errs, "errors": errs},
                         ensure_ascii=False, indent=2))
    elif errs:
        for e in errs:
            print("FAIL " + e)
    else:
        n = len([d for d in os.listdir(args.root)
                 if os.path.isdir(os.path.join(args.root, d)) and not d.startswith(".")])
        print("OK 技能注册表通过：%d 个技能" % n)
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
