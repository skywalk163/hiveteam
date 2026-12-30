#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外网 Agent 网关运维 CLI（FDE v0.7 / T-1623）。

子命令::

  token-hash            从 stdin 读明文 token，输出 tokens 文件行（sha256 摘要，不回显明文）
  tokens list           列 tokens 文件（只显示摘要前缀，不显示明文/完整摘要）
  submissions list      列外网收件箱提交
  submissions show ID   查看单条提交元数据
  submissions export ID --out FILE   导出 zip，并校验 manifest sha256/size
  review accept ID      本地文件模式或 HTTP admin 模式审核通过
  review reject ID      同上，拒绝

纯标准库。所有输出均不包含明文 token。
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import agent_gateway as gw  # noqa: E402

TOKENS_FILE_ENV = gw.TOKENS_FILE_ENV
URL_ENV = "HIVE_AGENT_URL"
TOKEN_ENV = "HIVE_AGENT_TOKEN"


class CliError(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = int(code)


def _emit(obj, as_json=False, human=""):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    elif human:
        print(human)
    else:
        print(json.dumps(obj, ensure_ascii=False))


def _read_stdin_token() -> str:
    if sys.stdin.isatty():
        try:
            token = getpass.getpass("Token (input hidden): ")
        except (EOFError, KeyboardInterrupt):
            raise CliError("未读取到 token", 2)
    else:
        token = sys.stdin.readline()
    token = token.strip()
    if not token:
        raise CliError("stdin 未提供 token", 2)
    return token


def cmd_token_hash(args) -> int:
    token = _read_stdin_token()
    agent = str(args.agent or "").strip()
    if not gw.AGENT_ID_RE.fullmatch(agent):
        raise CliError("agent 名称不合法（字母数字下划线点横线）", 2)
    scope = str(args.scope or "agent").strip()
    if not scope:
        raise CliError("scope 不能为空", 2)
    try:
        quota = int(args.quota)
    except ValueError:
        raise CliError("quota 必须是整数", 2)
    if quota < 0:
        raise CliError("quota 必须 ≥ 0", 2)
    digest = gw.sha256_hex(token)
    line = f"{agent}:{digest}:{scope}:{quota}"
    if args.expires_at:
        if gw.parse_iso(args.expires_at) is None:
            raise CliError("expires-at 必须是 unix 秒或 ISO8601", 2)
        line += f":{args.expires_at}"
    if args.append:
        p = Path(args.append)
        p.parent.mkdir(parents=True, exist_ok=True)
        need_nl = False
        try:
            if p.exists() and p.stat().st_size > 0:
                with p.open("rb") as fh:
                    fh.seek(-1, os.SEEK_END)
                    need_nl = fh.read(1) not in (b"\n", b"\r")
        except OSError:
            need_nl = False
        with p.open("a", encoding="utf-8") as fh:
            if need_nl:
                fh.write("\n")
            fh.write(line + "\n")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    print(line)
    return 0


def _resolve_tokens_file(args) -> Path:
    p = getattr(args, "tokens_file", None) or os.environ.get(TOKENS_FILE_ENV, "")
    if not p:
        raise CliError("未指定 tokens 文件（--tokens-file 或 HIVE_AGENT_TOKENS_FILE）", 2)
    return Path(p)


def cmd_tokens_list(args) -> int:
    tf = _resolve_tokens_file(args)
    if not tf.is_file():
        raise CliError(f"tokens 文件不存在: {tf}", 2)
    entries = gw.load_tokens(tokens_file=tf)
    rows = []
    for e in entries:
        rows.append({
            "agent_id": e["agent_id"],
            "digest_prefix": e["digest"][:8] + "…",
            "scopes": sorted(e["scopes"]),
            "quota_per_min": e["quota_per_min"],
            "expires_at": gw.iso_time(e["expires_at"]) if e["expires_at"] else "",
            "expired": bool(e["expired"]),
        })
    if args.json:
        _emit(rows, as_json=True)
        return 0
    if not rows:
        print("(no tokens)")
        return 0
    print("agent_id\tdigest\tscopes\tquota_per_min\texpires_at\texpired")
    for r in rows:
        print("\t".join([
            r["agent_id"], r["digest_prefix"], ",".join(r["scopes"]),
            str(r["quota_per_min"]), r["expires_at"] or "-",
            "yes" if r["expired"] else "no",
        ]))
    return 0


def _runtime_arg(args):
    return getattr(args, "runtime_dir", None) or None


def cmd_submissions_list(args) -> int:
    status = str(getattr(args, "status", "") or "").strip()
    if status and status not in gw.SUBMISSION_STATUSES:
        raise CliError("未知 status: " + status, 2)
    rows = gw.list_submission_metas(_runtime_arg(args), status=status or None)
    card = str(getattr(args, "card", "") or "").strip()
    if card:
        rows = [r for r in rows if str(r.get("card_id") or "") == card]
    rows.sort(key=lambda r: (str(r.get("created_at") or ""),
                             str(r.get("submission_id") or "")), reverse=True)
    if args.json:
        _emit(rows, as_json=True)
        return 0
    if not rows:
        print("(no submissions)")
        return 0
    print("submission_id\tcard_id\tagent_id\tstatus\tsize\tcreated_at")
    for r in rows:
        print("\t".join([
            str(r.get("submission_id") or ""), str(r.get("card_id") or ""),
            str(r.get("agent_id") or ""), str(r.get("status") or ""),
            str(r.get("size") or 0), str(r.get("created_at") or ""),
        ]))
    return 0


def cmd_submissions_show(args) -> int:
    meta = gw.load_submission_meta(args.submission_id, _runtime_arg(args))
    if not meta:
        raise CliError("提交不存在: " + str(args.submission_id), 1)
    if args.json:
        _emit(meta, as_json=True)
    else:
        print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


def cmd_submissions_export(args) -> int:
    sid = str(args.submission_id or "")
    meta = gw.load_submission_meta(sid, _runtime_arg(args))
    if not meta:
        raise CliError("提交不存在: " + sid, 1)
    zip_path, _meta_path = gw.submission_paths(sid, _runtime_arg(args))
    try:
        data = zip_path.read_bytes()
    except OSError:
        raise CliError("提交包文件不存在: " + sid, 1)
    expected_sha = str(meta.get("sha256") or "").lower()
    actual_sha = gw.sha256_hex(data)
    if actual_sha != expected_sha:
        raise CliError("manifest sha256 校验失败，拒绝导出", 1)
    if int(meta.get("size") or -1) != len(data):
        raise CliError("manifest size 校验失败，拒绝导出", 1)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + f".tmp.{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, out)
    msg = f"exported {sid} -> {out} ({len(data)} bytes, sha256 ok)"
    if args.json:
        _emit({"ok": True, "submission_id": sid, "out": str(out),
               "size": len(data), "sha256": actual_sha}, as_json=True)
    else:
        print(msg)
    return 0


def _read_plain_token(args) -> str:
    tf = getattr(args, "token_file", None)
    if tf:
        try:
            for line in Path(tf).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    return line[7:].strip() if line.lower().startswith("bearer ") else line
        except OSError:
            raise CliError("无法读取 token 文件", 2)
        raise CliError("token 文件为空", 2)
    tok = (os.environ.get(TOKEN_ENV) or "").strip()
    if not tok:
        raise CliError("HTTP 模式需要 --token-file 或 HIVE_AGENT_TOKEN", 2)
    return tok


def _http_post_json(url: str, token: str, payload: dict, timeout=15) -> tuple:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"error": "http_" + str(exc.code), "raw": raw[:200]}
        return exc.code, data
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise CliError("无法连接网关: " + gw.redact_text(str(getattr(exc, "reason", exc))), 2)


def cmd_review(args, action: str) -> int:
    sid = str(args.submission_id or "").strip()
    note = str(getattr(args, "note", "") or "")
    url = str(getattr(args, "url", "") or os.environ.get(URL_ENV, "") or "").strip()
    if url:
        token = _read_plain_token(args)
        endpoint = url.rstrip("/") + f"/api/agent/admin/submissions/{sid}/{action}"
        status, data = _http_post_json(endpoint, token, {"note": note})
        if status != 200 or not (isinstance(data, dict) and data.get("ok")):
            err = data.get("error") if isinstance(data, dict) else "unknown"
            raise CliError(f"HTTP 审核失败 ({status}): {gw.redact_text(str(err))}", 1)
        sub = data.get("submission") if isinstance(data, dict) else None
        if args.json:
            _emit({"ok": True, "mode": "http", "status": status,
                   "submission": sub}, as_json=True)
        else:
            print(f"{action} ok: {sid} -> {sub.get('status') if isinstance(sub, dict) else '?'}")
        return 0
    admin_id = str(getattr(args, "admin", "") or "cli-admin")
    try:
        meta = gw.review_submission(sid, action, admin_id, note=note,
                                    runtime_dir=_runtime_arg(args))
    except gw.GatewayError as exc:
        raise CliError(f"审核失败: {exc.status} {exc.error}"
                       + (f" ({exc.detail})" if exc.detail else ""), 1)
    if args.json:
        _emit({"ok": True, "mode": "local", "submission": meta}, as_json=True)
    else:
        print(f"{action} ok: {sid} -> {meta.get('status')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent_gateway_cli.py",
                                description="外网 Agent 网关运维 CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    th = sub.add_parser("token-hash", help="stdin 读明文 token，输出 tokens 文件行")
    th.add_argument("--agent", default="external-agent")
    th.add_argument("--scope", default="agent")
    th.add_argument("--quota", default="60")
    th.add_argument("--expires-at", default="")
    th.add_argument("--append", default="", help="追加写入 tokens 文件（chmod 600）")
    th.set_defaults(func=cmd_token_hash)

    tok = sub.add_parser("tokens", help="tokens 文件管理")
    tok_sub = tok.add_subparsers(dest="tokens_cmd", required=True)
    tl = tok_sub.add_parser("list", help="列 tokens（只显示摘要前缀）")
    tl.add_argument("--tokens-file", default="")
    tl.add_argument("--json", action="store_true")
    tl.set_defaults(func=cmd_tokens_list)

    subs = sub.add_parser("submissions", help="外网收件箱提交")
    subs_sub = subs.add_subparsers(dest="subs_cmd", required=True)
    sl = subs_sub.add_parser("list")
    sl.add_argument("--runtime-dir", default="")
    sl.add_argument("--status", default="")
    sl.add_argument("--card", default="")
    sl.add_argument("--json", action="store_true")
    sl.set_defaults(func=cmd_submissions_list)
    ss = subs_sub.add_parser("show")
    ss.add_argument("submission_id")
    ss.add_argument("--runtime-dir", default="")
    ss.add_argument("--json", action="store_true")
    ss.set_defaults(func=cmd_submissions_show)
    se = subs_sub.add_parser("export")
    se.add_argument("submission_id")
    se.add_argument("--out", required=True)
    se.add_argument("--runtime-dir", default="")
    se.add_argument("--json", action="store_true")
    se.set_defaults(func=cmd_submissions_export)

    rev = sub.add_parser("review", help="审核提交（本地文件或 HTTP admin 模式）")
    rev_sub = rev.add_subparsers(dest="review_action", required=True)
    for action in ("accept", "reject"):
        rp = rev_sub.add_parser(action)
        rp.add_argument("submission_id")
        rp.add_argument("--note", default="")
        rp.add_argument("--runtime-dir", default="")
        rp.add_argument("--admin", default="cli-admin")
        rp.add_argument("--url", default="")
        rp.add_argument("--token-file", default="")
        rp.add_argument("--json", action="store_true")
        rp.set_defaults(func=lambda a, act=action: cmd_review(a, act))
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except CliError as exc:
        print("错误: " + gw.redact_text(str(exc)), file=sys.stderr)
        return int(exc.code)
    except gw.GatewayError as exc:
        print(f"错误: {exc.status} {exc.error} {gw.redact_text(exc.detail)}".strip(),
              file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
