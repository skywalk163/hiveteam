#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""受限自动合入（M2）：七条护栏 + 审计留痕 + 熔断 + 三层回滚。

设计前提（`docs/agent-社区-开发计划-v1.md` §1 冲突 B、§2）：

* 外部 agent **永远拿不到 `main` 的 push 权**。所谓「自动合入」是**主控侧代跑
  `hive land`**，不是把合入权下放给外部钥；
* 合入授权是**卡属性**而不是身份属性——卡面 `auto-land: allow` 才可能自动合入，
  缺省一律人工。这一步把风险从「信任某个 agent」降到「信任某张有界的小卡」。

七条硬门禁（全满足才合，任一不满足 → 退回人工，绝不放行）：

1. verify 全绿；
2. 租约 fencing 通过（租约被回收/接管 → 整条拒收）；
3. 路径白名单（碰 `hive.py` / `deploy/` / `.github/` / `scripts/` / `bridge/` 一律拒）；
4. 体量上限（行数 ≤ N、文件 ≤ M，卡面可声明，缺省 200 行 / 8 文件）；
5. 单 PR 单意图（改动集合 ⊆ `auto-land.paths`，且 ⊆ 卡面 `paths`）；
6. 审计留痕（自动合入必写一条 `card.landed`，带 commit + 护栏快照，可一键 revert）；
7. 熔断（连续 K 次被 revert 或 NIP-56 举报累计 ≥ 阈值 → 降级只读 + 人工审）。

三层回滚：全局开关（`HIVE_AUTO_LAND=0`）→ 单卡撤标（删掉 `auto-land` 字段）→
`git revert <已合入 commit>`。

本模块**零第三方依赖**、不直接改 `main`：真正合入由 `hive.py land <tid> --apply`
完成（本模块只决定「让不让它跑」），合入后写审计并刷新熔断状态。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "DEFAULT_MAX_LINES",
    "DEFAULT_MAX_FILES",
    "DEFAULT_REVERT_STREAK",
    "DEFAULT_REPORT_THRESHOLD",
    "HARD_DENY",
    "CardPolicy",
    "Guards",
    "Decision",
    "BreakerStore",
    "AuditLog",
    "AutoLander",
    "GUARD_NAMES",
]

GUARD_NAMES = (
    "card",
    "verify",
    "fencing",
    "paths",
    "size",
    "intent",
    "audit",
    "breaker",
)

DEFAULT_MAX_LINES = 200
DEFAULT_MAX_FILES = 8
DEFAULT_REVERT_STREAK = 3
DEFAULT_REPORT_THRESHOLD = 3

# 主控面：自动合入**永远**不许碰这些路径（比人工 land 更严，人工仍可 review 后放行）
HARD_DENY = (
    "hive.py",
    "deploy/",
    ".github/",
    "scripts/",
    "bridge/",
)

AUTO_LAND_KEY = "auto-land"


# --------------------------------------------------------------------------- #
# 卡面策略
# --------------------------------------------------------------------------- #
@dataclass
class CardPolicy:
    """一张卡声明了什么（只看卡面，不看谁在做）。"""

    task: str = ""
    allow: bool = False
    paths: list[str] = field(default_factory=list)
    max_lines: int = DEFAULT_MAX_LINES
    max_files: int = DEFAULT_MAX_FILES
    card_paths: list[str] = field(default_factory=list)
    open_card: bool = False
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_card(cls, card: dict) -> "CardPolicy":
        card = card or {}
        raw_all = card.get(AUTO_LAND_KEY)
        # 两种写法都认：`auto-land: allow` 与 `auto-land: {allow: true, paths: [...]}`
        allow = False
        paths: list[str] = []
        max_lines = DEFAULT_MAX_LINES
        max_files = DEFAULT_MAX_FILES
        if isinstance(raw_all, dict):
            allow = _truthy(raw_all.get("allow"))
            paths = _str_list(raw_all.get("paths"))
            max_lines = _int_or(raw_all.get("max_lines"), DEFAULT_MAX_LINES)
            max_files = _int_or(raw_all.get("max_files"), DEFAULT_MAX_FILES)
        else:
            allow = str(raw_all or "").strip().lower() in (
                "allow", "true", "yes", "on", "1", "auto")
        # 卡面扁平写法（与 `auto-land: allow` 并存时以显式字段为准）
        flat_paths = _str_list(card.get("auto-land.paths"))
        if flat_paths:
            paths = flat_paths
        max_lines = _int_or(card.get("auto-land.max_lines"), max_lines)
        max_files = _int_or(card.get("auto-land.max_files"), max_files)
        if not allow:
            paths = []
        return cls(
            task=str(card.get("id") or card.get("task") or ""),
            allow=allow,
            paths=[_norm(p) for p in paths],
            max_lines=max_lines,
            max_files=max_files,
            card_paths=[_norm(p) for p in _str_list(card.get("paths"))],
            open_card=_truthy(card.get("open")),
            raw=dict(card),
        )

    def to_dict(self) -> dict:
        return {
            "task": self.task,
            "allow": self.allow,
            "paths": list(self.paths),
            "max_lines": self.max_lines,
            "max_files": self.max_files,
            "card_paths": list(self.card_paths),
            "open": self.open_card,
        }


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "yes", "on", "1", "allow")


def _str_list(value) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        return [v.strip() for v in re.split(r"[,\s]+", value) if v.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _int_or(value, default):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return int(default)
    return number if number > 0 else int(default)


def _norm(path: str) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip("/")


# --------------------------------------------------------------------------- #
# 卡面读取（只读协调仓的 tasks/，不调 hive.py、不碰数据库）
# --------------------------------------------------------------------------- #
def parse_card_frontmatter(text: str) -> dict:
    """解析 hive 卡面 frontmatter：`key: value` 标量与 `  - item` 列表。

    只为本模块服务（要 `id` / `paths` / `auto-land*` / `fence` / `open`），
    不追求完整 YAML 语义：遇到不认识的嵌套结构就当字符串。
    """
    if not isinstance(text, str) or not text.startswith("---\n"):
        return {}
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}
    data: dict = {}
    key = None
    for raw in text[4:end].splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw.startswith("  - ") or raw.startswith("- "):
            if key and isinstance(data.get(key), list):
                data[key].append(raw.split("- ", 1)[1].strip().strip("'\""))
            continue
        if ":" not in raw:
            continue
        name, value = raw.split(":", 1)
        name, value = name.strip(), value.strip().strip("'\"")
        if not value:
            data[name], key = [], name
        else:
            data[name], key = value, None
    return data


def find_card_file(hive_dir, task: str):
    """在 `tasks/*.md` 与 `tasks/<project>/*.md` 里找一张卡（只读）。"""
    tasks_dir = Path(hive_dir) / "tasks"
    if not tasks_dir.is_dir():
        return None
    candidates = [tasks_dir / ("%s.md" % task)]
    try:
        candidates.extend(sorted(tasks_dir.glob("*/%s.md" % task)))
    except OSError:
        pass
    for path in candidates:
        if path.is_file():
            return path
    return None


def load_card(hive_dir, task: str) -> dict:
    path = find_card_file(hive_dir, task)
    if path is None:
        raise FileNotFoundError("协调仓里没有卡 %s（找过 tasks/*.md 与 tasks/<project>/*.md）" % task)
    data = parse_card_frontmatter(path.read_text(encoding="utf-8", errors="replace"))
    data.setdefault("id", task)
    return data


# --------------------------------------------------------------------------- #
# 护栏判定
# --------------------------------------------------------------------------- #
@dataclass
class GuardResult:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict:
        return {"guard": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class Decision:
    allow: bool
    task: str = ""
    guards: list[GuardResult] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    snapshot: dict = field(default_factory=dict)
    action: str = ""

    def to_dict(self) -> dict:
        return {
            "allow": self.allow,
            "task": self.task,
            "action": self.action or ("auto-land" if self.allow else "manual"),
            "reasons": list(self.reasons),
            "guards": [g.to_dict() for g in self.guards],
            "snapshot": self.snapshot,
        }

    def summary(self) -> str:
        head = "允许自动合入" if self.allow else "退回人工"
        lines = ["%s · %s" % (self.task or "<task>", head)]
        for g in self.guards:
            lines.append("  [%s] %s%s" % ("PASS" if g.ok else "FAIL", g.name,
                                          ("  " + g.detail) if g.detail else ""))
        for reason in self.reasons:
            lines.append("  - " + reason)
        return "\n".join(lines)


def _denied(path: str) -> str:
    """返回命中的拒绝前缀（没命中返回空串）。"""
    clean = _norm(path)
    for deny in HARD_DENY:
        if deny.endswith("/"):
            if clean == deny[:-1] or clean.startswith(deny):
                return deny
        elif clean == deny:
            return deny
    return ""


def _under(path: str, prefixes: list[str]) -> bool:
    clean = _norm(path)
    for prefix in prefixes:
        if not prefix:
            continue
        if prefix.endswith("**"):
            base = prefix[:-2].strip("/")
            if clean == base or clean.startswith(base + "/"):
                return True
        elif prefix.endswith("/"):
            if clean.startswith(prefix):
                return True
        elif clean == prefix or clean.startswith(prefix + "/"):
            return True
    return False


class Guards:
    """七条护栏的纯函数实现（不做 IO，便于单测与审计快照）。"""

    @staticmethod
    def verify(result: dict) -> GuardResult:
        entries = (result or {}).get("verify") or []
        if not entries:
            return GuardResult("verify", False, "结果里没有 verify 记录（无法证明跑过验收）")
        bad = [e for e in entries if int(e.get("code", 1)) != 0]
        if bad:
            codes = ", ".join("%s→%s" % (e.get("cmd", "?"), e.get("code")) for e in bad[:3])
            return GuardResult("verify", False, "verify 有非零退出：%s" % codes)
        return GuardResult("verify", True, "%d 条 verify 全绿" % len(entries))

    @staticmethod
    def fencing(card: dict, result: dict, claim: dict) -> GuardResult:
        result = result or {}
        card = card or {}
        claim = claim or {}
        if result.get("status") not in ("done", None):
            return GuardResult("fencing", False, "结果状态不是 done：%s" % result.get("status"))
        card_fence = int(card.get("fence") or 0)
        res_fence = result.get("fence")
        if res_fence is None:
            # 老结果没有 fence：只能靠 lease_id 判定，信息不足不放行
            return GuardResult("fencing", False, "结果没有 fence，无法证明租约未被接管")
        if int(res_fence) < card_fence:
            return GuardResult(
                "fencing", False,
                "结果 fence=%s 小于卡面 fence=%s（租约已被回收/接管）" % (res_fence, card_fence))
        res_lease = str(result.get("lease_id") or "")
        cur_lease = str(claim.get("lease_id") or "")
        if res_lease and cur_lease and res_lease != cur_lease:
            return GuardResult(
                "fencing", False,
                "结果 lease_id=%s… 与当前租约 %s… 不一致（租约被接管）"
                % (res_lease[:8], cur_lease[:8]))
        return GuardResult("fencing", True, "fence=%s ≥ 卡面 %s" % (res_fence, card_fence))

    @staticmethod
    def paths(policy: CardPolicy, files: list[str]) -> GuardResult:
        if not files:
            return GuardResult("paths", False, "改动文件为空（零改动的结果不该自动合入）")
        hit = [f for f in files if _denied(f)]
        if hit:
            return GuardResult("paths", False,
                               "撞主控面硬拒绝：%s" % ", ".join(hit[:3]))
        return GuardResult("paths", True, "%d 个文件都不在主控面" % len(files))

    @staticmethod
    def size(policy: CardPolicy, files: list[str], lines: int) -> GuardResult:
        if len(files) > policy.max_files:
            return GuardResult("size", False,
                               "文件数 %d 超过上限 %d" % (len(files), policy.max_files))
        if lines > policy.max_lines:
            return GuardResult("size", False,
                               "diff %d 行超过上限 %d" % (lines, policy.max_lines))
        return GuardResult("size", True, "%d 文件 / %d 行（上限 %d / %d）"
                           % (len(files), lines, policy.max_files, policy.max_lines))

    @staticmethod
    def intent(policy: CardPolicy, files: list[str]) -> GuardResult:
        if not policy.paths:
            return GuardResult("intent", False,
                               "卡面没有声明 auto-land.paths（自动合入必须显式声明范围）")
        outside = [f for f in files if not _under(f, policy.paths)]
        if outside:
            return GuardResult("intent", False,
                               "超出 auto-land.paths：%s" % ", ".join(outside[:3]))
        if policy.card_paths:
            stray = [f for f in files if not _under(f, policy.card_paths)]
            if stray:
                return GuardResult("intent", False,
                                   "超出卡面 paths：%s" % ", ".join(stray[:3]))
        return GuardResult("intent", True, "全部落在 %s" % ", ".join(policy.paths))


# --------------------------------------------------------------------------- #
# 熔断状态
# --------------------------------------------------------------------------- #
class BreakerStore:
    """按 agent 记「连续被 revert 次数」与「举报数」；触发即降级。"""

    def __init__(self, path, *, revert_streak=DEFAULT_REVERT_STREAK,
                 report_threshold=DEFAULT_REPORT_THRESHOLD, now=None):
        self.path = Path(path)
        self.revert_streak = int(revert_streak)
        self.report_threshold = int(report_threshold)
        self._now = now or (lambda: time.time())
        self._data = self._load()

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"agents": {}}
        if not isinstance(raw, dict) or not isinstance(raw.get("agents"), dict):
            return {"agents": {}}
        return raw

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def _row(self, agent: str) -> dict:
        agents = self._data.setdefault("agents", {})
        row = agents.get(agent)
        if not isinstance(row, dict):
            row = agents[agent] = {
                "revert_streak": 0, "reverts": 0, "reports": 0,
                "degraded": False, "degraded_at": "", "reason": "",
            }
        return row

    # -- 查询 -----------------------------------------------------------
    def state(self, agent: str) -> dict:
        return dict(self._row(agent))

    def is_degraded(self, agent: str) -> bool:
        return bool(self._row(agent).get("degraded"))

    def report_count(self, agent: str) -> int:
        """举报计数只读视图（T-0764 反刷检测用来核对是否已达阈值）。"""
        return int(self._row(agent).get("reports") or 0)

    def check(self, agent: str) -> GuardResult:
        row = self._row(agent)
        if row.get("degraded"):
            return GuardResult("breaker", False,
                               "agent %s 已降级（%s）" % (agent, row.get("reason") or "熔断"))
        if int(row.get("revert_streak") or 0) >= self.revert_streak:
            return GuardResult("breaker", False,
                               "agent %s 连续被 revert %d 次 ≥ 阈值 %d"
                               % (agent, int(row.get("revert_streak") or 0), self.revert_streak))
        if int(row.get("reports") or 0) >= self.report_threshold:
            return GuardResult("breaker", False,
                               "agent %s 举报累计 %d ≥ 阈值 %d"
                               % (agent, int(row.get("reports") or 0), self.report_threshold))
        return GuardResult("breaker", True,
                           "revert_streak=%s reports=%s"
                           % (row.get("revert_streak", 0), row.get("reports", 0)))

    # -- 记账 -----------------------------------------------------------
    def note_success(self, agent: str) -> None:
        row = self._row(agent)
        if row.get("revert_streak"):
            row["revert_streak"] = 0
            self._save()

    def note_revert(self, agent: str) -> dict:
        row = self._row(agent)
        row["revert_streak"] = int(row.get("revert_streak") or 0) + 1
        row["reverts"] = int(row.get("reverts") or 0) + 1
        if row["revert_streak"] >= self.revert_streak:
            row["degraded"] = True
            row["degraded_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            row["reason"] = "连续 revert %d 次" % row["revert_streak"]
        self._save()
        return dict(row)

    def note_report(self, agent: str) -> dict:
        row = self._row(agent)
        row["reports"] = int(row.get("reports") or 0) + 1
        if row["reports"] >= self.report_threshold:
            row["degraded"] = True
            row["degraded_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            row["reason"] = "举报累计 %d 条" % row["reports"]
        self._save()
        return dict(row)

    def recover(self, agent: str, *, by_human=False) -> dict:
        """恢复只能由人钥重新担保（这里用 `by_human` 显式声明，不做代签）。"""
        row = self._row(agent)
        if not by_human:
            raise PermissionError("恢复降级必须由人执行（--by-human），不接受 agent 自助恢复")
        row["degraded"] = False
        row["revert_streak"] = 0
        row["reports"] = 0
        row["degraded_at"] = ""
        row["reason"] = ""
        self._save()
        return dict(row)


# --------------------------------------------------------------------------- #
# 审计留痕
# --------------------------------------------------------------------------- #
class AuditLog:
    """`card.landed` 审计记录：一行一个 JSON，带 commit 与护栏快照。"""

    def __init__(self, path):
        self.path = Path(path)

    def append(self, decision: Decision, *, commit="", branch="", agent="", extra=None) -> dict:
        record = {
            "type": "card.landed",
            "task": decision.task,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "agent": agent,
            "commit": commit,
            "branch": branch,
            "action": "auto-land",
            "guards": [g.to_dict() for g in decision.guards],
            "snapshot": decision.snapshot,
            "revert": ("git revert %s" % commit) if commit else "",
        }
        if extra:
            record.update(extra)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def tail(self, limit=20) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for raw in lines[-max(0, int(limit)):]:
            try:
                out.append(json.loads(raw))
            except ValueError:
                continue
        return out


# --------------------------------------------------------------------------- #
# 编排：算护栏 → （可选）代跑 hive land → 审计
# --------------------------------------------------------------------------- #
class AutoLander:
    """把「卡 + 结果 + 当前租约 + diff」变成一条可审计的合入决定。"""

    def __init__(self, *, hive_dir, repo, breaker=None, audit=None,
                 python=None, land_cmd=None, now=None):
        self.hive_dir = Path(hive_dir)
        self.repo = Path(repo)
        self.python = python or "python3"
        self.breaker = breaker
        self.audit = audit
        self._land_cmd = land_cmd
        self._now = now or (lambda: time.time())

    # -- 取数（只读） ---------------------------------------------------
    def _hive(self, *args) -> dict:
        cmd = [self.python, str(self.hive_dir / "hive.py")] + list(args)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("HIVE_SYNC_NO_AUTOSYNC", "1")
        proc = subprocess.run(cmd, cwd=str(self.hive_dir), capture_output=True, env=env)
        if proc.returncode != 0:
            raise RuntimeError("hive %s 失败：%s" % (
                " ".join(args), (proc.stderr or b"").decode("utf-8", "replace").strip()[-300:]))
        return json.loads((proc.stdout or b"{}").decode("utf-8", "replace") or "{}")

    def card(self, task: str) -> dict:
        return load_card(self.hive_dir, task)

    def result(self, task: str) -> dict:
        return self._hive("result", task, "--json")

    def claim(self, task: str) -> dict:
        """当前租约信息：默认留空。

        `hive.py` 没有「查当前 claim」的只读子命令，而卡面 `fence` 在每次回收/重派
        时都会 +1（T-0206），所以「结果 fence ≥ 卡面 fence」本身就已经能抓住
        「租约被接管」。调用方手上若有当前 lease（例如从集群快照读的），
        可以经 `claim=` 传进来做更严的 lease_id 比对。
        """
        return {}

    def diff(self, base: str, head: str) -> tuple[list[str], int]:
        """`git diff --numstat base...head` → (文件列表, 总行数)。"""
        proc = subprocess.run(
            ["git", "-C", str(self.repo), "diff", "--numstat", "%s...%s" % (base, head)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError("git diff 失败：%s" % (proc.stderr or "").strip()[-300:])
        files, lines = [], 0
        for raw in (proc.stdout or "").splitlines():
            parts = raw.split("\t")
            if len(parts) < 3:
                continue
            add, sub, path = parts[0], parts[1], parts[2]
            files.append(path)
            for value in (add, sub):
                try:
                    lines += int(value)
                except ValueError:
                    lines += 0      # 二进制文件给 "-"，按 0 行计
        return files, lines

    # -- 判定 -----------------------------------------------------------
    def evaluate(self, task: str, *, card=None, result=None, claim=None) -> Decision:
        card = card if card is not None else self.card(task)
        result = result if result is not None else self.result(task)
        claim = claim if claim is not None else self.claim(task)
        policy = CardPolicy.from_card(card)
        guards: list[GuardResult] = []
        snapshot = {
            "task": task,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "policy": policy.to_dict(),
            "result": {k: result.get(k) for k in
                       ("status", "agent", "branch", "head", "fence", "lease_id", "duration_s")},
            "claim": {"lease_id": claim.get("lease_id"), "fence": claim.get("fence")},
            "diff": {},
        }

        # 0) 卡属性：没有显式 auto-land 就一定是人工
        if not policy.allow:
            guards.append(GuardResult("card", False, "卡面没有 auto-land: allow（缺省人工）"))
            return Decision(False, task, guards, ["缺省人工：未显式标 auto-land"], snapshot)
        guards.append(GuardResult("card", True, "auto-land: allow"))

        # 1/2) verify、fencing
        guards.append(Guards.verify(result))
        guards.append(Guards.fencing(card, result, claim))

        # 3/4/5) 需要 diff：拿不到 diff 一律不放行
        base = str(result.get("base") or card.get("base") or "main")
        head = str(result.get("head") or "")
        try:
            files, lines = self.diff(base, head)
        except Exception as exc:  # noqa: BLE001 - 取不到 diff 就是不能合
            files, lines = [], 0
            guards.append(GuardResult("paths", False, "取不到 diff：%s" % exc))
            guards.append(GuardResult("size", False, "取不到 diff"))
            guards.append(GuardResult("intent", False, "取不到 diff"))
        else:
            snapshot["diff"] = {"files": files, "lines": lines, "base": base, "head": head}
            guards.append(Guards.paths(policy, files))
            guards.append(Guards.size(policy, files, lines))
            guards.append(Guards.intent(policy, files))

        # 6) 审计：只是提醒，真正写记录在 apply/记录时
        guards.append(GuardResult("audit", True, "合入后写 card.landed（含 commit + 快照）"))

        # 7) 熔断
        agent = str(result.get("agent") or "")
        if self.breaker is None:
            guards.append(GuardResult("breaker", True, "未接熔断状态（按未降级处理）"))
        else:
            guards.append(self.breaker.check(agent) if agent else
                          GuardResult("breaker", False, "结果没有 agent，无法做熔断判定"))

        # 全局开关（回滚第一层）
        switch = str(os.environ.get("HIVE_AUTO_LAND", "1")).strip().lower()
        if switch in ("0", "off", "false", "no", "disable", "disabled"):
            guards.append(GuardResult("card", False, "全局开关 HIVE_AUTO_LAND=%s 已关闭" % switch))
            reasons = ["全局 auto-land 已关闭（回滚第一层）"]
            return Decision(False, task, guards, reasons, snapshot)

        failed = [g for g in guards if not g.ok]
        reasons = ["%s: %s" % (g.name, g.detail) for g in failed]
        return Decision(not failed, task, guards, reasons, snapshot)

    # -- 执行 -----------------------------------------------------------
    def apply(self, task: str, *, decision=None, result=None, dry_run=False) -> dict:
        decision = decision or self.evaluate(task)
        if not decision.allow:
            return {"landed": False, "task": task, "decision": decision.to_dict()}
        if dry_run:
            return {"landed": False, "dry_run": True, "task": task,
                    "decision": decision.to_dict()}
        result = result or self.result(task)
        commit = str(result.get("head") or "")
        agent = str(result.get("agent") or "")
        cmd = self._land_cmd or [self.python, str(self.hive_dir / "hive.py"),
                                 "land", task, "--apply"]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(cmd, cwd=str(self.hive_dir), capture_output=True, env=env)
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
        ok = proc.returncode == 0 and "已合入" in out
        record = None
        if ok and self.audit is not None:
            record = self.audit.append(
                decision, commit=commit, branch=str(result.get("branch") or ""),
                agent=agent, extra={"land_stdout_tail": out.strip().splitlines()[-3:]})
        if ok and self.breaker is not None and agent:
            self.breaker.note_success(agent)
        return {"landed": ok, "task": task, "commit": commit,
                "returncode": proc.returncode,
                "stdout": out.strip().splitlines()[-5:],
                "stderr": err.strip().splitlines()[-5:],
                "audit": record, "decision": decision.to_dict()}
