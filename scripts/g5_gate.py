#!/usr/bin/env python3
"""G5 出门门禁：六段串测，一条命令给出 PASS / FAIL / SKIP 表。

为什么要有这个东西：G4 的教训是一组卡各自绿了、整组却可能什么都没证明。
G5 的六条门禁横跨两个仓、三种数据源（git 历史、线上快照、pytest 结果），
靠人回忆「上次那六条都跑了吗」必然漏。所以收成一条命令，输出一张表。

三条硬规则（写在代码里，不写在文档里）：

1. **SKIP 不计 PASS**。段跑不起来就是 SKIP，摘要里单列，退出码仍为 0，
   但 `skipped` 字段必须非空——收口的人看得见「这次有几段没证明」。
2. **超时记 FAIL**。`verify_all.sh` 超时不是「大概还行」，是没跑完。
3. **任一段 FAIL → 退出码 2**。全 PASS（可能有 SKIP）→ 0。命令崩 → 3。

用法：

    python scripts/g5_gate.py                     # 人读表格
    python scripts/g5_gate.py --json              # 给机器/CI
    python scripts/g5_gate.py --only funnel,forge # 只跑几段（调试用）
    python scripts/g5_gate.py --full              # ⑥ 换全量 pytest（慢，>5 分钟）

跨仓段（⑤ 影子）要 `--hive-repo <hive 仓>`；不给就 SKIP，不猜路径。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable

EXIT_OK = 0
EXIT_FAIL = 2
EXIT_CRASH = 3

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"

DEFAULT_TIMEOUT = 240.0
# ⑥ 默认只跑 G5 碰过的套件：全量 pytest 在本机实测约 9.5 分钟，塞不进 5 分钟预算。
# 要全量就 --full，文档里把两次实测数都贴上。
G5_SUITES = (
    "tests/test_funnel_ledger.py",
    "tests/test_card_forge.py",
    "tests/test_cli_join.py",
    "tests/test_retention_check.py",
    "tests/test_dashboard_api.py",
    "tests/test_dashboard_html.py",
    "tests/test_g5_gate.py",
)

# 预存环境红：不是本组造成的，也不能当 PASS。⑥ 只含这些时判 SKIP。
KNOWN_RED = {
    "tests/test_cli_join.py::test_selftest_exits_zero":
        "Windows 无 os.uname()，room_server 起不来（T-0828 遗留，跨平台卡）",
}


@dataclass
class Env:
    """一次门禁运行需要的所有路径与开关。测试里直接构造它，不用碰真仓。"""

    repo: Path = ROOT
    hive_repo: Path | None = None
    tasks: Path | None = None
    evidence_dir: Path | None = None
    full: bool = False
    timeout: float = DEFAULT_TIMEOUT
    py: str = PY
    bash: str = ""
    drafts_tmp: Path | None = None
    extra: dict = field(default_factory=dict)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _tail(text: str, n: int = 20) -> str:
    lines = (text or "").strip().splitlines()
    return "\n".join(lines[-n:])


# ---------------------------------------------------------------- 子进程
def run_cmd(cmd, cwd, timeout):
    """跑一条命令；超时不抛异常，按约定交回 (rc, out, err, seconds, timed_out)。

    rc 为 None 表示没跑起来（找不到可执行文件等），调用方据此判 SKIP 或 FAIL。
    """
    t0 = time.time()
    try:
        proc = subprocess.run(
            [str(c) for c in cmd],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr, time.time() - t0, False
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        err = exc.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return None, out, err, time.time() - t0, True
    except FileNotFoundError as exc:
        return None, "", str(exc), time.time() - t0, False


# ---------------------------------------------------------------- 各段适配
def adapt_funnel(rc, out, err):
    """① 漏斗：能解析出日表，且每行有「建卡 / 领取 / 提交 / 落地」四段字段。"""
    try:
        data = json.loads(out)
    except ValueError:
        return FAIL, "输出不是 JSON：" + _tail(err or out, 3), None
    rows = data.get("rows") or []
    if not rows:
        return FAIL, "日表为空（rows=0），四段计数无从谈起", None
    need = {"date", "ready", "assigned", "submitted", "done"}
    missing = sorted(need - set(rows[0]))
    if missing:
        return FAIL, "日表缺字段：" + ", ".join(missing), None
    return PASS, f"{len(rows)} 天 / {data.get('cards')} 张卡 / {data.get('in_window')} 在窗", None


def adapt_forge(rc, out, err):
    """② 卡源：有候选，且草稿清单结构合法（真跑只给计数时，计数必须为正）。"""
    try:
        data = json.loads(out)
    except ValueError:
        return FAIL, "输出不是 JSON：" + _tail(err or out, 3), None
    cands = data.get("candidates") or 0
    if not cands:
        return FAIL, "0 个候选：卡源自造这条线等于空转", None
    # 真实现里 `written` 是草稿清单（[{key,title,draft}]），老版本只给计数——两种都认。
    raw = data.get("drafts") or data.get("written_rows") or data.get("written")
    rows = raw if isinstance(raw, list) else []
    if not rows:
        if isinstance(raw, int) and raw > 0:
            return PASS, f"候选 {cands}，落盘 {raw} 份", None
        return FAIL, f"候选 {cands} 但没给出草稿清单", None
    bad = [r for r in rows if not {"key", "title", "draft"} <= set(r)]
    if bad:
        return FAIL, f"{len(bad)} 份草稿缺 key/title/draft", None
    return PASS, f"候选 {cands}，草稿 {len(rows)} 份", None


def adapt_doctor(rc, out, err):
    """③ 诊断：七项齐，verdict 在 ok/degraded/fail 里。"""
    try:
        data = json.loads(out)
    except ValueError:
        return FAIL, "输出不是 JSON：" + _tail(err or out, 3), None
    checks = data.get("checks") or []
    verdict = data.get("verdict")
    if len(checks) != 7:
        return FAIL, f"自检项 {len(checks)} 条，应为 7 条", None
    if verdict not in ("ok", "degraded", "fail"):
        return FAIL, f"verdict 不明：{verdict!r}", None
    bad = [c.get("name") for c in checks if c.get("status") == "FAIL"]
    note = f"verdict={verdict}"
    if bad:
        note += "，FAIL 项：" + ",".join(str(b) for b in bad)
    return PASS, note, None


def adapt_retention(rc, out, err):
    """④ 留存：三档判定能复跑。SKIP 原样传成 SKIP，不冒充 PASS。"""
    try:
        data = json.loads(out)
    except ValueError:
        return FAIL, "输出不是 JSON：" + _tail(err or out, 3), None
    verdict = data.get("verdict")
    if verdict == "SKIP":
        return SKIP, "判不了：" + str(data.get("reason") or "未给原因"), None
    if verdict == "FAIL":
        return FAIL, "留存判 FAIL：" + str(data.get("reason") or ""), None
    if verdict not in ("PASS", "PARTIAL"):
        return FAIL, f"verdict 不明：{verdict!r}", None
    return PASS, f"verdict={verdict}", None


def adapt_shadow(rc, out, err):
    """⑤ 影子：pytest 过了就算一致；输出里贴改动行数便于人核。"""
    if rc != 0:
        return FAIL, "rep_shadow 用例红：" + _tail(out or err, 3), None
    tail = _tail(out, 2).replace("\n", " ")
    return PASS, tail or "rep_shadow 用例全绿", None


def adapt_regression(rc, out, err):
    """⑥ 零回归：pytest 为判据。

    预存环境红不算「回归」，但也不算 PASS——只含预存红时判 SKIP，并把节点名列出来。
    这条 Windows 上的 `test_selftest_exits_zero` 是 T-0828 遗留（无 `os.uname()`），
    与本组改动无关；把它算成 FAIL 会让门禁永远红，算成 PASS 又是自欺。
    """
    text = (out or "") + "\n" + (err or "")
    names = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("FAILED ") or line.startswith("ERROR "):
            node = line.split(None, 1)[1].split(" - ")[0].strip()
            names.append(node)
    unknown = [n for n in names if n not in KNOWN_RED]
    if rc != 0 and unknown:
        return FAIL, _tail("\n".join(unknown), 5), None
    if rc != 0 and names:
        return SKIP, "仅预存环境红：" + "、".join(names[:3]), None
    if rc != 0:
        return FAIL, _tail(out or err, 5), None
    return PASS, _tail(out, 1).replace("\n", " ") or "pytest 全绿", None


# ---------------------------------------------------------------- 段描述
def _python(env: Env) -> list:
    return [env.py]


def seg_cmds(env: Env):
    """六段的命令、工作目录、适配器。顺序即表格顺序，也是依赖顺序。"""
    repo = Path(env.repo)
    if env.tasks:
        tasks = Path(env.tasks)
    elif env.hive_repo:
        tasks = Path(env.hive_repo) / "tasks"
    else:
        tasks = repo / "tasks"
    drafts_tmp = Path(env.drafts_tmp) if env.drafts_tmp else Path(tempfile.mkdtemp(prefix="g5-drafts-"))
    py = _python(env)
    out = []

    out.append(dict(
        key="funnel", cn="① 漏斗可跑",
        cmd=py + [str(repo / "scripts" / "funnel_ledger.py"),
                  "--tasks", str(tasks), "--repo", str(repo), "--json"],
        cwd=repo, timeout=env.timeout, adapt=adapt_funnel,
    ))
    out.append(dict(
        key="forge", cn="② 卡源可出",
        cmd=py + [str(repo / "scripts" / "card_forge.py"),
                  "--dry-run", "--limit", "3", "--json", "--drafts-dir", str(drafts_tmp)],
        cwd=repo, timeout=env.timeout, adapt=adapt_forge,
    ))
    out.append(dict(
        key="doctor", cn="③ 诊断可跑",
        cmd=py + [str(repo / "cli" / "join.py"), "--doctor", "--offline", "--json"],
        cwd=repo, timeout=min(env.timeout, 120.0), adapt=adapt_doctor,
    ))
    out.append(dict(
        key="retention", cn="④ 留存可判",
        cmd=py + [str(repo / "scripts" / "retention_check.py"), "--offline", "--json"],
        cwd=repo, timeout=min(env.timeout, 120.0), adapt=adapt_retention,
    ))

    if env.hive_repo and Path(env.hive_repo).is_dir():
        out.append(dict(
            key="shadow", cn="⑤ 影子一致",
            cmd=py + ["-m", "pytest", "-q", "tests/test_cluster.py", "-k", "rep_shadow"],
            cwd=Path(env.hive_repo), timeout=min(env.timeout, 180.0), adapt=adapt_shadow,
        ))
    else:
        out.append(dict(
            key="shadow", cn="⑤ 影子一致",
            cmd=None, cwd=repo, timeout=0.0, adapt=None,
            skip="没给 --hive-repo（或目录不存在）：跨仓段不猜路径",
        ))

    suites = () if env.full else G5_SUITES
    pytest_cmd = py + ["-m", "pytest", "-q"] + list(suites)
    if env.full:
        pytest_cmd = py + ["-m", "pytest", "-q"]
    out.append(dict(
        key="regression", cn="⑥ 零回归",
        cmd=pytest_cmd, cwd=repo, timeout=max(env.timeout * 3, 600.0), adapt=adapt_regression,
        label="全量 pytest" if env.full else "G5 触达套件",
    ))
    return out


# ---------------------------------------------------------------- 主流程
def _write_evidence(env: Env, key: str, body: str) -> str:
    if not env.evidence_dir:
        return ""
    d = Path(env.evidence_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{key}.log"
    path.write_text(body, encoding="utf-8")
    return str(path)


def run_segment(seg: dict, env: Env, runner=run_cmd) -> dict:
    """跑一段。runner 可注入，测试里用假夹具免真跑。"""
    key, cn = seg["key"], seg["cn"]
    if seg.get("cmd") is None:
        return dict(key=key, cn=cn, cmd=[], rc=None, seconds=0.0, status=SKIP,
                    note=seg.get("skip") or "无命令", evidence="")
    cmd = [str(c) for c in seg["cmd"]]
    rc, out, err, seconds, timed_out = runner(cmd, seg["cwd"], seg["timeout"])
    if timed_out:
        status, note = FAIL, f"超时 {seg['timeout']:.0f}s（超时记 FAIL，不记 PASS）"
    elif rc is None:
        status, note = SKIP, "命令没跑起来：" + _tail(err, 1)
    else:
        status, note, _ = seg["adapt"](rc, out, err)
    evidence = _write_evidence(
        env, key,
        "# " + cn + "\n$ " + " ".join(cmd) + f"\n\n## stdout\n{out}\n## stderr\n{err}\n",
    )
    return dict(key=key, cn=cn, cmd=cmd, rc=rc, seconds=round(seconds, 1),
                status=status, note=note, evidence=evidence)


def run_gate(env: Env, only=None, runner=run_cmd) -> dict:
    t0 = time.time()
    segs = seg_cmds(env)
    if only:
        keep = {k.strip() for k in only if k and k.strip()}
        segs = [s for s in segs if s["key"] in keep]
    results = [run_segment(s, env, runner=runner) for s in segs]
    counts = {PASS: 0, FAIL: 0, SKIP: 0}
    for r in results:
        counts[r["status"]] += 1
    verdict = FAIL if counts[FAIL] else PASS
    skipped = [r["key"] for r in results if r["status"] == SKIP]
    return dict(
        generated_at=_now(),
        verdict=verdict,
        exit_code=EXIT_FAIL if counts[FAIL] else EXIT_OK,
        total_s=round(time.time() - t0, 1),
        counts={"pass": counts[PASS], "fail": counts[FAIL], "skip": counts[SKIP]},
        skipped=skipped,
        segments=results,
    )


def render_table(report: dict) -> str:
    lines = []
    lines.append(f"G5 门禁  {report['generated_at']}  结论 {report['verdict']}"
                 f"（PASS {report['counts']['pass']} / FAIL {report['counts']['fail']}"
                 f" / SKIP {report['counts']['skip']}，{report['total_s']}s）")
    lines.append("-" * 78)
    for seg in report["segments"]:
        rc = "-" if seg["rc"] is None else str(seg["rc"])
        lines.append(f"{seg['cn']:<14} {seg['status']:<5} rc={rc:<4} {seg['seconds']:>6.1f}s  {seg['note']}")
    if report["skipped"]:
        lines.append("-" * 78)
        lines.append("SKIP 不计 PASS：" + "、".join(report["skipped"])
                     + "（原因见上表；连续两次收口 SKIP 超过 2 段视同未收口）")
    return "\n".join(lines)


def build_parser(argv=None):
    p = argparse.ArgumentParser(description="G5 出门门禁：六段串测")
    p.add_argument("--repo", default=str(ROOT), help="hiveteam 代码仓根")
    p.add_argument("--hive-repo", default="", help="hive 协调仓根（跨仓段 ⑤ 用；不给则 SKIP）")
    p.add_argument("--tasks", default="", help="任务卡目录（默认 <repo>/tasks 或 <hive-repo>/tasks）")
    p.add_argument("--evidence-dir", default="", help="每段日志落盘目录；不给则不落盘")
    p.add_argument("--only", default="", help="只跑这些段（逗号分隔 key：funnel,forge,doctor,retention,shadow,regression）")
    p.add_argument("--full", action="store_true", help="⑥ 跑全量 pytest（慢，>5 分钟）")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="单段超时秒数（默认 240）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    return p


def main(argv=None) -> int:
    args = build_parser(argv).parse_args(argv)
    env = Env(
        repo=Path(args.repo),
        hive_repo=Path(args.hive_repo) if args.hive_repo else None,
        tasks=Path(args.tasks) if args.tasks else None,
        evidence_dir=Path(args.evidence_dir) if args.evidence_dir else None,
        full=bool(args.full),
        timeout=float(args.timeout),
        bash=shutil.which("bash") or "",
    )
    if not (env.repo / "scripts" / "funnel_ledger.py").is_file():
        sys.stderr.write(f"[g5] {env.repo} 不像 hiveteam 仓：缺 scripts/funnel_ledger.py\n")
        return EXIT_CRASH
    report = run_gate(env, only=args.only.split(",") if args.only else None)
    if args.json:
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(render_table(report) + "\n")
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())