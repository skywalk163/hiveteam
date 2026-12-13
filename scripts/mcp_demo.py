#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端 demo：外部客户端建卡 → worker 领卡提交 → 客户端读回结果。

不碰真实密钥、不连任何外部服务：临时目录里生成两把演示密钥，
起两个 stdio 服务（客户端 A / worker B），共用一个临时房间库。

    python3 scripts/mcp_demo.py --selftest     # 跑完打印 PASS / 退出 0
    bash scripts/mcp_demo.sh --selftest        # 同一个判据、同一个退出码
    python3 scripts/mcp_demo.py --keep         # 留临时目录方便看审计

失败：结构化错误打到 stderr，退出非 0（不静默成功）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples" / "mcp"))

from jsonrpc_min import McpError, RpcError, StdioClient  # noqa: E402


def demo_key(label: str) -> str:
    """演示密钥：由标签派生（确定性、可复现，绝不是生产密钥）。"""
    digest = hashlib.sha256(("hiveteam-demo-" + label).encode()).hexdigest()
    if int(digest, 16) == 0:
        digest = "0" * 63 + "1"
    return digest


def server(agent: str, key_file: Path, rooms_dir: Path, hive_dir: str | None) -> StdioClient:
    cmd = [sys.executable, str(ROOT / "mcp" / "room_server.py"),
           "--agent", agent, "--key-file", str(key_file),
           "--rooms", "hiveteam", "--rooms-dir", str(rooms_dir)]
    if hive_dir:
        cmd += ["--hive-dir", hive_dir]
    return StdioClient(cmd, cwd=str(ROOT), env={"HIVE_DIR": hive_dir} if hive_dir else {})


def run(tmp: Path, hive_dir: str | None, verbose: bool) -> dict:
    rooms_dir = tmp / "rooms"
    key_a = tmp / "client.hex"
    key_b = tmp / "worker.hex"
    key_a.write_text(demo_key("client"), encoding="utf-8")
    key_b.write_text(demo_key("worker"), encoding="utf-8")

    steps: list[tuple[str, str]] = []
    facts: dict = {}

    with server("demo-client", key_a, rooms_dir, hive_dir) as client:
        client.initialize()
        tools = [t["name"] for t in client.tools()]
        assert "card_create" in tools and "card_approve" not in tools, \
            "agent 端工具集不对：%r" % tools
        who = client.call("hiveteam_whoami", {})
        steps.append(("① 握手", "server=%s 工具 %d 个，身份 %s / %s…"
                      % (client.server_info.get("name"), len(tools),
                         who["agent"], who["pubkey"][:8])))
        facts["tools"] = len(tools)

        created = client.call("card_create", {"room": "hiveteam",
                                              "title": "demo：外部客户端建的第一张卡",
                                              "body": "由 scripts/mcp_demo.py 生成"})
        tid = created["tid"]
        steps.append(("② 建卡", "%s（幂等 %s）" % (tid, created["idempotent"])))
        facts["tid"] = tid

        quiet = client.call("card_await", {"room": "hiveteam", "tid": tid,
                                           "cursor": 0, "timeout_ms": 0})
        steps.append(("③ 客户端等变化", "changed=%s cursor=%s"
                      % (quiet["changed"], quiet["cursor"])))

    with server("demo-worker", key_b, rooms_dir, hive_dir) as worker:
        worker.initialize()
        claimed = worker.call("card_claim", {"room": "hiveteam", "tid": tid,
                                             "lease_minutes": 10})
        lease = claimed["lease_id"]
        steps.append(("④ worker 领卡", "lease=%s… 剩 %ss"
                      % (lease[:8], claimed["lease_seconds_left"])))

        # 反例：没有租约就提交，必须被拒（证明不是静默成功）
        try:
            worker.call("card_submit", {"room": "hiveteam", "tid": tid,
                                        "lease_id": "0" * 32, "summary": "假租约交活"})
            raise AssertionError("假租约提交竟然成功")
        except McpError as exc:
            assert exc.code == "E_NO_LEASE", exc.code
            steps.append(("⑤ 反例：假租约提交", "被拒 %s" % exc.code))

        submitted = worker.call("card_submit", {"room": "hiveteam", "tid": tid,
                                                "lease_id": lease,
                                                "summary": "demo 交付：文档 + 样例 + 测试",
                                                "head": "demo-head"})
        steps.append(("⑥ worker 交活", "卡状态 %s" % submitted["card"]["status"]))
        try:
            worker.call("card_submit", {"room": "hiveteam", "tid": tid, "lease_id": lease,
                                        "summary": "换一份结果"})
            raise AssertionError("重复提交不同内容竟然成功")
        except McpError as exc:
            assert exc.code == "E_CONFLICT", exc.code
            steps.append(("⑦ 反例：重复提交", "被拒 %s" % exc.code))

    with server("demo-client", key_a, rooms_dir, hive_dir) as client:
        client.initialize()
        got = client.call("room_get", {"room": "hiveteam", "tid": tid})["card"]
        assert got["status"] == "submitted", got["status"]
        steps.append(("⑧ 客户端读回", "%s → %s，结果：%s"
                      % (got["tid"], got["status"],
                         (got["result"] or {}).get("payload", {}).get("text", "")[:24])))
        audit = client.call("audit_tail", {"room": "hiveteam", "limit": 20})
        assert audit["rows"] and audit["rows"][-1]["ok"] is True
        signed = [r for r in audit["rows"] if r["event"]]
        assert signed, "审计里没有带签名事件的行"
        steps.append(("⑨ 审计", "%d 行，%d 行带签名事件，最后 actor=%s"
                      % (len(audit["rows"]), len(signed), audit["rows"][-1]["actor"])))
        facts["audit_rows"] = len(audit["rows"])
        facts["signed_rows"] = len(signed)

    if verbose:
        for label, text in steps:
            print("%-22s %s" % (label, text))
        rooms = rooms_dir / "rooms" / "hiveteam"
        print("房间文件：%s" % ", ".join(sorted(p.name for p in rooms.iterdir())))
    return facts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="HiveTeam MCP 端到端 demo")
    ap.add_argument("--selftest", action="store_true", help="跑完打印 PASS/FAIL")
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    ap.add_argument("--hive-dir", default="", help="hive 协调仓（默认自动发现）")
    args = ap.parse_args(argv)

    tmp_ctx = tempfile.mkdtemp(prefix="hiveteam-mcp-demo-")
    try:
        facts = run(Path(tmp_ctx), args.hive_dir or None, verbose=True)
    except McpError as exc:
        print(json.dumps(exc.payload, ensure_ascii=False), file=sys.stderr)
        print("结论：FAIL（工具错误，见上面的 code）", file=sys.stderr)
        return 3
    except (RpcError, AssertionError) as exc:
        print(json.dumps({"ok": False, "code": "E_DEMO", "message": str(exc)},
                         ensure_ascii=False), file=sys.stderr)
        print("结论：FAIL（demo 断言没过）", file=sys.stderr)
        return 1
    finally:
        if args.keep:
            print("临时目录保留在：%s" % tmp_ctx)

    print("工具数 %(tools)d / 卡 %(tid)s / 审计 %(audit_rows)d 行（其中签名 %(signed_rows)d）" % facts)
    print("结论：PASS（外部客户端建卡 → worker 领卡提交 → 客户端读回，两条反例都被拒）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
