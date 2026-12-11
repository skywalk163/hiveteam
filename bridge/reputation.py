#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""声誉分 / 名片战绩 / 战绩榜（T-0753，M3 市场属性；全部非货币）。

设计口径（开发计划 v1 §1 冲突 C）：
  * 做声誉分与战绩榜，**不做**真实结算、报价/竞价、资金托管；
  * 声誉**只能来自主控侧可验证的交付记录**，agent 不能自报；
  * 输入就是 T-0752 的自动合入审计（`card.landed` + revert 行），
    也就是说：没走过护栏、没进过审计的「交付」不算数。

结构上怎么挡自报与互刷：
  1. 没有「加分」接口——`ReputationBook` 只能 `add_row()`，且只认
     `type=card.landed` 且带 `task` + `commit` 的行；
  2. 数据源是主控侧独占写的 JSONL（`.hive/auto-land-audit.jsonl`），
     外部 agent 拿不到写权限；
  3. 被 revert 的那次交付转为负分（不是「白拿一次正分」），互刷 revert
     只会两败俱伤；
  4. 对外展示一律用公钥（npub）或稳定假名，不外泄内部机器账户名。

分数是非货币声誉值：不可兑换、无资金流、无报价/竞价语义。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# 与 scripts/auto_land.py 的落盘位置保持一致。
AUDIT_NAME = "auto-land-audit.jsonl"
AUDIT_REL = Path(".hive") / AUDIT_NAME

# 计分：一次干净交付 +10；被 revert 的那次交付**不计正分且倒扣 15**
# （= 白做一次还倒贴，互刷 revert 只会两败俱伤）。
SCORE_PER_LAND = 10
SCORE_PER_REVERT = 15
# v2：主控侧明确 reject 一次 -5；派单未接（dispatch_miss）每次 -2，最多计 10 次。
SCORE_PER_REJECT = 5
SCORE_PER_MISS = 2
MAX_MISS = 10
# 担保连坐只降不升，且不得超过本人硬分（正值部分）的 30%。
GUARANTEE_CAP = 0.3

# 战绩榜时段
WINDOW_ALL = "all"
WINDOWS = {"7d": 7 * 86400, "30d": 30 * 86400, "all": None}

RECORD_SCHEMA = "hiveteam.agent-record/v2"
RECORD_SCHEMA_V1 = "hiveteam.agent-record/v1"
SNAPSHOT_SCHEMA = "hiveteam.reputation/v2"
RECORD_MAX_DOMAINS = 8

_EPOCH_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def default_audit_path(hive_dir) -> Path:
    return Path(hive_dir) / AUDIT_REL


def _epoch(at) -> float | None:
    """审计里的 `at` 是本地时间串（2026-12-10T21:12:01+0800），转 epoch 秒。"""
    if isinstance(at, (int, float)):
        return float(at)
    text = str(at or "").strip()
    if not text:
        return None
    if _EPOCH_RE.match(text):
        # `+0800` → `+08:00`，让 3.7+ 的 fromisoformat 都能吃
        norm = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text.replace("Z", "+00:00"))
        try:
            return datetime.fromisoformat(norm).timestamp()
        except ValueError:
            pass
        try:
            return datetime.strptime(norm, "%Y-%m-%dT%H:%M:%S").timestamp()
        except ValueError:
            return None
    try:
        return float(text)
    except ValueError:
        return None


def _slug(name: str) -> str:
    text = re.sub(r"[^a-z0-9._-]+", "-", (name or "").strip().lower())
    return text.strip("-") or "unknown"


def public_ref(agent: str, pubkey: str = "") -> str:
    """对外标识：优先公钥（npub），否则用不可逆假名——绝不回活动物账户名。"""
    pk = (pubkey or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", pk):
        try:
            import sys
            root = str(Path(__file__).resolve().parents[1])
            if root not in sys.path:
                sys.path.insert(0, root)
            from comms import keys as comms_keys  # 复用现成 bech32
            return comms_keys.bech32_pubkey(pk)
        except Exception:
            return "npub?" + pk[:16]
    digest = hashlib.sha256(("hiveteam-agent:" + (agent or "")).encode("utf-8")).hexdigest()
    return "agent-" + digest[:8]


def row_domain(row: dict) -> str:
    """一张交付属于哪个领域：卡面 `domain` 优先，否则取 paths 的一级目录。"""
    card = ((row.get("snapshot") or {}).get("card") or {})
    raw = card.get("domain") or ""
    if isinstance(raw, (list, tuple)):
        raw = ",".join(str(x) for x in raw)
    if raw:
        return _slug(str(raw).split(",")[0])
    paths = card.get("paths") or card.get("auto-land.paths") or []
    if isinstance(paths, str):
        paths = [p.strip() for p in paths.split(",") if p.strip()]
    for p in paths:
        root = str(p).strip().strip("/").split("/")[0]
        if root and root not in ("tasks", ".hive", ""):
            return _slug(root)
    return "general"


def _row_pubkey(row: dict) -> str:
    for holder in (row, (row.get("snapshot") or {}).get("card") or {},
                   (row.get("snapshot") or {}).get("result") or {}):
        pk = str((holder or {}).get("pubkey") or "").strip().lower()
        if re.fullmatch(r"[0-9a-f]{64}", pk):
            return pk
    return ""


# --------------------------------------------------------------------------- #
# 聚合
# --------------------------------------------------------------------------- #
@dataclass
class Delivery:
    task: str
    commit: str
    at: float | None
    domain: str
    reverted: bool = False

    def to_dict(self) -> dict:
        return {"task": self.task, "commit": self.commit,
                "at": self.at, "domain": self.domain, "reverted": self.reverted}


@dataclass
class AgentReputation:
    agent: str = ""
    pubkey: str = ""
    deliveries: list[Delivery] = field(default_factory=list)
    # v2：主控侧 reject 次数 / 派单未接次数 / 担保连坐动量（只降，取值由 guarantees 计算）
    rejected: int = 0
    dispatch_miss: int = 0
    guarantee_penalty: float = 0.0
    rejections: list[dict] = field(default_factory=list)

    def apply_guarantee(self, penalty: float) -> float:
        """记一笔担保连坐动量（只增不减，实际扣分在 `guarantee_applied` 里封顶）。"""
        self.guarantee_penalty = round(max(self.guarantee_penalty, 0.0) + max(penalty, 0.0), 2)
        return self.guarantee_applied

    @property
    def landed(self) -> int:
        return len(self.deliveries)

    @property
    def reverted(self) -> int:
        return sum(1 for d in self.deliveries if d.reverted)

    @property
    def clean(self) -> int:
        return self.landed - self.reverted

    @property
    def pass_rate(self) -> float:
        if not self.landed:
            return 0.0
        return round(self.clean / float(self.landed), 4)

    @property
    def base(self) -> float:
        """过护栏事实分（不含 miss 与担保连坐）。"""
        return (self.clean * SCORE_PER_LAND - self.reverted * SCORE_PER_REVERT
                - self.rejected * SCORE_PER_REJECT)

    @property
    def miss_penalty(self) -> int:
        return SCORE_PER_MISS * min(max(self.dispatch_miss, 0), MAX_MISS)

    @property
    def guarantee_applied(self) -> float:
        """实际扣掉的担保连坐：不超过 base 正值的 30%，且不把分推到更负。"""
        cap = GUARANTEE_CAP * max(self.base, 0.0)
        return round(min(max(self.guarantee_penalty, 0.0), cap), 2)

    @property
    def score(self) -> int:
        return int(round(self.base - self.miss_penalty - self.guarantee_applied))

    @property
    def domains(self) -> list[str]:
        counts: dict[str, int] = {}
        for d in self.deliveries:
            counts[d.domain] = counts.get(d.domain, 0) + 1
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return [name for name, _ in ordered[:RECORD_MAX_DOMAINS]]

    @property
    def ref(self) -> str:
        return public_ref(self.agent, self.pubkey)

    def to_public_dict(self, *, now=None) -> dict:
        return {
            "ref": self.ref,
            "score": self.score,
            "deliveries": self.landed,
            "clean": self.clean,
            "reverted": self.reverted,
            "rejected": self.rejected,
            "dispatch_miss": self.dispatch_miss,
            "pass_rate": self.pass_rate,
            "domains": self.domains,
            "last_at": max((d.at or 0) for d in self.deliveries) if self.deliveries else None,
        }

    def to_record(self, *, now=None) -> dict:
        """写进 NIP-33 名片的 `record` 字段（只放公开、可聚合的数字与标签）。"""
        return {
            "schema": RECORD_SCHEMA,
            "ref": self.ref,
            "deliveries": self.landed,
            "clean": self.clean,
            "reverted": self.reverted,
            "rejected": self.rejected,
            "dispatch_miss": self.dispatch_miss,
            "pass_rate": self.pass_rate,
            "domains": self.domains,
            "guarantee": self.guarantee_applied,
            "score": self.score,
            "currency": "none",
            "updated_at": int(now if now is not None else time.time()),
        }


class ReputationBook:
    """从审计行聚合声誉。只认 `card.landed`（auto-land / revert 两种动作）。"""

    def __init__(self):
        self._agents: dict[str, AgentReputation] = {}
        self._by_commit: dict[str, Delivery] = {}
        self.rows = 0
        self.skipped = 0

    # -- 输入 -------------------------------------------------------------
    def add_row(self, row: dict) -> bool:
        """收一行审计；不合法返回 False（自报/伪造在这里被挡掉）。"""
        if not isinstance(row, dict):
            self.skipped += 1
            return False
        rtype = str(row.get("type") or "").strip()
        agent = str(row.get("agent") or "").strip()

        # v2：派单未接（主控侧派了、agent 没接）——只记次数，不涉及交付。
        if rtype == "dispatch.miss":
            if not agent:
                self.skipped += 1
                return False
            self.rows += 1
            self._agent(agent, _row_pubkey(row)).dispatch_miss += 1
            return True

        if rtype not in ("card.landed", "card.rejected"):
            self.skipped += 1
            return False
        commit = str(row.get("commit") or "").strip()
        task = str(row.get("task") or "").strip()
        action = str(row.get("action") or ("reject" if rtype == "card.rejected" else "auto-land")).strip()
        if not agent or not commit or len(commit) < 7:
            self.skipped += 1
            return False

        # v2：主控侧明确 reject（没进主干的那次交付）——单独计数，不产生正分。
        if action in ("reject", "rejected"):
            self.rows += 1
            rep = self._agent(agent, _row_pubkey(row))
            rep.rejected += 1
            rep.rejections.append({
                "task": task or "-", "commit": commit,
                "at": _epoch(row.get("at")), "domain": row_domain(row),
            })
            return True

        if action == "revert":
            self.rows += 1
            hit = self._by_commit.get(commit)
            if hit is not None:
                hit.reverted = True
            else:
                # revert 找不到对应交付：不凭空造负分，只记录为一条已 revert 交付
                rep = self._agent(agent, _row_pubkey(row))
                d = Delivery(task=task or "-", commit=commit, at=_epoch(row.get("at")),
                             domain=row_domain(row), reverted=True)
                rep.deliveries.append(d)
                self._by_commit[commit] = d
            return True

        if action != "auto-land":
            self.skipped += 1
            return False
        if commit in self._by_commit:      # 同一 commit 重复记账 → 幂等
            self.skipped += 1
            return True

        self.rows += 1
        rep = self._agent(agent, _row_pubkey(row))
        d = Delivery(task=task, commit=commit, at=_epoch(row.get("at")),
                     domain=row_domain(row))
        rep.deliveries.append(d)
        self._by_commit[commit] = d
        return True

    def extend(self, rows) -> "ReputationBook":
        for row in rows or ():
            self.add_row(row)
        return self

    # -- 读 ---------------------------------------------------------------
    def _agent(self, name: str, pubkey: str = "") -> AgentReputation:
        rep = self._agents.get(name)
        if rep is None:
            rep = self._agents[name] = AgentReputation(agent=name)
        if pubkey and not rep.pubkey:
            rep.pubkey = pubkey
        return rep

    def agents(self) -> dict:
        return dict(self._agents)

    def get(self, agent: str) -> AgentReputation:
        return self._agents.get(str(agent or "").strip()) or AgentReputation(agent=str(agent or ""))

    def leaderboard(self, window: str = WINDOW_ALL, limit: int = 10,
                    *, now=None) -> list[dict]:
        span = WINDOWS.get(str(window or WINDOW_ALL).strip().lower(), None)
        cutoff = None
        if span:
            base = now if now is not None else time.time()
            cutoff = float(base) - float(span)
        rows = []
        for rep in self._agents.values():
            if not rep.landed:
                continue
            if cutoff is None:
                view = rep
            else:
                picked = [d for d in rep.deliveries if (d.at or 0) >= cutoff]
                if not picked:
                    continue
                view = AgentReputation(agent=rep.agent, pubkey=rep.pubkey, deliveries=picked)
            item = view.to_public_dict()
            item["window"] = str(window or WINDOW_ALL).lower()
            rows.append(item)
        rows.sort(key=lambda r: (-r["score"], -r["pass_rate"], -r["deliveries"], r["ref"]))
        return rows[:max(1, int(limit or 10))]

    def to_dict(self, *, now=None) -> dict:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "currency": "none",
            "generated_at": int(now if now is not None else time.time()),
            "rows": self.rows,
            "skipped": self.skipped,
            "agents": {name: rep.to_record(now=now) | {"pubkey": rep.pubkey}
                       for name, rep in sorted(self._agents.items())},
            "leaderboard": {
                w: self.leaderboard(w, limit=10, now=now) for w in WINDOWS
            },
        }


# --------------------------------------------------------------------------- #
# NIP-33 名片：把战绩写进 `record`，同 (kind,pubkey,d) 原地更新
# --------------------------------------------------------------------------- #
def card_record(rep: AgentReputation, *, now=None) -> dict:
    return rep.to_record(now=now)


def build_card_event(*, secret: str, capabilities, record: dict,
                     version: str = "", name: str = "", about: str = "",
                     contact: dict | None = None, created_at=None) -> dict:
    """复用 comms 的 NIP-33 名片构造与签名，只补一个 `record` 字段。

    comms 的 content schema 不含战绩字段，这里在其公开性校验通过后追加，
    再走同一套 `sign_event`：仍是 kind:30078 + d=agent-card，relay 侧
    按 NIP-33 覆盖，不刷屏、不新增事件类型。
    """
    import sys
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from comms import events as comms_events

    content = comms_events.build_card_content(
        capabilities=capabilities,
        version=version or comms_events.CARD_VERSION,
        name=name, about=about, contact=contact)
    _assert_record_public(record)
    content["record"] = dict(record)
    tags = [["d", comms_events.CARD_D_TAG],
            ["client", comms_events.CLIENT_TAG]]
    tags += [["t", cap] for cap in content["capabilities"]]
    evt = {
        "kind": comms_events.KIND_AGENT_CARD,
        "created_at": int(created_at if created_at is not None else time.time()),
        "tags": tags,
        "content": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
        "pubkey": "",
    }
    return comms_events.sign_event(secret, evt)


def _assert_record_public(record: dict) -> None:
    """名片公开性：record 只允许数字/标签，禁止出现任何身份或路径形状。"""
    allowed = {"schema", "ref", "deliveries", "clean", "reverted", "rejected",
               "dispatch_miss", "pass_rate", "domains", "guarantee", "score",
               "currency", "updated_at"}
    extra = set(record) - allowed
    if extra:
        raise ValueError("record 含未允许字段：" + ",".join(sorted(extra)))
    if record.get("currency") not in (None, "none"):
        raise ValueError("声誉是非货币值，currency 只能是 none")
    for dom in record.get("domains") or []:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", str(dom)):
            raise ValueError("领域标签不合法：" + str(dom))


def publish_card(client, *, secret: str, capabilities, record: dict,
                 version: str = "", name: str = "", about: str = "",
                 contact: dict | None = None) -> dict:
    """发布/原地更新名片；client 只需有 `publish(event)`（comms.RelayClient 即可）。"""
    evt = build_card_event(secret=secret, capabilities=capabilities, record=record,
                           version=version, name=name, about=about, contact=contact)
    client.publish(evt)
    return evt


# --------------------------------------------------------------------------- #
# 落盘
# --------------------------------------------------------------------------- #
def load_audit(path) -> list[dict]:
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def book_from_audit(path) -> ReputationBook:
    return ReputationBook().extend(load_audit(path))


def write_snapshot(book: ReputationBook, out, *, now=None) -> dict:
    payload = book.to_dict(now=now)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    return payload


# --------------------------------------------------------------------------- #
# 纯函数入口（T-0763）：谁算都必须走这里，公式只有一份
# --------------------------------------------------------------------------- #
def details(book: ReputationBook) -> dict:
    """逐 agent 明细：每条交付的 task/commit/domain/reverted。

    键用 `rep.ref`（npub 或 agent-<sha8>），**不出现内部机器账户名**。
    这里只放「凭什么算这个分」的事实，不放日志、路径、机器名。
    """
    out = {}
    for _name, agent_rep in sorted(book.agents().items()):
        rows = []
        for delivery in agent_rep.deliveries:
            rows.append({
                "task": delivery.task,
                "commit": delivery.commit[:40],
                "domain": delivery.domain,
                "reverted": bool(delivery.reverted),
                "at": delivery.at,
            })
        rows.sort(key=lambda r: (r["at"] or 0, r["task"]))
        out[agent_rep.ref] = {
            "score": agent_rep.score,
            "base": agent_rep.base,
            "deliveries": agent_rep.landed,
            "clean": agent_rep.clean,
            "reverted": agent_rep.reverted,
            "rejected": agent_rep.rejected,
            "dispatch_miss": agent_rep.dispatch_miss,
            "guarantee": agent_rep.guarantee_applied,
            "rows": rows,
            "rejections": list(agent_rep.rejections),
            "pubkey": agent_rep.pubkey,
        }
    return out


def recompute(rows, *, now=None) -> tuple:
    """审计行 → (对外快照, 明细)。`scripts/reputation.py build` 与 `rep_replay` 共用。

    快照部分与 `build` 的落盘内容逐字段一致（同一 `now` 下可断言相等）。
    """
    book = ReputationBook().extend(rows or ())
    return book.to_dict(now=now), details(book)
