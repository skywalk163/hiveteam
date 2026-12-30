#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外网 Agent 示例客户端（仅 Python 标准库，不依赖 hive/gitea）。

用法示例：
    export HIVE_AGENT_URL="https://gateway.example/api"
    export HIVE_AGENT_TOKEN="<个人令牌，由管理员单独下发>"
    export HIVE_AGENT_ID="demo-agent"   # 必须与令牌绑定的 agent_id 一致
    python agent_demo_client.py tasks --state ready
    python agent_demo_client.py reserve T-1234 --ttl 300
    python agent_demo_client.py submit --card T-1234 --patch fix.patch --message "修复问题"
    python agent_demo_client.py status
    python agent_demo_client.py status sub_xxxxxxxx

注意：令牌只从环境变量读取，脚本内不保存任何密钥；打印与报错均做脱敏。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

DEFAULT_TIMEOUT = 30
DEFAULT_BASE = "main"
DEFAULT_AGENT = "external-agent"
URL_ENV = "HIVE_AGENT_URL"
TOKEN_ENV = "HIVE_AGENT_TOKEN"
AGENT_ENV = "HIVE_AGENT_ID"

_BEARER_RE = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+")


class ClientError(Exception):
    """客户端可预期错误：带机器可读 code 与面向用户的清晰提示。"""

    def __init__(self, code, message, *, status=0, detail="", hint=""):
        super().__init__(message)
        self.code = str(code or "error")
        self.message = str(message or "")
        self.status = int(status or 0)
        self.detail = str(detail or "")
        self.hint = str(hint or "")

    def render(self):
        head = "错误[%s]" % self.code
        if self.status:
            head += " HTTP %s" % self.status
        text = "%s: %s" % (head, self.message)
        if self.detail and self.detail not in self.message:
            text += "（%s）" % self.detail
        if self.hint:
            text += "\n提示: " + self.hint
        return text


class ApiError(ClientError):
    """网关返回非 2xx 时的错误。"""

    def __init__(self, status, error, detail="", message=""):
        hint = _status_hint(int(status), str(error or ""))
        text = message or (str(error or "request_failed"))
        if detail:
            text = "%s: %s" % (text, detail)
        super().__init__(error or ("http_%s" % status), text, status=status,
                         detail=detail, hint=hint)


class NetworkError(ClientError):
    def __init__(self, message):
        super().__init__(
            "network_error", message,
            hint="请检查 HIVE_AGENT_URL、网络连通性与代理设置；外网环境只需访问网关，不要直连 hive/gitea。",
        )


def _status_hint(status, error=""):
    if status == 401:
        return "令牌缺失、无效或已过期，请检查环境变量 %s 是否配置正确。" % TOKEN_ENV
    if status == 403:
        return "令牌 scope 不足或 X-Hive-Agent 与令牌身份不一致，请检查授权范围与 --agent/%s。" % AGENT_ENV
    if status == 409:
        return "状态冲突（例如任务已被预约或提交状态已变化），请先执行 status 查看后再试。"
    if status == 413:
        return "请求体超过网关上限；请缩小补丁，大文件改用 artifact 指针/OpenI 链接提交。"
    if status == 429:
        return "触发限流，请降低调用频率稍后重试。"
    if status == 400:
        return "请求参数或提交包不符合要求，请对照错误码检查后重试。"
    return ""


def redact_text(text, token=""):
    value = str(text or "")
    if token:
        value = value.replace(str(token), "***")
    return _BEARER_RE.sub("Bearer ***", value)


def sanitize(obj, token=""):
    if isinstance(obj, str):
        return redact_text(obj, token)
    if isinstance(obj, dict):
        return {k: sanitize(v, token) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v, token) for v in obj]
    return obj


def _wire_header(value):
    """把 UTF-8 文本编码成可放进 HTTP header 的 latin-1 字符串。"""
    return str(value or "").encode("utf-8").decode("latin-1")


class UrllibTransport:
    """默认网络实现：仅依赖 stdlib urllib。"""

    def request(self, method, url, headers=None, body=None, timeout=DEFAULT_TIMEOUT):
        req = urllib.request.Request(
            url, data=body, headers=dict(headers or {}), method=str(method or "GET").upper()
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return int(resp.getcode() or 0), dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            try:
                data = exc.read()
            except Exception:  # noqa: BLE001
                data = b""
            hdrs = dict(exc.headers.items()) if exc.headers else {}
            return int(exc.code), hdrs, data
        except urllib.error.URLError as exc:
            raise NetworkError("无法连接网关: %s" % (exc.reason,)) from None
        except (TimeoutError, OSError) as exc:
            raise NetworkError("无法连接网关: %s" % (exc,)) from None
        except ValueError as exc:
            raise NetworkError("无效的网关地址或请求: %s" % (exc,)) from None


class AgentClient:
    def __init__(self, base_url="", token="", *, transport=None, timeout=DEFAULT_TIMEOUT,
                 agent_id=""):
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.token = str(token or "")
        self.transport = transport or UrllibTransport()
        self.timeout = int(timeout or DEFAULT_TIMEOUT)
        self.agent_id = str(agent_id or "").strip()

    def _headers(self, extra=None):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        headers.update(extra or {})
        return headers

    def request(self, method, path, *, query=None, headers=None, body=None,
                return_raw=False):
        if not self.base_url:
            raise ClientError("config_error", "缺少环境变量 %s（网关基础地址）" % URL_ENV,
                              hint="例如: export %s=\"https://gateway.example\"" % URL_ENV)
        if not self.token:
            raise ClientError("config_error", "缺少环境变量 %s（个人访问令牌）" % TOKEN_ENV,
                              hint="请向管理员申请令牌并通过环境变量注入，不要写进脚本或仓库。")
        url = self.base_url + path
        if query:
            clean = {k: v for k, v in query.items() if v not in (None, "")}
            if clean:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean)
        hdrs = self._headers(headers)
        try:
            status, resp_headers, data = self.transport.request(
                method.upper(), url, hdrs, body, self.timeout
            )
        except ClientError as exc:
            exc.message = redact_text(exc.message, self.token)
            exc.detail = redact_text(exc.detail, self.token)
            if exc.hint:
                exc.hint = redact_text(exc.hint, self.token)
            raise
        except Exception as exc:  # noqa: BLE001
            raise NetworkError(redact_text("请求 %s 失败: %s" % (url, exc), self.token)) from None
        data = data if isinstance(data, (bytes, bytearray)) else str(data or "").encode("utf-8")
        if int(status) >= 400:
            err_code, detail = "http_%s" % status, ""
            try:
                obj = json.loads(data.decode("utf-8"))
                if isinstance(obj, dict):
                    err_code = str(obj.get("error") or err_code)
                    detail = str(obj.get("detail") or "")
            except (ValueError, UnicodeDecodeError):
                detail = data.decode("utf-8", "replace")[:300]
            raise ApiError(int(status), err_code,
                           detail=redact_text(detail, self.token))
        if return_raw:
            return int(status), dict(resp_headers or {}), bytes(data)
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ClientError("bad_response", "网关返回了非 JSON 响应",
                              status=int(status), detail=redact_text(
                                  data.decode("utf-8", "replace")[:200], self.token))
        if not isinstance(obj, dict):
            raise ClientError("bad_response", "网关返回的 JSON 不是对象", status=int(status))
        return obj

    def list_tasks(self, state="ready", series="", limit=None, offset=None):
        q = {"state": state or "ready"}
        if series:
            q["series"] = series
        if limit is not None:
            q["limit"] = str(int(limit))
        if offset is not None:
            q["offset"] = str(int(offset))
        return self.request("GET", "/api/agent/tasks", query=q)

    def reserve(self, card_id, ttl_seconds=None, *, cancel=False):
        cid = urllib.parse.quote(str(card_id or "").strip(), safe="")
        if cancel:
            body = {}
            if ttl_seconds is not None:
                body["ttl_seconds"] = int(ttl_seconds)
            raw = json.dumps(body).encode("utf-8")
            return self.request(
                "POST", "/api/agent/tasks/%s/reserve/cancel" % cid,
                headers={"Content-Type": "application/json"}, body=raw,
            )
        body = {}
        if ttl_seconds is not None:
            body["ttl_seconds"] = int(ttl_seconds)
        raw = json.dumps(body).encode("utf-8")
        return self.request(
            "POST", "/api/agent/tasks/%s/reserve" % cid,
            headers={"Content-Type": "application/json"}, body=raw,
        )

    def submit(self, card_id, data, *, agent_id, base, message):
        sha = hashlib.sha256(data).hexdigest()
        headers = {
            "Content-Type": "application/zip",
            "X-Hive-Card": _wire_header(card_id),
            "X-Hive-Agent": _wire_header(agent_id),
            "X-Hive-Base": _wire_header(base),
            "X-Hive-Sha256": sha,
            "X-Hive-Message": _wire_header(message),
        }
        status, resp_headers, raw = self.request(
            "POST", "/api/agent/submissions", headers=headers, body=data, return_raw=True
        )
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ClientError("bad_response", "提交响应不是合法 JSON", status=status)
        obj["_http_status"] = status
        replayed_hdr = ""
        for k, v in (resp_headers or {}).items():
            if str(k).lower() == "idempotent-replayed":
                replayed_hdr = str(v)
        if replayed_hdr and "replayed" not in obj:
            obj["replayed"] = replayed_hdr.lower() == "true"
        return obj

    def submission(self, submission_id):
        sid = urllib.parse.quote(str(submission_id or "").strip(), safe="")
        return self.request("GET", "/api/agent/submissions/%s" % sid)

    def list_submissions(self, card="", status="", limit=None):
        q = {}
        if card:
            q["card"] = card
        if status:
            q["status"] = status
        if limit is not None:
            q["limit"] = str(int(limit))
        return self.request("GET", "/api/agent/submissions", query=q)

    def list_reservations(self):
        return self.request("GET", "/api/agent/reservations")


def build_submission_zip(*, bundle=None, patch=None):
    """把 git bundle / unified patch 打包成网关要求的 zip；已是 zip 则原样透传。"""
    if bool(bundle) == bool(patch):
        raise ClientError("usage_error", "必须且只能指定 --bundle 或 --patch 之一")
    path = Path(bundle or patch)
    if not path.is_file():
        raise ClientError("file_error", "提交文件不存在: %s" % path)
    raw = path.read_bytes()
    if not raw:
        raise ClientError("file_error", "提交文件为空: %s" % path.name)
    if zipfile.is_zipfile(io.BytesIO(raw)):
        return raw
    buf = io.BytesIO()
    if bundle:
        if not (raw.startswith(b"# v2 git bundle") or raw.startswith(b"# v3 git bundle")):
            raise ClientError("bad_bundle", "不是合法的 git bundle 文件: %s" % path.name,
                              hint="请用 git bundle create 生成 bundle，或改用 --patch。")
        name = path.name if path.name.lower().endswith(".bundle") else "submission.bundle"
    else:
        name = path.name if path.suffix.lower() in (".patch", ".diff") else "change.patch"
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, raw)
    return buf.getvalue()


def _emit(stream, text, token=""):
    stream.write(redact_text(text, token))
    if not str(text).endswith("\n"):
        stream.write("\n")


def _print_tasks(obj, token, as_json, out):
    if as_json:
        _emit(out, json.dumps(sanitize(obj, token), ensure_ascii=False, indent=2), token)
        return
    rows = obj.get("tasks") if isinstance(obj, dict) else None
    rows = rows if isinstance(rows, list) else []
    _emit(out, "任务列表: 共 %s 个（本次返回 %s 个）" % (
        obj.get("total", len(rows)) if isinstance(obj, dict) else len(rows), len(rows)), token)
    if not rows:
        _emit(out, "（暂无可见的 ready 任务）", token)
        return
    for task in rows:
        if not isinstance(task, dict):
            continue
        _emit(out, "- %s [%s] %s" % (
            task.get("id", ""), task.get("state_label", ""), task.get("title", "")), token)


def _print_reservation(obj, token, as_json, out):
    if as_json:
        _emit(out, json.dumps(sanitize(obj, token), ensure_ascii=False, indent=2), token)
        return
    rec = obj.get("reservation") if isinstance(obj, dict) else None
    rec = rec if isinstance(rec, dict) else {}
    _emit(out, "已预约 %s: reservation_id=%s status=%s expires_at=%s" % (
        rec.get("card_id", ""), rec.get("reservation_id", ""),
        rec.get("status", ""), rec.get("expires_at", "")), token)


def _print_submit(obj, token, as_json, out):
    if as_json:
        _emit(out, json.dumps(sanitize(obj, token), ensure_ascii=False, indent=2), token)
        return
    sub = obj.get("submission") if isinstance(obj, dict) else None
    sub = sub if isinstance(sub, dict) else {}
    replayed = bool(obj.get("replayed")) if isinstance(obj, dict) else False
    _emit(out, "提交%s: submission_id=%s status=%s card=%s sha256=%s" % (
        "重放（幂等）" if replayed else "成功",
        obj.get("submission_id", sub.get("submission_id", "")),
        obj.get("status", sub.get("status", "")),
        sub.get("card_id", ""), sub.get("sha256", "")), token)


def _print_status(obj, token, as_json, out, *, kind="status"):
    if as_json:
        _emit(out, json.dumps(sanitize(obj, token), ensure_ascii=False, indent=2), token)
        return
    if kind == "submission" and isinstance(obj, dict) and isinstance(obj.get("submission"), dict):
        sub = obj["submission"]
        _emit(out, "提交 %s: status=%s card=%s agent=%s size=%s created=%s updated=%s" % (
            sub.get("submission_id", ""), sub.get("status", ""), sub.get("card_id", ""),
            sub.get("agent_id", ""), sub.get("size", ""), sub.get("created_at", ""),
            sub.get("updated_at", "")), token)
        return
    if kind == "reservations":
        rows = obj.get("reservations") if isinstance(obj, dict) else []
        rows = rows if isinstance(rows, list) else []
        _emit(out, "预约列表: %s 条" % len(rows), token)
        if not rows:
            _emit(out, "（暂无有效预约）", token)
        for rec in rows:
            if isinstance(rec, dict):
                _emit(out, "- %s reservation_id=%s status=%s expires_at=%s" % (
                    rec.get("card_id", ""), rec.get("reservation_id", ""),
                    rec.get("status", ""), rec.get("expires_at", "")), token)
        return
    if kind == "submissions":
        rows = obj.get("submissions") if isinstance(obj, dict) else []
        rows = rows if isinstance(rows, list) else []
        _emit(out, "提交列表: %s 条" % len(rows), token)
        if not rows:
            _emit(out, "（暂无提交）", token)
        for sub in rows:
            if isinstance(sub, dict):
                _emit(out, "- %s card=%s status=%s size=%s created=%s" % (
                    sub.get("submission_id", ""), sub.get("card_id", ""),
                    sub.get("status", ""), sub.get("size", ""),
                    sub.get("created_at", "")), token)
        return
    _emit(out, json.dumps(sanitize(obj, token), ensure_ascii=False, indent=2), token)


def build_parser():
    p = argparse.ArgumentParser(
        prog="agent_demo_client.py",
        description="外网 Agent 示例客户端（仅标准库）：拉任务 → 预约 → 提交 → 查状态",
    )
    p.add_argument("--url", default="", help="覆盖 HIVE_AGENT_URL")
    p.add_argument("--timeout", type=int, default=0, help="HTTP 超时秒数（默认 30）")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    p.add_argument("--agent", default="", help="覆盖 HIVE_AGENT_ID（需与令牌绑定身份一致）")
    sub = p.add_subparsers(dest="cmd")

    pt = sub.add_parser("tasks", help="查看可领取任务（ready）")
    pt.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pt.add_argument("--state", default="ready", choices=["ready", "all"])
    pt.add_argument("--series", default="")
    pt.add_argument("--limit", type=int, default=None)
    pt.add_argument("--offset", type=int, default=None)

    pr = sub.add_parser("reserve", help="预约任务（或 --cancel 取消预约）")
    pr.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pr.add_argument("card_id")
    pr.add_argument("--ttl", type=int, default=None, help="预约秒数（服务端有上限）")
    pr.add_argument("--cancel", action="store_true", help="取消该卡预约")

    ps = sub.add_parser("submit", help="打包提交 zip / bundle / patch 并上传")
    ps.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    ps.add_argument("--card", required=True, help="任务卡号，如 T-1234")
    grp = ps.add_mutually_exclusive_group(required=True)
    grp.add_argument("--bundle", default="", help="git bundle 文件路径")
    grp.add_argument("--patch", default="", help="unified patch 文件路径")
    ps.add_argument("--message", required=True, help="提交说明（必填）")
    ps.add_argument("--base", default=DEFAULT_BASE, help="声明基线 base（默认 main）")

    pst = sub.add_parser("status", help="查看自己的预约/提交状态")
    pst.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    pst.add_argument("submission_id", nargs="?", default="", help="可选：只看某个提交详情")
    pst.add_argument("--card", default="", help="提交列表按卡号过滤")
    pst.add_argument("--status", default="", help="提交列表按状态过滤")
    return p


def main(argv=None, *, env=None, transport=None, stdout=None, stderr=None):
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    env = dict(os.environ if env is None else env)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if not getattr(args, "cmd", None):
        parser.print_help(err)
        return 2
    token = str(env.get(TOKEN_ENV) or "")
    base_url = str(args.url or env.get(URL_ENV) or "")
    agent_id = str(args.agent or env.get(AGENT_ENV) or DEFAULT_AGENT)
    timeout = int(args.timeout or DEFAULT_TIMEOUT)
    client = AgentClient(base_url, token, transport=transport, timeout=timeout,
                         agent_id=agent_id)
    as_json = bool(getattr(args, "json", False))
    try:
        if args.cmd == "tasks":
            obj = client.list_tasks(state=args.state, series=args.series,
                                    limit=args.limit, offset=args.offset)
            _print_tasks(obj, token, as_json, out)
            return 0
        if args.cmd == "reserve":
            obj = client.reserve(args.card_id, args.ttl, cancel=bool(args.cancel))
            _print_reservation(obj, token, as_json, out)
            return 0
        if args.cmd == "submit":
            if not str(args.message).strip():
                raise ClientError("usage_error", "--message 不能为空")
            data = build_submission_zip(bundle=args.bundle or None, patch=args.patch or None)
            obj = client.submit(args.card, data, agent_id=agent_id,
                                base=args.base or DEFAULT_BASE, message=args.message)
            _print_submit(obj, token, as_json, out)
            return 0
        if args.cmd == "status":
            if args.submission_id:
                obj = client.submission(args.submission_id)
                _print_status(obj, token, as_json, out, kind="submission")
                return 0
            resv = client.list_reservations()
            subs = client.list_submissions(card=args.card, status=args.status)
            if as_json:
                _print_status({"reservations": resv, "submissions": subs},
                              token, True, out, kind="combined")
            else:
                _print_status(resv, token, False, out, kind="reservations")
                _print_status(subs, token, False, out, kind="submissions")
            return 0
        raise ClientError("usage_error", "未知子命令: %s" % args.cmd)
    except ClientError as exc:
        _emit(err, sanitize(exc.render(), token), token)
        return 1
    except KeyboardInterrupt:
        _emit(err, "已中断", token)
        return 130


if __name__ == "__main__":
    sys.exit(main())
