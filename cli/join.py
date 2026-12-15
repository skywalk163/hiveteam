#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`hiveteam join`：把任何一家 CLI 接到房间层——领卡 → 干活 → 交活。

用法（入口就是本文件，`scripts/join.sh` 是薄包装）：

    python3 cli/join.py --adapter generic --agent <id> --once --dry-run
    python3 cli/join.py --adapter fake    --agent <id> --once
    python3 cli/join.py --adapter fake    --agent <id> --loop --interval 30
    python3 cli/join.py --selftest

退出码（每个都对应一类失败，别混）：
    0  成功（卡已交活）
    1  协议/运行期错误（连不上房间、卡不存在等）
    2  用法与配置错误（未知适配器、适配器未启用、缺命令）
    3  卡面 verify 没过（卡被 block，不提交）
    4  适配器超时（进程组被杀，卡被 block）
    5  适配器认证失败（按适配器声明的 auth_fail_patterns 判）

硬规矩：
  * 并发固定 1：一次只干一张卡；
  * 密钥不进 prompt、不进日志：prompt 只由卡面 + 仓约定 + 技能清单拼成，环境变量按 `env_allowlist` 透传；
  * 超时/取消杀**进程组**（`start_new_session=True` + `killpg`），不留孤儿；
  * verify 不过就当 `blocked`，绝不把失败提交成成功。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "examples" / "mcp"))

from jsonrpc_min import McpError, RpcError, StdioClient  # noqa: E402

ADAPTERS_DIR = ROOT / "adapters"

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_USAGE = 2
EXIT_VERIFY = 3
EXIT_TIMEOUT = 4
EXIT_AUTH = 5
EXIT_DEGRADED = 6       # doctor：有 skip（skip 不算 PASS，但环境没坏）
EXIT_DOCTOR_FAIL = 7    # doctor：至少一项 fail
EXIT_GUEST = 8          # guest-claim：令牌过期/重放/单卡不符/没密钥

SECRET_HINTS = ("token", "nsec", "authorization", "secret", "password", "api_key", "apikey")
ADAPTER_FIELDS = ("name", "command", "prompt_mode", "output_parser", "env_allowlist", "cwd")


class JoinError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_RUNTIME):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code

    def to_dict(self) -> dict:
        return {"ok": False, "code": self.code, "message": str(self)}


# --------------------------------------------------------------------- 适配器
def load_adapter(name: str) -> dict:
    path = ADAPTERS_DIR / ("%s.json" % name)
    if not path.exists():
        raise JoinError("E_ADAPTER_UNKNOWN", "没有这个适配器：%s（现有：%s）"
                        % (name, ", ".join(sorted(p.stem for p in ADAPTERS_DIR.glob("*.json")))),
                        EXIT_USAGE)
    adapter = json.loads(path.read_text(encoding="utf-8"))
    for field in ADAPTER_FIELDS:
        if field not in adapter:
            raise JoinError("E_ADAPTER_BAD", "%s 缺字段 %s" % (name, field), EXIT_USAGE)
    if adapter.get("enabled") is False:
        raise JoinError("E_ADAPTER_DISABLED", "%s 未启用：%s"
                        % (name, adapter.get("blocked_reason") or "适配器自己标了 enabled=false"),
                        EXIT_USAGE)
    if not adapter.get("command"):
        raise JoinError("E_ADAPTER_BAD", "%s 的 command 为空" % name, EXIT_USAGE)
    return adapter


def adapter_command(adapter: dict, prompt: str) -> list[str]:
    """把 `{prompt}` / `{repo_root}` 替进去；prompt_mode=arg 才把 prompt 塞进参数。"""
    out = []
    for part in adapter["command"]:
        part = str(part).replace("{repo_root}", str(ROOT))
        if adapter["prompt_mode"] == "arg":
            part = part.replace("{prompt}", prompt)
        out.append(part)
    return out


def adapter_env(adapter: dict, extra: dict | None = None) -> dict:
    allow = set(adapter.get("env_allowlist") or [])
    env = {k: v for k, v in os.environ.items() if k in allow}
    env.setdefault("PATH", os.environ.get("PATH", "/usr/bin:/bin"))
    for key, value in (extra or {}).items():
        if key in allow:
            env[key] = value
    return env


# --------------------------------------------------------------------- prompt
VERIFY_FENCE = re.compile(r"```verify\s*\n(.*?)```", re.S)


def parse_verify(body: str) -> list[str]:
    """卡面里两种写法都认：```verify 围栏（一行一条），或 `verify:` 下的 `- cmd`。"""
    fenced = VERIFY_FENCE.findall(body or "")
    if fenced:
        return [line.strip() for line in fenced[0].splitlines() if line.strip()]
    out = []
    in_block = False
    for line in (body or "").splitlines():
        if line.strip().lower() in ("verify:", "verify"):
            in_block = True
            continue
        if in_block:
            if line.strip().startswith("- "):
                out.append(line.strip()[2:].strip())
            elif line.strip() and not line.startswith(" "):
                in_block = False
    return out


def build_prompt(card: dict, adapter: dict) -> str:
    skills = []
    skills_file = ROOT / "skills" / "INDEX.md"
    if skills_file.exists():
        skills = [line.strip("- ").strip() for line in skills_file.read_text(encoding="utf-8").splitlines()
                  if line.startswith("- ")][:12]
    verify = parse_verify(card.get("body") or "")
    lines = [
        "# HiveTeam 任务：%s（%s）" % (card.get("tid"), card.get("title") or ""),
        "",
        "你是接到这张卡的 agent。房间：%s；你的身份：%s。" % (card.get("room"), card.get("owner") or "(刚领)"),
        "",
        "## 卡面",
        card.get("body") or "(卡面没有正文，按标题做)",
        "",
        "## 仓库约定",
        "- 只改卡面允许的路径；不回写 main，不 force push。",
        "- 干完把改动 commit 在**当前 worktree 的分支**上；交活由 join 负责。",
        "- 卡面 verify 必须自己先跑绿；跑不绿就停下来说明卡在哪。",
        "",
        "## 你要过的 verify",
        *(["    " + cmd for cmd in verify] or ["（卡面没写 verify：交活时会被 reviewer 追问）"]),
        "",
        "## 可用技能（按需，不必全读）",
        *(["    " + s for s in skills] or ["    （技能清单不可用）"]),
        "",
        "## 适配器",
        "名字：%s；说明：%s" % (adapter.get("name"), adapter.get("label") or adapter.get("notes") or ""),
        "",
        "结束时在最后一行打印一句结论（做了什么 / 卡在哪），不要打印任何密钥或 token。",
    ]
    return "\n".join(lines) + "\n"


def sanitize(text: str) -> str:
    """日志落盘前把可能的密钥遮掉，避免证据里带出 token / nsec。"""
    text = re.sub(r"(nsec1[0-9a-z]{10,})", "<nsec>", text, flags=re.I)
    text = re.sub(r"\b[0-9a-fA-F]{64}\b", "<hex64>", text)
    text = re.sub(r"(?i)((?:token|authorization|api[_-]?key|secret|password)\s*[:=]\s*)(\S+)",
                  r"\1<redacted>", text)
    return text


# --------------------------------------------------------------------- git
def git(args: list[str], cwd: Path, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git"] + args, cwd=str(cwd), text=True, capture_output=True, timeout=timeout)


def prepare_worktree(repo: Path, tid: str, agent: str, wt_root: Path, base: str = "HEAD") -> Path:
    wt = wt_root / ("%s-%s" % (tid, agent))
    branch = "task/%s-%s" % (tid, agent)
    if wt.exists() and (wt / ".git").exists():
        return wt
    wt_root.mkdir(parents=True, exist_ok=True)
    res = git(["worktree", "add", "-B", branch, str(wt), base], repo)
    if res.returncode != 0:
        raise JoinError("E_WORKTREE", "建 worktree 失败：%s" % (res.stderr.strip()[:200]))
    return wt


def commit_if_needed(wt: Path, message: str) -> str:
    add = git(["add", "-A"], wt)
    if add.returncode != 0:
        raise JoinError("E_GIT", "git add 失败：%s" % add.stderr.strip()[:200])
    staged = git(["diff", "--cached", "--name-only"], wt)
    if staged.stdout.strip():
        commit = git(["-c", "user.name=hive-join", "-c", "user.email=hive-join@local",
                      "commit", "-q", "-m", message], wt)
        if commit.returncode != 0:
            raise JoinError("E_GIT", "git commit 失败：%s" % commit.stderr.strip()[:200])
    return git(["rev-parse", "--short", "HEAD"], wt).stdout.strip()


# --------------------------------------------------------------------- 跑 CLI
def run_adapter(adapter: dict, prompt: str, cwd: Path, log_path: Path,
                extra_env: dict | None = None) -> dict:
    """跑 CLI：新会话起进程组，超时/取消一律 killpg。返回 rc / 是否超时 / 输出尾巴。"""
    prompt_mode = adapter["prompt_mode"]
    prompt_file = None
    if prompt_mode == "file":
        prompt_file = cwd / (adapter.get("prompt_file") or ".hive-prompt.md")
        prompt_file.write_text(prompt, encoding="utf-8")
    cmd = adapter_command(adapter, prompt)
    if prompt_mode == "file" and prompt_file:
        cmd = [part.replace("{prompt_file}", str(prompt_file)) for part in cmd]

    timeout_s = int(adapter.get("timeout_s") or 1800)
    started = time.time()
    try:
        proc = subprocess.Popen(cmd, cwd=str(cwd), env=adapter_env(adapter, extra_env),
                                stdin=subprocess.PIPE if prompt_mode == "stdin" else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True)
    except FileNotFoundError:
        raise JoinError("E_ADAPTER_MISSING",
                        "适配器 %s 的命令不存在：%s（先装它，别让 worker 空转）"
                        % (adapter.get("name"), cmd[0]), EXIT_USAGE)
    except PermissionError:
        raise JoinError("E_ADAPTER_MISSING", "适配器 %s 的命令不可执行：%s"
                        % (adapter.get("name"), cmd[0]), EXIT_USAGE)
    timed_out = False
    out = ""
    try:
        out, _ = proc.communicate(input=prompt if prompt_mode == "stdin" else None,
                                  timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            out, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out = ""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(sanitize(out or ""), encoding="utf-8")
    return {"rc": proc.returncode, "timed_out": timed_out,
            "elapsed_s": round(time.time() - started, 1),
            "tail": (out or "").strip().splitlines()[-1] if (out or "").strip() else ""}


def run_verify(cmds: list[str], cwd: Path, log_path: Path) -> dict:
    results = []
    for cmd in cmds:
        started = time.time()
        proc = subprocess.run(["bash", "-c", cmd], cwd=str(cwd), text=True,
                             capture_output=True, timeout=600, start_new_session=True)
        results.append({"cmd": cmd, "rc": proc.returncode,
                        "elapsed_s": round(time.time() - started, 1),
                        "tail": (proc.stdout or proc.stderr or "").strip().splitlines()[-1:]
                        if (proc.stdout or proc.stderr) else []})
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(sanitize(json.dumps(results, ensure_ascii=False, indent=2)), encoding="utf-8")
    return {"results": results, "ok": all(r["rc"] == 0 for r in results)}


def auth_failed(adapter: dict, log_text: str) -> bool:
    patterns = adapter.get("auth_fail_patterns") or []
    lowered = log_text.lower()
    return any(str(p).lower() in lowered for p in patterns if p)


# --------------------------------------------------------------------- worker
class Worker:
    def __init__(self, args, client: StdioClient | None = None):
        self.args = args
        self.rooms = args.rooms
        self.agent = args.agent
        self.repo = Path(args.repo).expanduser().resolve()
        self.wt_root = Path(args.worktree_dir).expanduser()
        self.artifacts = Path(args.artifacts_dir).expanduser()
        self.adapter = load_adapter(args.adapter)
        if getattr(args, "timeout", 0):
            self.adapter = dict(self.adapter, timeout_s=int(args.timeout))
        self.client = client
        self.cancelled = False

    # -- 连接
    def connect(self) -> StdioClient:
        if self.client:
            return self.client
        cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"),
               "--agent", self.agent, "--key-file", str(Path(self.args.key_file).expanduser()),
               "--rooms", self.rooms, "--rooms-dir", str(Path(self.args.rooms_dir).expanduser())]
        if self.args.hive_dir:
            cmd += ["--hive-dir", self.args.hive_dir]
        client = StdioClient(cmd, cwd=str(ROOT),
                             env={"HIVE_DIR": self.args.hive_dir} if self.args.hive_dir else {})
        client.start()
        client.initialize()
        self.client = client
        return client

    def close(self) -> None:
        if self.client:
            self.client.close()
            self.client = None

    # -- 找一张能干的卡
    def pick_card(self, tid: str | None) -> dict:
        client = self.connect()
        if tid:
            card = client.call("room_get", {"room": self.rooms, "tid": tid})["card"]
            if card["status"] not in ("ready", "blocked"):
                raise JoinError("E_CARD_NOT_READY", "%s 现在是 %s，不是能领的状态"
                                % (tid, card["status"]))
            return card
        ready = client.call("room_get", {"room": self.rooms, "status": "ready"})["cards"]
        if not ready:
            raise JoinError("E_NO_READY_CARD", "房间里没有 ready 的卡")
        return ready[0]

    def join_once(self, tid: str | None = None, dry_run: bool = False) -> dict:
        card = self.pick_card(tid)
        client = self.connect()
        prompt = build_prompt(card, self.adapter)
        cmd = adapter_command(self.adapter, prompt) if self.adapter["prompt_mode"] == "arg" \
            else adapter_command(self.adapter, "") + ["<prompt 走 stdin>"]
        verify = parse_verify(card.get("body") or "")

        if dry_run:
            print("== dry-run：卡 %s（%s）" % (card["tid"], card["title"]))
            print("== 将执行：%s" % " ".join(cmd))
            print("== verify：%s" % ("; ".join(verify) or "（卡面没写）"))
            print("======= prompt 开始 =======")
            print(prompt, end="")
            print("======= prompt 结束 =======")
            print("（dry-run 没有领卡、没跑命令、没提交）")
            return {"dry_run": True, "tid": card["tid"], "verify": verify}

        claimed = client.call("card_claim", {"room": self.rooms, "tid": card["tid"],
                                             "lease_minutes": int(self.args.lease_minutes)})
        lease = claimed["lease_id"]
        tid = card["tid"]

        try:
            wt = prepare_worktree(self.repo, tid, self.agent, self.wt_root, self.args.base)
            # 产物放 worktree 里：证据 ref 是 `artifacts/<tid>/…`，reviewer 在分支上就能看到
            art = wt / "artifacts" / tid
            art.mkdir(parents=True, exist_ok=True)
            (art / "prompt.md").write_text(prompt, encoding="utf-8")
            ran = run_adapter(self.adapter, prompt, wt, art / "run.log",
                              extra_env={"FAKE_AGENT_SLEEP": self.args.fake_sleep} if self.args.fake_sleep else None)
            log_text = (art / "run.log").read_text(encoding="utf-8") if (art / "run.log").exists() else ""

            diff = git(["diff", "--stat"], wt).stdout + "\n" + git(["diff"], wt).stdout
            (art / "diff.patch").write_text(sanitize(diff), encoding="utf-8")
            head = commit_if_needed(wt, "join(%s): %s" % (self.adapter["name"], card["title"]))

            if ran["timed_out"]:
                return self._block(client, tid, lease, "E_ADAPTER_TIMEOUT",
                                   "适配器 %s 超时 %ss，已杀掉整个进程组" % (self.adapter["name"], ran["elapsed_s"]),
                                   EXIT_TIMEOUT, art, wt)
            if auth_failed(self.adapter, log_text):
                return self._block(client, tid, lease, "E_ADAPTER_AUTH",
                                   "适配器 %s 认证失败（rc=%s）：%s" % (self.adapter["name"], ran["rc"], ran["tail"]),
                                   EXIT_AUTH, art, wt)
            if ran["rc"] != 0:
                return self._block(client, tid, lease, "E_ADAPTER_FAILED",
                                   "适配器 %s 退出 %s：%s" % (self.adapter["name"], ran["rc"], ran["tail"]),
                                   EXIT_RUNTIME, art, wt)

            ver = run_verify(verify, wt, art / "verify.log")
            if not ver["ok"]:
                failed = [r for r in ver["results"] if r["rc"] != 0]
                return self._block(client, tid, lease, "E_VERIFY_FAILED",
                                   "卡面 verify 没过：%s" % "; ".join("%s → rc=%s" % (r["cmd"], r["rc"])
                                                                     for r in failed),
                                   EXIT_VERIFY, art, wt)

            for name in ("run.log", "diff.patch", "verify.log"):
                path = art / name
                if path.exists():
                    client.call("card_evidence", {"room": self.rooms, "tid": tid, "lease_id": lease,
                                                  "kind": "file",
                                                  "ref": "artifacts/%s/%s" % (tid, name)})
            submitted = client.call("card_submit", {
                "room": self.rooms, "tid": tid, "lease_id": lease,
                "summary": "%s 交付（%s，head %s）；verify %d/%d 绿"
                           % (self.adapter["name"], ran["elapsed_s"], head,
                              sum(1 for r in ver["results"] if r["rc"] == 0), len(ver["results"])),
                "head": head,
                "verify": [{"cmd": r["cmd"], "rc": r["rc"]} for r in ver["results"]]})
            print("交活：%s → %s（head %s）" % (tid, submitted["card"]["status"], head))
            return {"tid": tid, "status": submitted["card"]["status"], "head": head,
                    "verify": ver["results"], "exit": EXIT_OK}
        except JoinError as exc:
            self._block(client, tid, lease, exc.code, str(exc), exc.exit_code, None, None)
            raise
        except (McpError, RpcError):
            raise

    def _block(self, client, tid, lease, code, message, exit_code, art, wt) -> dict:
        print("卡住：%s（%s）" % (code, message), file=sys.stderr)
        try:
            client.call("card_block", {"room": self.rooms, "tid": tid, "lease_id": lease,
                                       "reason": "%s: %s" % (code, message)})
        except (McpError, RpcError) as exc:
            print("写 blocked 失败：%s" % exc, file=sys.stderr)
        return {"tid": tid, "status": "blocked", "code": code, "message": message, "exit": exit_code}

    def loop(self) -> int:
        interval = max(5, int(self.args.interval))
        while not self.cancelled:
            try:
                out = self.join_once(self.args.tid)
            except JoinError as exc:
                if exc.code == "E_NO_READY_CARD":
                    time.sleep(interval)
                    continue
                print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
                return exc.exit_code
            if out.get("exit"):
                return out["exit"]
            time.sleep(interval)
        return EXIT_OK


# --------------------------------------------------------------------- doctor
DOCTOR_TIMEOUT_S = 5.0
DOCTOR_ROOM = "hiveteam"
DEFAULT_RELAY = os.environ.get("HIVETEAM_RELAY", "wss://hiveteam.quye.com")
DOCTOR_SK_FIXTURE = "0" * 63 + "5"  # 只给 --offline 用，别拿去签真东西

# 拒绝码释义表：relay / token 吐出来的码原样保留，这里只补一句人话 + 下一步
REJECT_HINTS = {
    "auth-required": ("relay 要求先做 NIP-42 认证", "用同一把钥先发 AUTH 再写；见 docs/接入配方-诊断.md §3"),
    "blocked": ("这把 pubkey 不在 relay 的写入白名单里", "把 pubkey 发给管理员加白；细节见 docs/接入配方-诊断.md §3"),
    "restricted": ("relay 只对已授权 pubkey 开放写", "找管理员加白；细节见 docs/接入配方-诊断.md §3"),
    "scope_denied": ("token 少了这个动作的 scope", "重签时显式带 --scopes room:read,card:create,card:claim,card:submit"),
    "room_denied": ("token 的 rooms 白名单里没有这个房间", "签发时带 --rooms hiveteam"),
    "rate-limited": ("被 relay 限流了", "等 60s 再跑一次 doctor，别连点"),
    "invalid": ("事件签名对不上（key 文件不是这把钥）", "确认 --key-file 与签 token 用的是同一把钥"),
    "error": ("relay 内部报错", "把这段原样贴到 issue，附上时间"),
}


def _reject_hint(reason: str) -> tuple[str, str]:
    text = (reason or "").strip().lower()
    for key, hint in REJECT_HINTS.items():
        if text.startswith(key) or key in text:
            return hint
    return ("relay 拒绝码：%s" % (reason or "(空)"), "把这个码原样贴到 issue，别自己猜")


def _parse_key_text(text: str) -> str:
    raw = (text or "").strip()
    if raw.startswith("nsec"):
        raise JoinError("E_KEY_NSEC", "key 文件是 nsec1 格式，先转成 64 位 hex 再放进来", EXIT_USAGE)
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        raise JoinError("E_KEY_FORMAT", "key 文件要是 64 位 hex，现在是 %d 个字符" % len(raw), EXIT_USAGE)
    return raw.lower()


def _token_row(token: str, token_dir: Path) -> dict | None:
    """在 devtoken 台账里按 sha256 找这一行；找不到返回 None（不报错，交给调用方判）。"""
    import hashlib
    digest = hashlib.sha256((token or "").strip().encode()).hexdigest()
    registry = Path(token_dir) / "registry.jsonl"
    if not registry.is_file():
        return None
    for line in registry.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("token_sha256") == digest:
            return row
    return None


class LiveProbe:
    """真跑：TCP/TLS、NIP-11、relay 读写、token 台账、本机依赖。"""

    name = "live"

    def __init__(self, relay: str, key_file: str, timeout: float = DOCTOR_TIMEOUT_S):
        self.relay = relay
        self.key_file = key_file
        self.timeout = timeout

    def tcp(self) -> dict:
        import socket
        import ssl
        from urllib.parse import urlsplit

        parts = urlsplit(self.relay)
        if parts.scheme not in ("ws", "wss"):
            raise JoinError("E_RELAY_URL", "relay 地址要以 ws:// 或 wss:// 开头：%s" % self.relay, EXIT_USAGE)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        sock = socket.create_connection((host, port), timeout=self.timeout)
        tls = False
        try:
            if parts.scheme == "wss":
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=host)
                tls = sock.getpeercert() is not None
        finally:
            sock.close()
        return {"host": host, "port": port, "tls": tls}

    def nip11(self) -> dict:
        import http.client
        from urllib.parse import urlsplit

        parts = urlsplit(self.relay)
        conn_cls = http.client.HTTPSConnection if parts.scheme == "wss" else http.client.HTTPConnection
        conn = conn_cls(parts.hostname, parts.port or (443 if parts.scheme == "wss" else 80),
                        timeout=self.timeout)
        try:
            conn.request("GET", parts.path or "/", headers={"Accept": "application/nostr+json"})
            res = conn.getresponse()
            body = res.read(65536).decode("utf-8", "replace")
        finally:
            conn.close()
        try:
            doc = json.loads(body)
        except ValueError:
            raise JoinError("E_NIP11_HTML", "根路径没返回 NIP-11 JSON（拿到的是网页，反代可能吐了首页）")
        if not isinstance(doc, dict):
            raise JoinError("E_NIP11_SHAPE", "NIP-11 文档不是 JSON 对象")
        return doc

    def ws(self):
        from comms.ws import WebSocket

        return WebSocket.connect(self.relay, timeout=self.timeout)

    def token_row(self, token: str, token_dir: Path) -> dict | None:
        return _token_row(token, token_dir)

    def room_cards(self, doc) -> list[dict]:
        """卡在 hive store 里，不在 relay 上（relay 的 30078 存的是 agent 卡/背书）。"""
        if not doc.agent or not doc.key_file:
            raise JoinError("E_ROOM_NO_ID", "没给 --agent / --key-file，读不到房间卡")
        cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"),
               "--agent", doc.agent, "--key-file", str(Path(doc.key_file).expanduser()),
               "--rooms", doc.room, "--rooms-dir", str(Path(doc.rooms_dir).expanduser())]
        if doc.hive_dir:
            cmd += ["--hive-dir", doc.hive_dir]
        client = StdioClient(cmd, cwd=str(ROOT), env={"HIVE_DIR": doc.hive_dir} if doc.hive_dir else {})
        client.start()
        try:
            client.initialize()
            return client.call("room_get", {"room": doc.room, "status": "ready"})["cards"]
        finally:
            client.close()


class FakeRelay:
    """离线夹具用的假 relay：脚本化返回 AUTH/EVENT/EOSE/OK，不联网。"""

    def __init__(self, scenario: str = "ok"):
        self.scenario = scenario
        self._queue: list[str] = []
        self.sent: list[list] = []
        self.authed = False
        self._first_req = True

    def send_text(self, text: str) -> None:
        msg = json.loads(text)
        self.sent.append(msg)
        if msg[0] == "AUTH":
            self.authed = True
            self._queue.append(json.dumps(["OK", (msg[1] or {}).get("id", "?"), True, ""]))
            return
        if msg[0] == "REQ":
            if self.scenario == "auth_challenge" and not self.authed:
                self._queue.append(json.dumps(["AUTH", "fixture-challenge"]))
                self._queue.append(json.dumps(["CLOSED", msg[1], "auth-required: not authenticated"]))
                return
            if "#t" in (msg[2] or {}):
                for i in range(2):
                    self._queue.append(json.dumps([
                        "EVENT", msg[1],
                        {"id": "f%d" % i, "kind": 30078,
                         "content": json.dumps({"status": "ready", "title": "夹具卡%d" % i})},
                    ], ensure_ascii=False))
            elif self.scenario != "read_timeout":
                self._queue.append(json.dumps([
                    "EVENT", msg[1], {"id": "probe", "kind": 30078, "content": "{}"},
                ], ensure_ascii=False))
            if self.scenario != "read_timeout":
                self._queue.append(json.dumps(["EOSE", msg[1]]))
        elif msg[0] == "EVENT":
            eid = (msg[1] or {}).get("id", "?")
            if self.scenario == "blocked":
                self._queue.append(json.dumps(["OK", eid, False, "blocked: 夹具说你这把钥没加白"]))
            elif self.scenario == "auth":
                self._queue.append(json.dumps(["OK", eid, False, "auth-required: 先 AUTH"]))
            else:
                self._queue.append(json.dumps(["OK", eid, True, ""]))

    def recv_text(self, timeout: float = DOCTOR_TIMEOUT_S) -> str | None:
        return self._queue.pop(0) if self._queue else None

    def close(self) -> None:
        pass


class OfflineProbe:
    """离线夹具：七项都不出网，供 CI 与本机自测。scenario 用来演失败路径。"""

    name = "offline"

    def __init__(self, scenario: str = "ok"):
        self.scenario = scenario
        self.timeout = DOCTOR_TIMEOUT_S

    def tcp(self) -> dict:
        if self.scenario == "tcp_timeout":
            raise TimeoutError("夹具：连接 5s 超时")
        return {"host": "relay.fixture", "port": 443, "tls": True}

    def nip11(self) -> dict:
        if self.scenario == "nip11_html":
            raise JoinError("E_NIP11_HTML", "根路径没返回 NIP-11 JSON（夹具模拟反代吐网页）")
        return {"name": "hiveteam-fixture", "supported_nips": [1, 11, 42]}

    def ws(self):
        return FakeRelay(self.scenario)

    def room_cards(self, doc) -> list[dict]:
        if self.scenario == "no_cards":
            return []
        return [{"tid": "T-9001", "status": "ready", "title": "夹具卡1"},
                {"tid": "T-9002", "status": "ready", "title": "夹具卡2"}]

    def token_row(self, token: str, token_dir: Path) -> dict | None:
        scopes = ["room:read", "card:create", "card:claim", "card:submit", "audit:read"]
        if self.scenario == "token_scope":
            scopes = ["room:read"]  # 只有读权限
        return {"token_id": "fixture", "scopes": scopes, "rooms": ["hiveteam"],
                "env": "dev", "expires_at": int(time.time()) + 3600}


class Doctor:
    """七项自检：每项都吐「结论 + 人话 + 下一步命令」，超时降级为 skip（skip 不算 PASS）。"""

    def __init__(self, args, probe=None):
        self.args = args
        self.relay = getattr(args, "relay", "") or DEFAULT_RELAY
        self.room = getattr(args, "rooms", "") or DOCTOR_ROOM
        self.agent = getattr(args, "agent", "") or os.environ.get("HIVETEAM_AGENT", "")
        self.key_file = getattr(args, "key_file", "") or ""
        self.rooms_dir = getattr(args, "rooms_dir", "") or "~/.hive/mcp-rooms"
        self.hive_dir = getattr(args, "hive_dir", "") or os.environ.get("HIVE_DIR", "")
        self.token = getattr(args, "token", "") or os.environ.get("HIVETEAM_TOKEN", "")
        self.token_dir = Path(getattr(args, "token_dir", "") or os.environ.get("DEVTOKEN_DIR")
                              or (ROOT / "tokens"))
        self.offline = bool(getattr(args, "offline", False))
        if self.offline and not self.token:
            self.token = "fixture-token"
        self.timeout = DOCTOR_TIMEOUT_S
        self.probe = probe or (OfflineProbe() if self.offline
                               else LiveProbe(self.relay, self.key_file, self.timeout))
        self.pubkey = ""
        self._events: list[dict] = []
        self.ready_cards: list[dict] = []
        self.token_row: dict | None = None

    # -- 单项执行：异常一律折成 fail/skip，别让 doctor 自己挂住
    def _guard(self, name: str, fn, next_cmd: str) -> dict:
        try:
            return fn(name, next_cmd)
        except (TimeoutError, OSError) as exc:
            return {"name": name, "status": "skip", "detail": "超时/网络不可用：%s" % exc,
                    "next": next_cmd, "code": "E_DOCTOR_TIMEOUT"}
        except JoinError as exc:
            return {"name": name, "status": "fail", "detail": str(exc),
                    "next": getattr(exc, "next", next_cmd) or next_cmd, "code": exc.code}
        except Exception as exc:  # noqa: BLE001 - doctor 不该因为自己崩了就说环境坏了
            return {"name": name, "status": "fail", "detail": "%s: %s" % (type(exc).__name__, exc),
                    "next": next_cmd, "code": "E_DOCTOR_INTERNAL"}

    def _sk(self) -> str:
        if self.offline:
            if self.key_file and Path(self.key_file).is_file():
                return _parse_key_text(Path(self.key_file).read_text(encoding="utf-8"))
            return DOCTOR_SK_FIXTURE
        if not self.key_file:
            raise JoinError("E_KEY_MISSING", "没给 --key-file（64 位 hex）", EXIT_USAGE)
        path = Path(self.key_file).expanduser()
        if not path.is_file():
            raise JoinError("E_KEY_MISSING", "key 文件不存在：%s" % path, EXIT_USAGE)
        return _parse_key_text(path.read_text(encoding="utf-8"))

    # -- ① DNS/TLS
    def check_net(self, name, next_cmd) -> dict:
        info = self.probe.tcp()
        detail = "%s:%s TCP 连通" % (info["host"], info["port"])
        if info.get("tls"):
            detail += "，TLS 握手通过"
        elif self.relay.startswith("wss://"):
            detail += "，但这台机没验到证书"
        return {"name": name, "status": "ok", "detail": detail, "next": next_cmd, "code": ""}

    # -- ② NIP-11
    def check_nip11(self, name, next_cmd) -> dict:
        doc = self.probe.nip11()
        nips = doc.get("supported_nips") or []
        return {"name": name, "status": "ok",
                "detail": "%s，supported_nips=%s" % (doc.get("name") or "(没写 name)", nips),
                "next": next_cmd, "code": ""}

    # -- relay 会话：REQ 一次；遇到 AUTH 就签回来再订阅（线上 relay 就是先 AUTH 才给数据）
    def _req(self, ws, sub_id: str, filt: dict) -> tuple[list[dict], bool]:
        authed = False
        ws.send_text(json.dumps(["REQ", sub_id, filt]))
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            raw = ws.recv_text(timeout=max(0.1, deadline - time.time()))
            if raw is None:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not msg:
                continue
            kind = msg[0]
            if kind == "AUTH":
                challenge = msg[1] if len(msg) > 1 else ""
                ws.send_text(json.dumps(["AUTH", _signed_event(
                    self._sk(), 22242, [["relay", self.relay], ["challenge", challenge]], "")]))
                authed = True
                continue
            if kind == "OK" and msg[1] not in (sub_id,):
                if len(msg) > 2 and not msg[2]:
                    raise JoinError("E_RELAY_AUTH", "NIP-42 认证被拒：%s" % (msg[3] if len(msg) > 3 else ""))
                ws.send_text(json.dumps(["REQ", sub_id, filt]))  # 认证过了，再订阅一次
                continue
            if kind == "NOTICE":
                note = msg[1] if len(msg) > 1 else ""
                if authed and "auth-required" in str(note).lower():
                    continue  # 已经签过 AUTH，这条提示是它发 AUTH 前就排队的
                raise JoinError("E_RELAY_NOTICE", "relay 提示：%s" % note)
            if kind == "CLOSED" and msg[1] == sub_id:
                reason = msg[2] if len(msg) > 2 else ""
                if authed and "auth-required" in str(reason).lower():
                    continue  # 已经签过 AUTH，这条是旧订阅被关，等 OK 后重订即可
                human, nxt = _reject_hint(reason)
                exc = JoinError("E_RELAY_CLOSED_" + re.sub(r"[^A-Z0-9]+", "_", str(reason).split(":")[0].upper()).strip("_")[:24],
                                "%s（relay 原话：%s）" % (human, reason or "(空)"))
                exc.next = nxt
                raise exc
            if kind == "EVENT" and msg[1] == sub_id:
                payload = _card_payload(msg[2])
                if payload is not None:
                    self._events.append(payload)
            if kind == "EOSE" and msg[1] == sub_id:
                cards, self._events = self._events, []
                ws.send_text(json.dumps(["CLOSE", sub_id]))
                return cards, authed
        raise JoinError("E_RELAY_READ", "发了 REQ 没等到 EOSE（relay 可能在 AUTH 后才给数据）")

    # -- ③ relay 读写
    def check_relay_rw(self, name, next_cmd) -> dict:
        ws = self.probe.ws()
        self._events = []
        try:
            _, authed = self._req(ws, "doctor-read", {"kinds": [30078], "limit": 1})
            ev = _probe_event(self._sk())
            ws.send_text(json.dumps(["EVENT", ev]))
            ok = None
            reason = ""
            deadline = time.time() + self.timeout
            while time.time() < deadline:
                raw = ws.recv_text(timeout=max(0.1, deadline - time.time()))
                if raw is None:
                    break
                msg = json.loads(raw)
                if msg and msg[0] == "OK" and msg[1] == ev["id"]:
                    ok, reason = bool(msg[2]), (msg[3] if len(msg) > 3 else "")
                    break
                if msg and msg[0] == "AUTH":  # 发布前又要求认证，再签一次
                    ws.send_text(json.dumps(["AUTH", _signed_event(
                        self._sk(), 22242, [["relay", self.relay], ["challenge", msg[1] if len(msg) > 1 else ""]], "")]))
                    ws.send_text(json.dumps(["EVENT", ev]))
                    continue
            if ok is None:
                raise JoinError("E_RELAY_WRITE_NORESP", "发了 EVENT 没等到 OK（relay 可能直接丢了）")
            if not ok:
                human, nxt = _reject_hint(reason)
                exc = JoinError("E_RELAY_WRITE_" + re.sub(r"[^A-Z0-9]+", "_", (reason or "unknown").split(":")[0].upper()).strip("_")[:24],
                                "%s（relay 原话：%s）" % (human, reason or "(空)"))
                exc.next = nxt
                raise exc
        finally:
            ws.close()
        return {"name": name, "status": "ok",
                "detail": "REQ 读到 EOSE%s，EVENT 写回 OK=true（kind 20001 是 ephemeral，relay 不落库）"
                          % ("（已过 NIP-42 AUTH）" if authed else ""),
                "next": next_cmd, "code": ""}

    # -- ④ 身份与 token 范围
    def check_identity(self, name, next_cmd) -> dict:
        from nostr_sign import pubkey_hex

        sk = self._sk()
        self.pubkey = pubkey_hex(sk)
        if not self.token:
            return {"name": name, "status": "skip",
                    "detail": "pubkey=%s；没给 --token，跳过 scope 检查（读卡不需要）" % self.pubkey[:16],
                    "next": "python scripts/devtoken.py issue --agents <你> --rooms hiveteam",
                    "code": "E_TOKEN_NONE"}
        row = self.probe.token_row(self.token, self.token_dir)
        if row is None:
            raise JoinError("E_TOKEN_UNKNOWN", "这把 token 不在 devtoken 台账里（%s/registry.jsonl）" % self.token_dir,
                            EXIT_USAGE)
        scopes = row.get("scopes") or []
        needed = ["room:read", "card:claim", "card:submit"]
        if "*" not in scopes:
            lack = [s for s in needed if s not in scopes]
            if lack:
                raise JoinError("E_TOKEN_SCOPE", "token 只有 %s，缺 %s —— 领了卡也交不上去"
                                % (",".join(scopes) or "(空)", ",".join(lack)), EXIT_USAGE)
        rooms = row.get("rooms") or []
        if rooms and "*" not in rooms and self.room not in rooms:
            raise JoinError("E_TOKEN_ROOM", "token 的 rooms=%s 里没有 %s" % (rooms, self.room), EXIT_USAGE)
        expires_at = row.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at and expires_at < time.time():
            raise JoinError("E_TOKEN_EXPIRED", "token 已过期（expires_at=%s）" % expires_at, EXIT_USAGE)
        self.token_row = row  # 全部校验过了才记下来，claim 预检才敢用
        return {"name": name, "status": "ok",
                "detail": "pubkey=%s；scopes=%s；rooms=%s"
                          % (self.pubkey[:16], ",".join(scopes), ",".join(rooms) or "*"),
                "next": next_cmd, "code": ""}

    # -- ⑤ 任务可见
    def check_tasks(self, name, next_cmd) -> dict:
        try:
            cards = self.probe.room_cards(self)
        except (McpError, RpcError) as exc:
            first = str(exc).strip().splitlines()
            head = next((ln for ln in first if ln.strip() and not ln.startswith("  ")), first[0] if first else "")
            if "os.uname" in str(exc) or "build_identity" in str(exc):
                raise JoinError("E_ROOM_SERVER",
                                "本机没有 os.uname()（Windows 缺这个），room_server 在这台机起不来；"
                                "换 Linux/FreeBSD 跑 doctor，或等 room_server 修 Windows 兼容")
            raise JoinError("E_ROOM_SERVER", "MCP server 起不来：%s（本机环境问题，不是 relay 的事）"
                            % head[:160])
        self.ready_cards = cards
        ready = [c for c in cards if str(c.get("status") or "") == "ready"]
        if not ready:
            raise JoinError("E_NO_READY_CARD", "房间 %s 里读不到 ready 的卡（读到 %d 张，ready 0 张）"
                            % (self.room, len(cards)))
        return {"name": name, "status": "ok", "detail": "读到 %d 张卡，其中 %d 张 ready" % (len(cards), len(ready)),
                "next": next_cmd, "code": ""}

    # -- ⑥ claim 预检（不真领）
    def check_claim(self, name, next_cmd) -> dict:
        ready = [c for c in self.ready_cards if str(c.get("status") or "") == "ready"]
        if not ready:
            return {"name": name, "status": "skip",
                    "detail": "没读到 ready 卡，claim 预检无从下手（先过第 5 项）",
                    "next": "python cli/join.py --doctor", "code": "E_CLAIM_NO_CARD"}
        if not getattr(self, "token_row", None):
            return {"name": name, "status": "skip",
                    "detail": "有 %d 张 ready，但没有 token 台账行，没法验 card:claim" % len(ready),
                    "next": "带 --token 再跑一次：python cli/join.py --doctor --token <token>",
                    "code": "E_CLAIM_NO_TOKEN"}
        scopes = self.token_row.get("scopes") or []
        if "*" not in scopes and "card:claim" not in scopes:
            raise JoinError("E_CLAIM_SCOPE", "token 没有 card:claim，领卡会被拒 403 scope_denied")
        return {"name": name, "status": "ok",
                "detail": "预检通过：%d 张 ready、token 有 card:claim；doctor 没有真领" % len(ready),
                "next": next_cmd, "code": ""}

    # -- ⑦ verify 依赖
    def check_deps(self, name, next_cmd) -> dict:
        import shutil as _shutil

        parts = []
        parts.append("python %d.%d.%d" % sys.version_info[:3])
        try:
            res = subprocess.run([sys.executable, "-m", "pytest", "--version"], capture_output=True,
                                 text=True, timeout=self.timeout)
            if res.returncode != 0:
                raise JoinError("E_VERIFY_DEPS", "本机跑不了 pytest（%s）—— 卡面 verify 没法验"
                                % (res.stderr or res.stdout).strip()[:120])
            parts.append(res.stdout.strip().splitlines()[0] if res.stdout.strip() else "pytest ok")
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise JoinError("E_VERIFY_DEPS", "本机跑不了 pytest：%s" % exc)
        node = _shutil.which("node")
        if node:
            try:
                ver = subprocess.run([node, "--version"], capture_output=True, text=True,
                                     timeout=self.timeout).stdout.strip()
                parts.append("node %s" % ver.lstrip("v"))
            except (OSError, subprocess.TimeoutExpired):
                parts.append("node 装了但跑不动")
        return {"name": name, "status": "ok", "detail": "；".join(parts), "next": next_cmd, "code": ""}

    # -- 汇总
    def run(self) -> dict:
        checks = [
            self._guard("dns_tls", self.check_net,
                        "tcpdump -n port 443；公司网/代理放行 wss 后再试"),
            self._guard("nip11", self.check_nip11,
                        "curl -sH 'Accept: application/nostr+json' <relay>/"),
            self._guard("relay_rw", self.check_relay_rw,
                        "看 docs/接入配方-诊断.md §3「写被拒」"),
            self._guard("identity_token", self.check_identity,
                        "python scripts/devtoken.py issue --agents <你> --rooms hiveteam"),
            self._guard("tasks_visible", self.check_tasks,
                        "python cli/join.py --doctor --agent <你> --key-file <hex> --hive-dir <协调仓>"),
            self._guard("claim_precheck", self.check_claim,
                        "python cli/join.py --doctor --token <token>"),
            self._guard("verify_deps", self.check_deps,
                        "pip install pytest（Windows 用 python -m pip）"),
        ]
        if any(c["status"] == "fail" for c in checks):
            verdict = "fail"
        elif any(c["status"] == "skip" for c in checks):
            verdict = "degraded"  # skip 不算 PASS，但也不等于环境坏了
        else:
            verdict = "ok"
        return {"verdict": verdict, "relay": self.relay, "room": self.room,
                "offline": self.offline, "checks": checks}


def _signed_event(sk: str, kind: int, tags: list, content: str) -> dict:
    from nostr_sign import event_hash, pubkey_hex, sign_hex

    ev = {"kind": kind, "pubkey": pubkey_hex(sk), "created_at": int(time.time()),
          "tags": tags, "content": content}
    digest = event_hash(ev)
    ev["id"] = digest.hex()
    ev["sig"] = sign_hex(sk, digest)
    return ev


def _probe_event(sk: str) -> dict:
    """写一次 EVENT 用的事件：kind 20001 属 ephemeral 段，relay 不落库，不会污染房间。"""
    return _signed_event(sk, 20001, [["t", "hiveteam-doctor"]], "hiveteam doctor probe（ephemeral，relay 不存）")


def _card_payload(ev: dict):
    try:
        payload = json.loads((ev or {}).get("content") or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    payload["_event_id"] = (ev or {}).get("id")
    return payload


def render_doctor(doc: dict) -> str:
    icon = {"ok": " OK ", "fail": "FAIL", "skip": "SKIP"}
    lines = ["doctor：relay=%s room=%s%s" % (doc["relay"], doc["room"],
                                             "（offline 夹具）" if doc["offline"] else ""), ""]
    for i, c in enumerate(doc["checks"], 1):
        lines.append("%d. [%s] %-15s %s" % (i, icon.get(c["status"], "????"), c["name"], c["detail"]))
        if c["status"] != "ok" and c.get("next"):
            lines.append("      下一步：%s" % c["next"])
        if c.get("code"):
            lines.append("      码：%s" % c["code"])
    lines.append("")
    lines.append("结论：%s%s" % (doc["verdict"],
                                "（skip 不算通过）" if doc["verdict"] == "degraded" else ""))
    return "\n".join(lines)


def doctor_main(args) -> int:
    doc = Doctor(args).run()
    if getattr(args, "json", False):
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        print(render_doctor(doc))
    return {"ok": EXIT_OK, "degraded": EXIT_DEGRADED, "fail": EXIT_DOCTOR_FAIL}[doc["verdict"]]


# --------------------------------------------------------------------- selftest
SELFTEST_CARD_BODY = """在 worktree 里写一个 hello.txt。

写文件: hello.txt

```verify
test -f hello.txt
```
"""


def selftest() -> int:
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="hiveteam-join-selftest-"))
    try:
        repo = tmp / "repo"
        repo.mkdir()
        git(["init", "-q", "-b", "main"], repo)
        (repo / "README.md").write_text("# demo repo\n", encoding="utf-8")
        git(["-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], repo)
        git(["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init"], repo)

        key = tmp / "key.hex"
        key.write_text("0" * 63 + "3", encoding="utf-8")
        rooms = tmp / "rooms"
        cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "join-selftest",
               "--key-file", str(key), "--rooms", "hiveteam", "--rooms-dir", str(rooms)]
        with StdioClient(cmd, cwd=str(ROOT)) as client:
            client.initialize()
            tools = [t["name"] for t in client.tools()]
            print("握手：%s（工具 %d 个）" % (client.server_info.get("name"), len(tools)))
            tid = client.call("card_create", {"room": "hiveteam", "title": "selftest：写 hello.txt",
                                              "body": SELFTEST_CARD_BODY})["tid"]

            args = argparse.Namespace(adapter="fake", agent="join-selftest", rooms="hiveteam",
                                      rooms_dir=str(rooms), key_file=str(key), hive_dir="",
                                      repo=str(repo), worktree_dir=str(tmp / "wt"),
                                      artifacts_dir=str(tmp / "art"), base="HEAD",
                                      lease_minutes=10, tid=tid, interval=30, fake_sleep="",
                                      timeout=0)
            worker = Worker(args, client=client)
            dry = worker.join_once(tid, dry_run=True)
            assert dry["verify"] == ["test -f hello.txt"], dry
            out = worker.join_once(tid)
            assert out["exit"] == EXIT_OK, out
            card = client.call("room_get", {"room": "hiveteam", "tid": tid})["card"]
            assert card["status"] == "submitted", card["status"]
            wt = Path(args.worktree_dir) / ("%s-%s" % (tid, "join-selftest"))
            assert (wt / "hello.txt").exists(), "适配器没写出 hello.txt"
            assert (wt / "artifacts" / tid / "run.log").exists(), "证据日志没落进 worktree"
            log = sanitize((wt / "artifacts" / tid / "run.log").read_text(encoding="utf-8"))
            assert "0" * 63 not in log and "nsec1" not in log
            print("交活：%s → %s；证据 %d 条；worktree %s"
                  % (tid, card["status"], len(card["evidence"]), wt.name))
        print("结论：PASS（fake 适配器在临时仓完成一张卡，卡面 verify 绿，证据已附）")
        return EXIT_OK
    except JoinError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        print("结论：FAIL（%s）" % exc.code, file=sys.stderr)
        return exc.exit_code
    except (McpError, RpcError, AssertionError) as exc:
        print("结论：FAIL（%s）" % exc, file=sys.stderr)
        return EXIT_RUNTIME
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def guest_claim_main(args) -> int:
    """把 --guest-claim 交给 cli/guest_claim.py；这里只做参数转接与输出。"""
    import importlib.util

    if not args.guest_token:
        print(json.dumps({"ok": False, "code": "E_GUEST_NO_TOKEN",
                          "message": "缺 --guest-token（或环境变量 HIVETEAM_GUEST_TOKEN）"},
                         ensure_ascii=False), file=sys.stderr)
        return EXIT_USAGE
    path = Path(__file__).resolve().parent / "guest_claim.py"
    spec = importlib.util.spec_from_file_location("guest_claim_cli", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    try:
        record = mod.claim(args.guest_token, store=args.guest_store, api=args.api,
                           offline=args.offline, accept_unverified=args.accept_unverified,
                           claimed_by=args.agent)
    except mod.GuestClaimError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return exc.exit_code
    if args.json:
        print(json.dumps(record, ensure_ascii=False, sort_keys=True))
    else:
        print(mod.render(record))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把一家 CLI 接到 HiveTeam 房间层")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--adapter", default="generic")
    ap.add_argument("--agent", default=os.environ.get("HIVETEAM_AGENT", ""))
    ap.add_argument("--key-file", default=os.environ.get("HIVETEAM_KEY_FILE", ""))
    ap.add_argument("--rooms", default="hiveteam")
    ap.add_argument("--rooms-dir", default="~/.hive/mcp-rooms")
    ap.add_argument("--hive-dir", default=os.environ.get("HIVE_DIR", ""))
    ap.add_argument("--repo", default=str(ROOT))
    ap.add_argument("--worktree-dir", default="~/.hive/join-wt")
    ap.add_argument("--artifacts-dir", default="~/.hive/join-artifacts")
    ap.add_argument("--base", default="HEAD")
    ap.add_argument("--lease-minutes", type=int, default=60)
    ap.add_argument("--tid", default="")
    ap.add_argument("--interval", type=int, default=30)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=int, default=0, help="覆盖适配器里的 timeout_s（秒）")
    ap.add_argument("--fake-sleep", default="", help="只给 selftest/测试用：让 fake 适配器睡一会儿")
    ap.add_argument("--doctor", action="store_true", help="七项自检（不领卡、不跑 worker）")
    ap.add_argument("--offline", action="store_true", help="doctor 用固定夹具，不出网")
    ap.add_argument("--json", action="store_true", help="doctor 输出 JSON（字段稳定）")
    ap.add_argument("--relay", default="", help="doctor 自检的 relay 地址（默认 $HIVETEAM_RELAY）")
    ap.add_argument("--token", default="", help="doctor 验 scope 用的 token（默认 $HIVETEAM_TOKEN）")
    ap.add_argument("--token-dir", default="", help="devtoken 台账目录（默认 $DEVTOKEN_DIR 或 <repo>/tokens）")
    ap.add_argument("--guest-claim", action="store_true",
                    help="用一次性只读令牌领一张卡（不写 relay、不写账；见 cli/guest_claim.py）")
    ap.add_argument("--guest-token", default=os.environ.get("HIVETEAM_GUEST_TOKEN", ""))
    ap.add_argument("--guest-store", default="~/.hive/guest-claims")
    ap.add_argument("--api", default="https://hiveteam.quye.com", help="guest-claim 取卡面的只读 API 基址")
    ap.add_argument("--accept-unverified", action="store_true",
                    help="guest-claim：本机没有密钥时接受只做形状检查（会写进凭证 verified=false）")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.doctor:
        return doctor_main(args)
    if args.guest_claim:
        return guest_claim_main(args)
    if not args.agent or not args.key_file:
        print(json.dumps({"ok": False, "code": "E_AUTH_MISSING",
                          "message": "缺 --agent / --key-file",
                          "hint": "两者都给；key 文件是 64 位 hex"}, ensure_ascii=False),
              file=sys.stderr)
        return EXIT_USAGE

    try:
        worker = Worker(args)
    except JoinError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return exc.exit_code
    if not worker.cancelled:
        signal.signal(signal.SIGINT, lambda *_: setattr(worker, "cancelled", True))
        signal.signal(signal.SIGTERM, lambda *_: setattr(worker, "cancelled", True))
    try:
        if args.dry_run:
            out = worker.join_once(args.tid or None, dry_run=True)
            return EXIT_OK
        if args.loop:
            return worker.loop()
        out = worker.join_once(args.tid or None)
        return int(out.get("exit", EXIT_OK))
    except JoinError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return exc.exit_code
    except (McpError, RpcError) as exc:
        print(json.dumps({"ok": False, "code": "E_ROOM", "message": str(exc)},
                         ensure_ascii=False), file=sys.stderr)
        return EXIT_RUNTIME
    finally:
        worker.close()


if __name__ == "__main__":
    raise SystemExit(main())
