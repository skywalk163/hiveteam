# -*- coding: utf-8 -*-
"""T-0830：Agent CLI 适配层的契约。

判据（卡面「完成标准」）：
  ① `python3 cli/join.py --selftest` 退出 0；
  ② 假 CLI 完成一张卡，产物进分支、卡面 verify 绿、证据附上；
  ③ 五类失败各有明确 code 与退出码：未知适配器(2) / 缺命令(2) / 认证失败(5) / 超时(4) / verify 没过(3)；
  ④ `--dry-run` 打印完整 prompt 与命令，且**不领卡、不跑命令、不提交**；
  ⑤ 重复领卡不重复干活（已提交的卡再 join 会被挡）；
  ⑥ 证据/日志里搜不到密钥；prompt 里没有 allowlist 之外的变量。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mcp"))
sys.path.insert(0, str(ROOT / "examples" / "mcp"))

import jsonrpc_min  # noqa: E402
import room_core  # noqa: E402

JOIN = ROOT / "cli" / "join.py"


def join_main(argv: list[str]) -> int:
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    return join_mod.main(argv)
KEY_SK = "0" * 63 + "5"


def hive_dir() -> Path:
    kernel, _ = room_core.load_kernel()
    if kernel is None:
        pytest.skip("hive_store 不可用")
    return Path(kernel.__file__).parent


def env(extra: dict | None = None) -> dict:
    out = dict(os.environ, HIVE_DIR=str(hive_dir()))
    out.update(extra or {})
    return out


class Env:
    """临时仓库 + 临时房间 + 一把演示密钥。"""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.repo = tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
        self.key = tmp / "key.hex"
        self.key.write_text(KEY_SK, encoding="utf-8")
        self.rooms = tmp / "rooms"
        self.wt = tmp / "wt"

    def git(self, *args: str):
        return subprocess.run(["git"] + list(args), cwd=str(self.repo), text=True,
                              capture_output=True, timeout=60, check=True)

    def client_cmd(self) -> list[str]:
        return [sys.executable, str(ROOT / "mcp" / "room_server.py"), "--agent", "join-test",
                "--key-file", str(self.key), "--rooms", "hiveteam", "--rooms-dir", str(self.rooms)]

    def create_card(self, title: str, body: str) -> str:
        with jsonrpc_min.StdioClient(self.client_cmd(), cwd=str(ROOT),
                                     env={"HIVE_DIR": str(hive_dir())}) as client:
            client.initialize()
            return client.call("card_create", {"room": "hiveteam", "title": title,
                                               "body": body})["tid"]

    def card(self, tid: str) -> dict:
        with jsonrpc_min.StdioClient(self.client_cmd(), cwd=str(ROOT),
                                     env={"HIVE_DIR": str(hive_dir())}) as client:
            client.initialize()
            return client.call("room_get", {"room": "hiveteam", "tid": tid})["card"]

    def join_args(self, *extra: str, adapter: str = "fake") -> list[str]:
        return [sys.executable, str(JOIN), "--adapter", adapter, "--agent", "join-test",
                "--key-file", str(self.key), "--rooms", "hiveteam",
                "--rooms-dir", str(self.rooms), "--repo", str(self.repo),
                "--worktree-dir", str(self.wt), "--hive-dir", str(hive_dir())] + list(extra)

    def run_join(self, *extra: str, adapter: str = "fake", env_extra: dict | None = None):
        return subprocess.run(self.join_args(*extra, adapter=adapter), cwd=str(ROOT), text=True,
                              capture_output=True, timeout=300, env=env(env_extra))


BODY_OK = """写一个 hello.txt，证明 worker loop 能改文件。

写文件: hello.txt

```verify
test -f hello.txt
```
"""

BODY_VERIFY_FAIL = """写一个 hello.txt，但 verify 要求另一个文件。

写文件: hello.txt

```verify
test -f nope.txt
```
"""


@pytest.fixture()
def envdir(tmp_path) -> Env:
    return Env(tmp_path)


# ---------------------------------------------------------------- ① selftest
def test_selftest_exits_zero():
    proc = subprocess.run([sys.executable, str(JOIN), "--selftest"], cwd=str(ROOT),
                          text=True, capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "结论：PASS" in proc.stdout
    assert "交活：" in proc.stdout and "证据" in proc.stdout


# ---------------------------------------------------------------- ② 成功一轮
def test_fake_adapter_completes_a_card(envdir):
    tid = envdir.create_card("写 hello.txt", BODY_OK)
    proc = envdir.run_join("--tid", tid)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    card = envdir.card(tid)
    assert card["status"] == "submitted"
    assert card["result"]["payload"]["head"], "交活应该带上 head"
    refs = [e["ref"] for e in card["evidence"]]
    for name in ("artifacts/%s/run.log" % tid, "artifacts/%s/diff.patch" % tid,
                 "artifacts/%s/verify.log" % tid):
        assert name in refs, "证据缺 %s（现有 %s）" % (name, refs)
    wt = envdir.wt / ("%s-join-test" % tid)
    assert (wt / "hello.txt").exists(), "适配器没改出产物"
    assert (wt / "artifacts" / tid / "run.log").exists()
    branch = subprocess.run(["git", "branch", "--list", "task/%s-join-test" % tid],
                            cwd=str(envdir.repo), text=True, capture_output=True)
    assert branch.stdout.strip(), "没在任务分支上提交"


# ---------------------------------------------------------------- ③ 五类失败
def test_unknown_adapter(envdir):
    tid = envdir.create_card("未知适配器", BODY_OK)
    proc = envdir.run_join("--tid", tid, adapter="no-such-adapter")
    assert proc.returncode == 2, proc.stderr
    assert json.loads(proc.stderr.strip().splitlines()[-1])["code"] == "E_ADAPTER_UNKNOWN"
    assert "+" not in proc.stdout, "未知适配器不该领卡"


def test_adapter_disabled(envdir):
    tid = envdir.create_card("未启用适配器", BODY_OK)
    proc = envdir.run_join("--tid", tid, adapter="trae_chat")
    assert proc.returncode == 2
    assert json.loads(proc.stderr.strip().splitlines()[-1])["code"] == "E_ADAPTER_DISABLED"
    assert "无头" in proc.stderr


def test_missing_command(envdir):
    tid = envdir.create_card("缺命令", BODY_OK)
    proc = envdir.run_join("--tid", tid, adapter="broken")
    assert proc.returncode == 2, proc.stderr
    assert json.loads(proc.stderr.strip().splitlines()[-1])["code"] == "E_ADAPTER_MISSING"
    card = envdir.card(tid)
    assert card["status"] in ("blocked", "ready")


def test_auth_failure_blocks_the_card(envdir):
    tid = envdir.create_card("认证失败", BODY_OK)
    proc = envdir.run_join("--tid", tid, env_extra={"FAKE_AGENT_FAIL": "1"})
    assert proc.returncode == 5, proc.stdout + proc.stderr
    card = envdir.card(tid)
    assert card["status"] == "blocked"
    assert card["blocked_reason"].startswith("E_ADAPTER_AUTH")


def test_timeout_kills_process_group_and_blocks(envdir):
    tid = envdir.create_card("超时", BODY_OK)
    proc = envdir.run_join("--tid", tid, "--timeout", "2", "--fake-sleep", "30")
    assert proc.returncode == 4, proc.stdout + proc.stderr
    card = envdir.card(tid)
    assert card["status"] == "blocked"
    assert "E_ADAPTER_TIMEOUT" in card["blocked_reason"]
    assert "超时" in card["blocked_reason"]
    # 进程组被杀了，不会留孤儿：sleep 子进程不该还在
    ps = subprocess.run(["pgrep", "-f", "fake_agent.py"], text=True, capture_output=True)
    assert not ps.stdout.strip(), "超时后还有 fake_agent 残留：%s" % ps.stdout


def test_verify_failure_blocks_not_submits(envdir):
    tid = envdir.create_card("verify 会红", BODY_VERIFY_FAIL)
    proc = envdir.run_join("--tid", tid)
    assert proc.returncode == 3, proc.stdout + proc.stderr
    card = envdir.card(tid)
    assert card["status"] == "blocked", "verify 没过不许交活"
    assert "E_VERIFY_FAILED" in card["blocked_reason"]
    assert card["result"] is None


# ---------------------------------------------------------------- ④ dry-run
def test_dry_run_prints_prompt_without_claiming(envdir):
    tid = envdir.create_card("dry run", BODY_OK)
    proc = envdir.run_join("--tid", tid, "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert "======= prompt 开始" in proc.stdout
    assert "写文件: hello.txt" in proc.stdout
    assert "test -f hello.txt" in proc.stdout
    assert "cli/fake_agent.py" in proc.stdout
    assert "没有领卡" in proc.stdout
    assert envdir.card(tid)["status"] == "ready", "dry-run 竟然把卡领了"


# ---------------------------------------------------------------- ⑤ 重复领卡
def test_second_join_does_not_redo_work(envdir):
    tid = envdir.create_card("只干一次", BODY_OK)
    first = envdir.run_join("--tid", tid)
    assert first.returncode == 0, first.stderr
    second = envdir.run_join("--tid", tid)
    assert second.returncode == 1, second.stdout + second.stderr
    assert json.loads(second.stderr.strip().splitlines()[-1])["code"] == "E_CARD_NOT_READY"
    # 产物只有一份提交，没有第二次改动
    log = subprocess.run(["git", "log", "--oneline", "task/%s-join-test" % tid],
                         cwd=str(envdir.repo), text=True, capture_output=True)
    assert len([l for l in log.stdout.splitlines() if l.strip()]) == 2, log.stdout


# ---------------------------------------------------------------- ⑥ 密钥不进 prompt/日志
def test_secrets_stay_out_of_prompt_and_logs(envdir):
    tid = envdir.create_card("敏感信息", BODY_OK)
    secret = "sk-live-DO-NOT-LEAK-9a8b7c"
    proc = envdir.run_join("--tid", tid, env_extra={"HIVETEAM_LEAK_PROBE": secret,
                                                    "MY_SECRET_TOKEN": secret})
    assert proc.returncode == 0, proc.stderr
    wt = envdir.wt / ("%s-join-test" % tid)
    for name in ("prompt.md", "run.log", "diff.patch", "verify.log"):
        text = (wt / "artifacts" / tid / name).read_text(encoding="utf-8")
        assert secret not in text, "%s 泄露了 allowlist 外的环境变量" % name
        assert "nsec1" not in text
        assert KEY_SK not in text, "%s 泄露了演示私钥" % name
    card = envdir.card(tid)
    assert secret not in json.dumps(card, ensure_ascii=False)


def test_sanitize_masks_secrets():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    text = "TOKEN=abc123 nsec1qqqqqqqqqqqq %s Authorization: Bearer zzz" % (KEY_SK)
    cleaned = join_mod.sanitize(text)
    assert "abc123" not in cleaned and "nsec1qqqq" not in cleaned
    assert KEY_SK not in cleaned and "Bearer zzz" not in cleaned


# ---------------------------------------------------------------- 适配器本身
def test_adapters_have_required_fields():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    names = sorted(p.stem for p in (ROOT / "adapters").glob("*.json"))
    assert "generic" in names and "fake" in names
    for name in names:
        adapter = json.loads((ROOT / "adapters" / ("%s.json" % name)).read_text(encoding="utf-8"))
        for field in join_mod.ADAPTER_FIELDS:
            assert field in adapter, "%s 缺 %s" % (name, field)
        assert isinstance(adapter["command"], list) and adapter["command"]
    trae = json.loads((ROOT / "adapters" / "trae_chat.json").read_text(encoding="utf-8"))
    assert trae["enabled"] is False and trae["blocked_reason"], "调不动的 CLI 要写明原因，不硬凑"


def test_parse_verify_two_forms():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    assert join_mod.parse_verify(BODY_OK) == ["test -f hello.txt"]
    assert join_mod.parse_verify("verify:\n- a\n- b\n") == ["a", "b"]
    assert join_mod.parse_verify("没有 verify") == []


def test_output_parser_contract_is_exit_code():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    for path in sorted((ROOT / "adapters").glob("*.json")):
        adapter = json.loads(path.read_text(encoding="utf-8"))
        assert adapter["output_parser"] == "exit-code", path.name
    assert join_mod.auth_failed({"auth_fail_patterns": ["not logged in"]}, "Error: Not Logged In")
    assert not join_mod.auth_failed({"auth_fail_patterns": []}, "anything")


# ---------------------------------------------------------------- doctor（T-0888）
def doctor_ns(**over):
    import argparse
    base = dict(relay="", rooms="hiveteam", key_file="", token="", token_dir="", offline=True, json=True)
    base.update(over)
    return argparse.Namespace(**base)


def doctor(mod, scenario="ok", **over):
    return mod.Doctor(doctor_ns(**over), probe=mod.OfflineProbe(scenario)).run()


def test_doctor_offline_seven_checks_all_ok():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    doc = doctor(join_mod)
    names = [c["name"] for c in doc["checks"]]
    assert names == ["dns_tls", "nip11", "relay_rw", "identity_token",
                     "tasks_visible", "claim_precheck", "verify_deps"]
    assert doc["verdict"] == "ok", doc
    for check in doc["checks"]:
        assert set(check) == {"name", "status", "detail", "next", "code"}, check
        assert check["detail"], check["name"]


def test_doctor_token_without_write_scope_says_which_scope():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    doc = doctor(join_mod, "token_scope")
    bad = {c["name"]: c for c in doc["checks"] if c["status"] != "ok"}
    assert bad["identity_token"]["code"] == "E_TOKEN_SCOPE"
    assert "card:claim" in bad["identity_token"]["detail"]      # 缺哪个说哪个，别让人猜
    assert doc["verdict"] == "fail"


def test_doctor_relay_write_rejected_keeps_original_code():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    doc = doctor(join_mod, "blocked")
    rw = next(c for c in doc["checks"] if c["name"] == "relay_rw")
    assert rw["status"] == "fail" and rw["code"] == "E_RELAY_WRITE_BLOCKED"
    assert "白名单" in rw["detail"]                                # 人话解释
    assert "docs/接入配方-诊断.md" in rw["next"]                   # 下一步指到文档


def test_doctor_timeout_degrades_to_skip_not_fail():
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    doc = doctor(join_mod, "tcp_timeout")
    net = next(c for c in doc["checks"] if c["name"] == "dns_tls")
    assert net["status"] == "skip" and net["code"] == "E_DOCTOR_TIMEOUT"
    assert doc["verdict"] == "degraded", "skip 不算 PASS，但也不该判成环境坏了"


def test_doctor_offline_cli_prints_json_and_exits_zero(capsys):
    code = join_main(["--doctor", "--offline", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["verdict"] == "ok" and len(out["checks"]) == 7


def test_doctor_needs_no_agent_or_key(capsys):
    # doctor 的目的就是「还没配好时自救」，所以不能强制要求 --agent/--key-file
    code = join_main(["--doctor", "--offline"])
    text = capsys.readouterr().out
    assert code == 0 and "结论：ok" in text and "doctor 没有真领" in text


def test_doctor_handles_nip42_auth_challenge():
    # 线上 relay（Buzz Relay）就是先发 AUTH 才给数据：doctor 必须自己签回来
    sys.path.insert(0, str(ROOT / "cli"))
    import join as join_mod
    doc = doctor(join_mod, "auth_challenge")
    rw = next(c for c in doc["checks"] if c["name"] == "relay_rw")
    assert rw["status"] == "ok", rw
    assert "AUTH" in rw["detail"], "该明说已经过认证，别让人以为是裸连成的"
