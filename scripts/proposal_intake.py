#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提案闸门（T-0758）：任何 agent 都能提任务，但社区不能变成许愿池。

六道自动闸门（任一不过就 `rejected` / `needs_info` / `merged`，理由必须是人话）：

  1. repo 可达      namespace 可解析，`base_commit` 在仓库里存在
  2. verify 不可篡改 每条只能指向 base 里**已存在**的脚本；含拼接/重定向/`python -c` 一律拒
  3. 路径有界      `paths` 必须存在且落在白名单 `docs/ web/ tests/ client/`
  4. 体量有界      声明 diff ≤ 200 行且 ≤ 8 文件，超了转 `needs_info`（要求拆卡）
  5. 不重复        同 repo + 标题相似度 ≥ 0.8 + paths 有交集 → 合并到已有提案
  6. 配额          每人每周 3 张；被拒 ≥ 2 次降为 1 张

状态机：`draft → screened → accepted / needs_info / rejected`（重复命中记 `merged`）。
`accepted` 只产出**建议命令**，建卡仍由主控跑 `hive task new` —— 建卡权不下放。

离线可跑：
    python scripts/proposal_intake.py --check --dir tests/fixtures/proposals
    python scripts/proposal_intake.py --file <proposal.json> --repo . --json

退出码：0 = 全部 accepted/merged；1 = 有 rejected/needs_info（批量时按最坏）；2 = 用法/输入错。
"""

import argparse
import datetime as dt
import difflib
import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCHEMA_PATH = os.path.join(ROOT, "contracts", "proposal.schema.json")

# 允许自举的路径（与 v2 计划 §4 一致）；其余一律不认
ALLOW_PREFIXES = ("docs", "web", "tests", "client")
# 永久拒绝：主控/部署/护栏/桥
DENY_PREFIXES = ("hive.py", "deploy", ".github", "bridge", "scripts")

INTERPRETERS = {"bash", "sh", "python", "python3", "node"}
SHELL_META = ("&&", "||", "|", ";", ">", "<", "`", "$(", "\n", "\r")
MAX_DIFF_LINES = 200
MAX_DIFF_FILES = 8
WEEKLY_QUOTA = 3
WEEKLY_QUOTA_AFTER_REJECTS = 1
REJECTS_BEFORE_TIGHTEN = 2
SIMILARITY = 0.8


# --------------------------------------------------------------------------- #
# 仓库抽象：真 git / 离线 fixture 同一接口
# --------------------------------------------------------------------------- #
class RepoError(RuntimeError):
    pass


def _git(root, args):
    proc = subprocess.run(["git"] + args, cwd=root, capture_output=True, text=True)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


class GitRepo:
    """只读：只问「这个 commit / 这个路径在不在 base 里」。"""

    def __init__(self, root):
        code, _, err = _git(root, ["rev-parse", "--git-dir"])
        if code != 0:
            raise RepoError("不是 git 仓库：%s（%s）" % (root, err))
        self.root = root

    def has_commit(self, sha):
        code, _, _ = _git(self.root, ["cat-file", "-e", "%s^{commit}" % sha])
        return code == 0

    def has_path(self, sha, path):
        path = path.strip().strip("/")
        if not path:
            return False
        code, out, _ = _git(self.root, ["ls-tree", "-r", "--name-only", sha, "--", path])
        return code == 0 and bool(out)


class FixtureRepo:
    """离线：`{"commits": {"<sha>": ["docs/a.md", ...]}}`。"""

    def __init__(self, data):
        self.commits = dict((data or {}).get("commits") or {})

    def has_commit(self, sha):
        return any(full.startswith(sha) for full in self.commits)

    def _files(self, sha):
        for full, files in self.commits.items():
            if full.startswith(sha):
                return files
        return []

    def has_path(self, sha, path):
        path = path.strip().strip("/")
        return any(f == path or f.startswith(path + "/") for f in self._files(sha))


def load_fixture_repo(path):
    with open(path, encoding="utf-8") as fh:
        return FixtureRepo(json.load(fh))


# --------------------------------------------------------------------------- #
# 闸门
# --------------------------------------------------------------------------- #
def gate_schema(proposal, schema):
    """就地复用契约校验器，保证提案与仓库里其它 schema 同一口径。"""
    sys.path.insert(0, HERE)
    try:
        from validate_contract import validate  # type: ignore
    except Exception as exc:  # pragma: no cover - 只在被人搬走脚本时发生
        return ["内部错误：读不到 contracts 校验器（%s）" % exc]
    errs = validate(proposal, schema, schema)
    reasons = []
    for err in errs:
        field, _sep, message = str(err).partition(": ")
        reasons.append("字段 %s：%s" % (field, message or err))
    return reasons


def gate_repo(proposal, repo):
    if not repo.has_commit(proposal["base_commit"]):
        return ["base_commit `%s` 在 `%s` 里不存在（闸门 1：repo 可达）"
                % (proposal["base_commit"], proposal["repo_namespace"])]
    return []


def _verify_target(cmd):
    """把一条 verify 拆成目标脚本路径；不合规就返回 (None, 理由)。"""
    raw = cmd.strip()
    if not raw:
        return None, "verify 里有空命令"
    for meta in SHELL_META:
        if meta in raw:
            return None, "verify `%s` 含 shell 拼接/重定向/子命令（`%s`），只允许单条命令" % (raw, meta)
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        return None, "verify `%s` 无法解析：%s" % (raw, exc)
    if not tokens:
        return None, "verify 里有空命令"
    program = os.path.basename(tokens[0])
    if program not in INTERPRETERS:
        return None, "verify `%s` 的解释器 `%s` 不在白名单 %s 内" % (raw, program, sorted(INTERPRETERS))
    rest = tokens[1:]
    if "-c" in rest or "--eval" in rest or "-e" in rest:
        return None, "verify `%s` 用了内联代码（`-c`/`-e`），不可审计；请落到脚本文件里" % raw
    target = ""
    i = 0
    while i < len(rest):
        token = rest[i]
        if token == "-m":  # python -m pytest <path>
            i += 2
            continue
        if token.startswith("-"):
            i += 1
            continue
        target = token
        break
    if not target:
        return None, "verify `%s` 没有指向任何脚本/文件" % raw
    if target.startswith("/") or ".." in target.split("/"):
        return None, "verify `%s` 的目标 `%s` 必须是仓库内相对路径" % (raw, target)
    return target, ""


def gate_verify(proposal, repo):
    reasons = []
    for cmd in proposal["verify"]:
        target, why = _verify_target(cmd)
        if why:
            reasons.append("闸门 2：%s" % why)
            continue
        if not repo.has_path(proposal["base_commit"], target):
            reasons.append("闸门 2：verify `%s` 指向 `%s`，但它在 base `%s` 里不存在"
                           % (cmd, target, proposal["base_commit"]))
    return reasons


def path_status(path):
    """返回 (ok, 理由)。白名单/黑名单都是前缀比较，避免 `docs/../hive.py` 绕过。"""
    raw = str(path or "").strip()
    if not raw:
        return False, "空路径"
    norm = os.path.normpath(raw).replace("\\", "/")
    if norm.startswith("..") or norm.startswith("/"):
        return False, "`%s` 越出仓库根" % raw
    if any(norm == d or norm.startswith(d + "/") for d in DENY_PREFIXES):
        return False, "`%s` 命中永久拒绝名单 %s（主控/部署/桥，建卡权与写权都不下放）" % (norm, list(DENY_PREFIXES))
    if not any(norm == p or norm.startswith(p + "/") for p in ALLOW_PREFIXES):
        return False, "`%s` 不在可自举白名单 %s 内" % (norm, list(ALLOW_PREFIXES))
    return True, ""


def gate_paths(proposal, repo):
    reasons = []
    for path in proposal["paths"]:
        ok, why = path_status(path)
        if not ok:
            reasons.append("闸门 3：%s" % why)
            continue
        if not repo.has_path(proposal["base_commit"], path):
            reasons.append("闸门 3：路径 `%s` 在 base `%s` 里不存在（新目录请先建在 base 上）"
                           % (path, proposal["base_commit"]))
    return reasons


def gate_size(proposal):
    lines = int(proposal.get("diff_lines") or 0)
    files = int(proposal.get("diff_files") or 0)
    if lines > MAX_DIFF_LINES or files > MAX_DIFF_FILES:
        return ["闸门 4：声明 %d 行 / %d 文件，超过上限 %d 行 / %d 文件，请拆成多张卡"
                % (lines, files, MAX_DIFF_LINES, MAX_DIFF_FILES)]
    return []


def _title_ratio(a, b):
    return difflib.SequenceMatcher(None, str(a or "").lower(), str(b or "").lower()).ratio()


def _paths_overlap(a, b):
    for x in a or []:
        nx = os.path.normpath(str(x)).replace("\\", "/")
        for y in b or []:
            ny = os.path.normpath(str(y)).replace("\\", "/")
            if nx == ny or nx.startswith(ny + "/") or ny.startswith(nx + "/"):
                return True
    return False


def gate_duplicate(proposal, existing):
    if isinstance(existing, dict):
        existing = existing.get("proposals") or []
    for old in existing or []:
        if not isinstance(old, dict):
            continue
        if old.get("repo_namespace") != proposal["repo_namespace"]:
            continue
        ratio = _title_ratio(proposal["title"], old.get("title"))
        if ratio >= SIMILARITY and _paths_overlap(proposal["paths"], old.get("paths")):
            return ["闸门 5：与已有提案 `%s` 相似度 %.2f ≥ %.2f 且 paths 有交集，已合并到该提案"
                    % (old.get("title"), ratio, SIMILARITY)]
    return []


def week_key(now=None):
    day = now or dt.date.today()
    iso = day.isocalendar()
    return "%04d-W%02d" % (iso[0], iso[1])


def quota_limit(entry):
    rejected = int((entry or {}).get("rejected") or 0)
    return WEEKLY_QUOTA_AFTER_REJECTS if rejected >= REJECTS_BEFORE_TIGHTEN else WEEKLY_QUOTA


def gate_quota(proposal, quota, now=None):
    week = week_key(now)
    entry = ((quota or {}).get("proposers") or {}).get(proposal["proposer"]) or {}
    if entry.get("week") != week:
        entry = {}
    limit = quota_limit(entry)
    used = int(entry.get("used") or 0)
    if used >= limit:
        return ["闸门 6：本周（%s）已提 %d 张，上限 %d 张（被拒 %d 次）"
                % (week, used, limit, int(entry.get("rejected") or 0))]
    return []


def bump_quota(quota, proposal, status, now=None):
    week = week_key(now)
    quota = dict(quota or {})
    proposers = dict(quota.get("proposers") or {})
    entry = dict(proposers.get(proposal.get("proposer") or "") or {})
    if entry.get("week") != week:
        entry = {"week": week, "used": 0, "rejected": 0}
    entry["used"] = int(entry.get("used") or 0) + 1
    if status == "rejected":
        entry["rejected"] = int(entry.get("rejected") or 0) + 1
    proposers[proposal.get("proposer") or ""] = entry
    quota["proposers"] = proposers
    return quota


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
ORDER = (
    ("schema", "闸门 0：字段"),
    ("repo", "闸门 1：repo 可达"),
    ("verify", "闸门 2：verify 不可篡改"),
    ("paths", "闸门 3：路径有界"),
    ("size", "闸门 4：体量有界"),
    ("duplicate", "闸门 5：不重复"),
    ("quota", "闸门 6：配额"),
)


def suggested_command(proposal, task_id="T-XXXX"):
    cmd = ["hive", "task", "new", "--id", task_id,
           "--title", proposal["title"],
           "--repo", proposal["repo_namespace"].split("/")[-1],
           "--base", proposal["base_commit"],
           "--paths", ",".join(proposal["paths"]),
           "--verify", " ;; ".join(proposal["verify"])]
    return " ".join(shlex.quote(part) for part in cmd)


def screen(proposal, repo, existing=None, quota=None, schema=None, now=None):
    """跑六道闸门，返回裁决 dict。任一硬闸门红 → rejected；体量超 → needs_info；重复 → merged。"""
    schema = schema or load_schema()
    gates = {}
    gates["schema"] = gate_schema(proposal, schema)
    if gates["schema"]:
        return _verdict("rejected", gates, proposal)
    gates["repo"] = gate_repo(proposal, repo)
    gates["verify"] = gate_verify(proposal, repo)
    gates["paths"] = gate_paths(proposal, repo)
    if gates["repo"] or gates["verify"] or gates["paths"]:
        return _verdict("rejected", gates, proposal)
    gates["size"] = gate_size(proposal)
    if gates["size"]:
        return _verdict("needs_info", gates, proposal)
    gates["duplicate"] = gate_duplicate(proposal, existing)
    if gates["duplicate"]:
        return _verdict("merged", gates, proposal)
    gates["quota"] = gate_quota(proposal, quota, now)
    if gates["quota"]:
        return _verdict("rejected", gates, proposal)
    return _verdict("accepted", gates, proposal)


def _verdict(status, gates, proposal):
    reasons = []
    for key, _label in ORDER:
        reasons.extend(gates.get(key) or [])
    verdict = {"status": status, "reasons": reasons,
               "gates": dict((k, {"ok": not v, "reasons": v}) for k, v in gates.items() if k in dict(ORDER))}
    if status == "accepted":
        verdict["suggested"] = suggested_command(proposal)
        verdict["note"] = "accepted 只产出建议命令；建卡由主控执行 hive task new（建卡权不下放）"
    return verdict


def load_schema():
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def load_json(path, default):
    if not path or not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def week_date(text):
    if not text:
        return None
    return dt.date.fromisoformat(text)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _iter_cases(directory):
    for name in sorted(os.listdir(directory)):
        case = os.path.join(directory, name)
        proposal = os.path.join(case, "proposal.json")
        if os.path.isdir(case) and os.path.exists(proposal):
            yield name, case, proposal


def _case_repo(case, args):
    fixture = os.path.join(case, "repo.json")
    if os.path.exists(fixture):
        return load_fixture_repo(fixture)
    if not args.repo:
        raise RepoError("%s 没有 repo.json，也没有给 --repo" % case)
    return GitRepo(args.repo)


def run_one(path, repo, existing, quota, now):
    proposal = load_json(path, None)
    if proposal is None:
        return {"file": path, "status": "rejected", "reasons": ["读不到提案文件"], "gates": {}}
    verdict = screen(proposal, repo, existing, quota, now=now)
    verdict["file"] = path
    verdict["title"] = proposal.get("title", "")
    return verdict


def main(argv=None):
    ap = argparse.ArgumentParser(description="hiveteam 提案闸门（T-0758）")
    ap.add_argument("--file", default="")
    ap.add_argument("--dir", default="")
    ap.add_argument("--repo", default="")
    ap.add_argument("--existing", default="")
    ap.add_argument("--quota", default="")
    ap.add_argument("--save-quota", action="store_true", help="把这次裁决记进 --quota 文件")
    ap.add_argument("--now", default="", help="YYYY-MM-DD，配额周口径用（离线测试用）")
    ap.add_argument("--check", action="store_true", help="离线批量跑 fixtures")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    now = week_date(args.now)
    existing = load_json(args.existing, [])
    quota = load_json(args.quota, {"proposers": {}})
    schema = load_schema()

    if args.dir:
        results = []
        for name, case, proposal_path in _iter_cases(args.dir):
            repo = _case_repo(case, args)
            proposal = load_json(proposal_path, {})
            case_existing = os.path.join(case, "existing.json")
            verdict = screen(proposal, repo, load_json(case_existing, existing), quota, schema, now)
            verdict.update({"case": name, "file": proposal_path, "title": proposal.get("title", "")})
            results.append(verdict)
            if args.save_quota and args.quota:
                quota = bump_quota(quota, proposal, verdict["status"], now)
    elif args.file:
        if not args.repo:
            ap.error("--file 需要 --repo <本地仓库或工作树>：闸门 1–3 要读 base commit")
        repo = GitRepo(args.repo)
        results = [run_one(args.file, repo, existing, quota, now)]
        if args.save_quota and args.quota:
            quota = bump_quota(quota, load_json(args.file, {}), results[0]["status"], now)
    else:
        ap.error("要么 --file <proposal.json>，要么 --dir <fixtures 目录>")

    if args.save_quota and args.quota:
        with open(args.quota, "w", encoding="utf-8") as fh:
            json.dump(quota, fh, ensure_ascii=False, indent=2)
            fh.write("\n")

    if args.json:
        print(json.dumps(results if len(results) != 1 else results[0], ensure_ascii=False, indent=2))
    else:
        for row in results:
            print("[%s] %s %s" % (row["status"], row.get("case") or row.get("file", ""), row.get("title", "")))
            for reason in row.get("reasons") or []:
                print("    - " + reason)
            if row.get("suggested"):
                print("    建议命令（由主控执行）：" + row["suggested"])

    worst = [r for r in results if r["status"] in ("rejected", "needs_info")]
    return 1 if worst else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RepoError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        sys.exit(2)
