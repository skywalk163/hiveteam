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
sys.path.insert(0, str(ROOT / "examples" / "mcp"))

from jsonrpc_min import McpError, RpcError, StdioClient  # noqa: E402

ADAPTERS_DIR = ROOT / "adapters"

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_USAGE = 2
EXIT_VERIFY = 3
EXIT_TIMEOUT = 4
EXIT_AUTH = 5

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
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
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
