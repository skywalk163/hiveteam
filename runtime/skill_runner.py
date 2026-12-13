#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""技能运行时（T-0822）。

一件执行 = 输入校验 → 工具白名单 → 执行 → 输出 schema 校验 → 证据包。
任一步失败就地停下，不"继续跑完再说"。技能的可执行规格取 `skill.json` 的
`evidence.verify`（v0 不引入第二套命令定义，避免又一份会漂移的权威）。

失败分类（固定六类，每类给一句"下一步做什么"）：
    input_invalid   入参不合 inputs schema
    tool_denied     命令或可执行文件不在 required_tools 白名单
    tool_failed     命令非零退出
    output_invalid  输出不合 outputs schema
    timeout         超时
    internal        运行时自身异常

证据包（evidence.json）：命令、退出码、stdout/stderr 的 sha256、产物文件哈希。
`sig` 口径与项目 D8 一致：默认 `sha256("dry-run:<who>")` 占位，不假装是真实签名。

    python3 runtime/skill_runner.py --skill skills/contract-event-check --selftest
    python3 runtime/skill_runner.py --skill ... --run --out results/T-xxxx
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL_WHITELIST = {"python3", "pytest", "node", "bash", "git"}
NETWORK_TOOLS = {"curl", "wget", "ssh", "scp", "nc", "ftp"}

FAILURES = {
    "input_invalid": "改调用方入参：按 skill.json 的 inputs 补齐必填字段",
    "tool_denied": "改技能声明或换工具：required_tools 之外的命令一律不执行",
    "tool_failed": "看 evidence.json 的 stderr 摘要定位命令失败原因，修完重跑",
    "output_invalid": "技能输出不合 outputs schema：修技能实现，不要放宽 schema",
    "timeout": "给命令加超时预算或拆小步骤；不要用重试掩盖慢",
    "internal": "运行时自身异常：保留 evidence 并报缺陷，不要重试覆盖",
}


class SkillFailure(Exception):
    def __init__(self, kind: str, detail: str):
        assert kind in FAILURES, kind
        self.kind = kind
        self.detail = detail
        super().__init__(f"{kind}: {detail}")

    def next_step(self) -> str:
        return FAILURES[self.kind]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_manifest(skill_dir: Path) -> dict:
    p = skill_dir / "skill.json"
    if not p.is_file():
        raise SkillFailure("input_invalid", f"{skill_dir} 没有 skill.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SkillFailure("input_invalid", f"manifest 不是合法 JSON：{exc}")
    if not isinstance(data, dict) or not data.get("id"):
        raise SkillFailure("input_invalid", "manifest 缺少 id")
    return data


def _type_ok(value, want: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
    }.get(want, True)


def check_schema(data, schema: dict, where: str) -> list[str]:
    """够用的 JSON Schema 子集：type / required / properties。不引第三方库。"""
    errs: list[str] = []
    if not isinstance(schema, dict):
        return [f"{where}: schema 不是对象"]
    want = schema.get("type")
    if want and not _type_ok(data, want):
        return [f"{where}: 期望 {want}，实际 {type(data).__name__}"]
    if want == "object" or isinstance(data, dict):
        for key in schema.get("required") or []:
            if not isinstance(data, dict) or key not in data:
                errs.append(f"{where}: 缺必填字段 {key}")
        for key, sub in (schema.get("properties") or {}).items():
            if isinstance(data, dict) and key in data:
                errs.extend(check_schema(data[key], sub, f"{where}.{key}"))
    if want == "array" and isinstance(data, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, item in enumerate(data):
                errs.extend(check_schema(item, items, f"{where}[{i}]"))
    return errs


def allowed_tools(manifest: dict) -> set[str]:
    declared = set(manifest.get("required_tools") or [])
    if set(manifest.get("required_tools") or []) & NETWORK_TOOLS:
        raise SkillFailure("tool_denied",
                           f"required_tools 含联网工具：{sorted(declared & NETWORK_TOOLS)}")
    denied = declared - TOOL_WHITELIST
    if denied:
        raise SkillFailure("tool_denied",
                           f"required_tools 越出白名单：{sorted(denied)}")
    return declared


def split_commands(cmd: str) -> list[str]:
    """按 ; && || | 换行 切命令，但**引号里的分隔符不算**。

    踩过的坑：`python3 -c "import sys; sys.exit(3)"` 用 `cmd.split(";")` 会被切碎，
    于是明明合法的命令被报成"无法解析"。这里手写扫描，引号内的分号原样保留。
    """
    parts, buf, i, n, quote = [], [], 0, len(cmd), None
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if cmd.startswith("&&", i) or cmd.startswith("||", i):
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in ";\n|":
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if quote:
        raise SkillFailure("input_invalid", f"命令引号不闭合：{cmd}")
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def check_command(cmd: str, allowed: set[str]) -> list[str]:
    """每个子命令的第一个词都必须在白名单里；联网工具一律拒。"""
    import shlex
    errs = []
    for part in split_commands(cmd):
        try:
            words = shlex.split(part)
        except ValueError as exc:
            errs.append(f"命令无法解析：{part}（{exc}）")
            continue
        if not words:
            continue
        prog = os.path.basename(words[0])
        if prog in NETWORK_TOOLS:
            errs.append(f"联网工具一律拒绝：{prog}（{part}）")
        elif prog not in allowed:
            errs.append(f"命令不在 required_tools 里：{prog}（{part}）")
    return errs


def run_one(cmd: str, cwd: Path, timeout: float) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(cmd, shell=True, cwd=str(cwd), capture_output=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SkillFailure("timeout", f"{cmd} 超过 {timeout}s")
    out, err = proc.stdout or b"", proc.stderr or b""
    return {"cmd": cmd, "exit_code": proc.returncode,
            "stdout_sha256": sha256_bytes(out), "stderr_sha256": sha256_bytes(err),
            "stdout_tail": out.decode("utf-8", "replace")[-800:],
            "stderr_tail": err.decode("utf-8", "replace")[-800:],
            "duration_s": round(time.time() - started, 3)}


def artifact_hashes(paths) -> dict:
    out = {}
    for p in paths or []:
        path = Path(p)
        if path.is_file():
            out[str(p)] = sha256_bytes(path.read_bytes())
    return out


def sig_for(who: str) -> str:
    return "sha256:" + sha256_bytes(f"dry-run:{who}".encode())[:40]


def run_skill(skill_dir: Path, inputs: dict | None = None, *,
              timeout: float = 120.0, runner: str = "runner",
              artifact_paths=None) -> dict:
    manifest = load_manifest(skill_dir)
    inputs = {} if inputs is None else inputs
    errs = check_schema(inputs, manifest.get("inputs") or {}, "inputs")
    if errs:
        raise SkillFailure("input_invalid", "；".join(errs))
    allowed = allowed_tools(manifest)
    cmds = list((manifest.get("evidence") or {}).get("verify") or [])
    if not cmds:
        raise SkillFailure("input_invalid", "manifest.evidence.verify 为空，没有可执行规格")
    for cmd in cmds:
        denied = check_command(cmd, allowed)
        if denied:
            raise SkillFailure("tool_denied", "；".join(denied))

    steps = []
    for cmd in cmds:
        step = run_one(cmd, ROOT, timeout)
        steps.append(step)
        if step["exit_code"] != 0:
            detail = f"{cmd} 退出 {step['exit_code']}；stderr: {step['stderr_tail'][-300:]}"
            raise SkillFailure("tool_failed", detail)

    output = {"ok": True, "checks": [{"cmd": s["cmd"], "exit_code": s["exit_code"]}
                                     for s in steps]}
    errs = check_schema(output, manifest.get("outputs") or {}, "outputs")
    if errs:
        raise SkillFailure("output_invalid", "；".join(errs))

    return {
        "skill": {"id": manifest.get("id"), "version": str(manifest.get("version")),
                  "hash": sha256_bytes((skill_dir / "skill.json").read_bytes())[:12]},
        "inputs_sha256": sha256_bytes(json.dumps(inputs, sort_keys=True,
                                                ensure_ascii=False).encode()),
        "output": output,
        "steps": steps,
        "artifacts": artifact_hashes(artifact_paths),
        "idem": f"skill.used:{manifest.get('id')}:{manifest.get('version')}:1",
        "actor": {"kind": "agent", "name": runner},
        "sig": sig_for(runner),
        "sig_mode": "dry-run",
    }


def to_skill_used_event(pack: dict, *, room: str = "", card: str = "") -> dict:
    """把证据包压成 `skill.used` 事件体。

    **v0 明确不投递**：契约里 45003 的 content.event 只有 debate.* 这几型
    （见 docs/事件映射契约.md §0），skill.used 不在白名单。硬发会被 relay 丢掉，
    还让人以为"已经播出去了"。所以这里如实标 `relay: false` 并写清缺哪一步，
    扩契约是另一张卡的事。
    """
    return {
        "kind": 45003,
        "content": {
            "event": "skill.used",
            "skill": (pack.get("skill") or {}).get("id"),
            "version": (pack.get("skill") or {}).get("version"),
            "inputs_sha256": pack.get("inputs_sha256"),
            "artifacts": pack.get("artifacts") or {},
            "steps": [{"cmd": s.get("cmd"), "exit_code": s.get("exit_code"),
                       "stdout_sha256": s.get("stdout_sha256")}
                      for s in pack.get("steps") or []],
            "idem": pack.get("idem"),
            "sig": pack.get("sig"),
            "sig_mode": pack.get("sig_mode"),
        },
        "actor": pack.get("actor") or {},
        "room": room,
        "card": card,
        "relay": False,
        "relay_blocker": ("content.event=skill.used 未进契约白名单：需另开卡扩 "
                          "contracts/debate.schema.json 与 docs/事件映射契约.md"),
    }


def verify_evidence(pack: dict) -> list[str]:
    """复核证据包：重算产物哈希，对不上就失败。命令输出哈希只能比对记录本身。"""
    errs = []
    for path, want in (pack.get("artifacts") or {}).items():
        p = Path(path)
        if not p.is_file():
            errs.append(f"证据里的产物不见了：{path}")
        elif sha256_bytes(p.read_bytes()) != want:
            errs.append(f"产物哈希不符：{path}")
    if not pack.get("steps"):
        errs.append("证据包没有执行步骤")
    for k in ("skill", "idem", "sig"):
        if not pack.get(k):
            errs.append(f"证据包缺 {k}")
    return errs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="技能运行时（输入校验→白名单→执行→证据包）")
    ap.add_argument("--skill", required=True, help="技能目录，如 skills/contract-event-check")
    ap.add_argument("--inputs", default="{}", help="JSON 入参")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--out", default="", help="证据包输出目录（写 evidence.json）")
    ap.add_argument("--selftest", action="store_true", help="只校验 manifest/命令/入参，不执行")
    args = ap.parse_args(argv)
    skill_dir = Path(args.skill)
    if not skill_dir.is_absolute():
        skill_dir = (Path.cwd() / skill_dir).resolve()

    try:
        if args.selftest:
            manifest = load_manifest(skill_dir)
            allowed = allowed_tools(manifest)
            cmds = (manifest.get("evidence") or {}).get("verify") or []
            errs = []
            for c in cmds:
                errs.extend(check_command(c, allowed))
            check_schema({}, manifest.get("inputs") or {}, "inputs")
            if errs:
                raise SkillFailure("tool_denied", "；".join(errs))
            print(f"OK  {manifest['id']}@{manifest.get('version')}："
                  f"{len(cmds)} 条命令、白名单 {sorted(allowed)}")
            return 0
        try:
            inputs = json.loads(args.inputs)
        except ValueError as exc:
            raise SkillFailure("input_invalid", f"--inputs 不是 JSON：{exc}")
        pack = run_skill(skill_dir, inputs, timeout=args.timeout)
        if args.out:
            out = Path(args.out)
            out.mkdir(parents=True, exist_ok=True)
            (out / "evidence.json").write_text(
                json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"证据包：{out / 'evidence.json'}")
        errs = verify_evidence(pack)
        if errs:
            raise SkillFailure("internal", "；".join(errs))
        print(f"OK  {pack['skill']['id']}@{pack['skill']['version']} 跑通，"
              f"{len(pack['steps'])} 步")
        return 0
    except SkillFailure as exc:
        print(f"FAIL {exc.kind}: {exc.detail}", file=sys.stderr)
        print(f"下一步：{exc.next_step()}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
