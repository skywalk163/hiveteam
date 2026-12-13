# -*- coding: utf-8 -*-
"""辩论运行：事件投影 + 实录 + 版本门（T-0818）。

hive 侧（T-0817）负责「卡能被声明成辩论卡并按角色推轮次」；本模块负责两头之间
那一段：把 `debate.*` 事件**收进来**、按 `contracts/debate.schema.json` 与
`docs/辩论机制.md` 校验、投影到 `task-<tid>` 频道、落成 append-only 实录
`results/<tid>/debate.jsonl`。

三条硬约束（卡面原文）：

1. **不假兼容**：hive 版本低于 `debate_min_version` 时整体关闭辩论卡型，
   日志、状态文件都留 `debate-disabled: hive <x> < required <y>` 的可见痕迹，
   不允许「先兼容不报错」。
2. **裁决归人**：`debate.verdict` / `debate.closed` 的签名者必须是
   `actor.kind == "human"`；agent 私钥代签要拒，且拒绝原因要能区分
   「签名者无 judge 权限」与「签名无效」。
3. **不是聊天室**：没有 claim（`debate.closed` 除外）或引用不合法的发言
   不入实录、不入房间；同一 `(round, role, attempt)` 只留一条。

模块只做投影与记账，不改 claim / land 流程，也不在前端做任何辩论逻辑（T-0819）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import validate_contract as vc  # noqa: E402

DISABLED_PREFIX = "debate-disabled: "
DEBATE_EVENTS = ("debate.opened", "debate.round", "debate.verdict", "debate.closed")
# 轮次 → 允许角色（docs/辩论机制.md §4）
ROLE_BY_ROUND = {
    1: ("proposer",),
    2: ("challenger",),
    3: ("proposer", "challenger"),
    4: ("synthesizer",),
    5: ("judge",),
    6: ("judge",),
}
AGENT_ROLES = ("proposer", "challenger", "synthesizer")
JUDGE_EVENTS = ("debate.verdict", "debate.closed")
TID_RE = re.compile(r"^T-[0-9]{4}$")
IDEM_RE = re.compile(r"^debate:(T-[0-9]{4}):([1-9][0-9]*):"
                     r"(proposer|challenger|synthesizer|judge):([1-9][0-9]*)$")


def log(msg: str) -> None:
    print("[debate %s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def parse_version(text: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", text or ""))


def debate_min_version(release_path: Path | None = None) -> str:
    """辩论卡型所需的最低 hive 版本：优先 env，其次协调仓 release.json。"""
    env = (os.environ.get("HIVE_DEBATE_MIN_VERSION") or "").strip()
    if env:
        return env
    path = Path(release_path) if release_path else ROOT / "release.json"
    try:
        rel = json.loads(path.read_text(encoding="utf-8"))
        return str(rel.get("debate_min_version") or "").strip()
    except (OSError, ValueError):
        return ""


def version_gate(hive_version: str, min_version: str) -> tuple:
    """返回 (enabled, reason)。reason 为空表示放行。

    版本字符串拿不到（空）也按「不够」处理：宁可关掉辩论，也不假装兼容。
    """
    if not min_version:
        return False, (DISABLED_PREFIX + "协调仓没有 debate_min_version，"
                       "无法判定协同版本（拒绝启用）")
    if not hive_version:
        return False, (DISABLED_PREFIX + "hive 版本未知 < required " + min_version)
    if parse_version(hive_version) < parse_version(min_version):
        return False, (DISABLED_PREFIX + "hive %s < required %s"
                       % (hive_version, min_version))
    return True, ""


def check_signature(event: dict) -> tuple:
    """先判签名：返回 (ok, reason)。reason 里带「签名无效」四个字，便于区分权限失败。"""
    try:
        expected = vc.canonical_id(event)
    except Exception as exc:  # 字段缺失/类型错
        return False, "签名无效：事件结构不完整（%s）" % exc
    if expected != event.get("id"):
        return False, "签名无效：id 与 NIP-01 规范序列化不一致"
    try:
        ok = vc.bip340_verify(event.get("pubkey", ""), bytes.fromhex(event["id"]),
                              event.get("sig", ""))
    except Exception:
        ok = False
    if not ok:
        return False, "签名无效：BIP340 校验失败"
    return True, ""


def _sig_errors(errors: list) -> list:
    return [e for e in errors
            if "BIP340" in e or "id 与 NIP-01" in e]


def _permission_errors(errors: list) -> list:
    return [e for e in errors if "必须由人签名" in e or "应由 agent 签名" in e]


class DebateProjector:
    """一张卡一条辩论线程的投影器；线程状态落 `results/<tid>/debate.json`。

    线程状态只记「已经收下什么」：opened 的参与者、每轮的记录、claim 表、
    最大轮次、最近一次 blocked 原因。进程重启后照样能续跑，重启不重排。
    """

    def __init__(self, results_root, hive_version: str | None = None,
                 min_version: str | None = None, sink=None,
                 schema_path=None, release_path=None):
        self.results_root = Path(results_root)
        self.hive_version = (hive_version if hive_version is not None
                             else os.environ.get("HIVE_VERSION", "")).strip()
        self.min_version = (min_version if min_version is not None
                            else debate_min_version(release_path))
        self.enabled, self.disabled_reason = version_gate(self.hive_version, self.min_version)
        self.sink = sink
        path = Path(schema_path) if schema_path else ROOT / "contracts" / "debate.schema.json"
        self.schema = json.loads(path.read_text(encoding="utf-8"))

    # -- 路径与状态 ------------------------------------------------------- #
    def tid_dir(self, tid: str) -> Path:
        return self.results_root / tid

    def state_path(self, tid: str) -> Path:
        return self.tid_dir(tid) / "debate.json"

    def jsonl_path(self, tid: str) -> Path:
        return self.tid_dir(tid) / "debate.jsonl"

    def status_path(self, tid: str) -> Path:
        return self.tid_dir(tid) / "debate-status.json"

    def _empty_state(self) -> dict:
        return {"opened": None, "claims": {}, "rounds": {}, "max_round": 0,
                "blocked": None, "closed": None, "verdict": None}

    def load_state(self, tid: str) -> dict:
        p = self.state_path(tid)
        if not p.exists():
            return self._empty_state()
        try:
            state = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty_state()
        for k, v in self._empty_state().items():
            state.setdefault(k, v)
        return state

    def save_state(self, tid: str, state: dict) -> None:
        p = self.state_path(tid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")

    def write_status(self, tid: str, **fields) -> None:
        p = self.status_path(tid)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"enabled": self.enabled,
                   "hive_version": self.hive_version,
                   "required": self.min_version,
                   "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        if not self.enabled:
            payload["reason"] = self.disabled_reason
        payload.update(fields)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")

    def append_line(self, tid: str, line: dict) -> None:
        p = self.jsonl_path(tid)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")

    def read_lines(self, tid: str) -> list:
        p = self.jsonl_path(tid)
        if not p.exists():
            return []
        rows = []
        for raw in p.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            rows.append(json.loads(raw))
        return rows

    # -- 主流程 ----------------------------------------------------------- #
    def ingest(self, event: dict) -> dict:
        """收一条 debate 事件。

        顺序是刻意的：签名 → 幂等 → 顺序/引用（可读原因）→ 契约校验 → 记账投影。
        先做「能说人话」的检查，是为了让缺角色/缺引用/跳轮这类失败给出中文原因，
        而不是 schema 的 ``oneOf 命中 0 个分支``。

        返回 ``{"status", "reason", "line", "projection"}``，status ∈
        projected / duplicate / blocked / rejected。
        """
        if not self.enabled:
            tid = self._tid_of(event) or "unknown"
            self.write_status(tid, blocked=self.disabled_reason)
            log("%s：%s" % (tid, self.disabled_reason))
            return {"status": "blocked", "reason": self.disabled_reason,
                    "line": None, "projection": None}

        content = self._content(event)
        if content is None:
            return self._reject("unknown", "content 不是合法 JSON")
        tid = str(content.get("tid") or "")
        if not TID_RE.match(tid):
            return self._reject("unknown", "tid 不合法：%r" % (tid,))

        # 1) 签名先判：篡改的事件仍进实录（sig_ok=false），但绝不进房间。
        ok, why = check_signature(event)
        if not ok:
            line = self._line(event, content, sig_ok=False)
            if line is not None:
                self.append_line(tid, line)
            return self._blocked(tid, why, status="rejected")

        event_type = str(content.get("event") or "")
        role = str(content.get("role") or "")
        idem = str(content.get("idem") or "")
        if event_type not in DEBATE_EVENTS:
            return self._reject(tid, "content.event 不在四类分型内：%r" % (event_type,))
        m = IDEM_RE.match(idem)
        if not m:
            return self._reject(tid, "idem 构造不符：%r" % (idem,))
        try:
            rnd = int(content.get("round") or 0)
        except (TypeError, ValueError):
            return self._reject(tid, "round 不是整数：%r" % (content.get("round"),))
        if (m.group(1), int(m.group(2)), m.group(3)) != (tid, rnd, role):
            return self._reject(tid, "idem 与 tid/round/role 不一致：%r" % (idem,))
        attempt = int(m.group(4))
        key = "%d|%s|%d" % (rnd, role, attempt)

        state = self.load_state(tid)

        # 2) 幂等：同一 (round, role, attempt) 只留一条，重放不产生第二行。
        if key in state["rounds"]:
            return {"status": "duplicate",
                    "reason": "重复的 %s（%s）" % (idem, key),
                    "line": state["rounds"][key], "projection": None}

        # 3) 线程内顺序与角色矩阵
        if event_type != "debate.opened":
            if not state["opened"]:
                return self._blocked(tid, "线程里还没有 debate.opened，先开辩再发言")
            allowed = ROLE_BY_ROUND.get(rnd)
            if allowed and role not in allowed:
                return self._blocked(tid, "第 %d 轮不允许 %s 发言（允许：%s）"
                                     % (rnd, role, "/".join(allowed)))
            expected_round = state["max_round"] + 1
            if rnd > expected_round:
                return self._blocked(tid, "轮次不可跳：期待第 %d 轮，收到第 %d 轮"
                                     % (expected_round, rnd))
            if rnd < expected_round and rnd != state["max_round"]:
                return self._blocked(tid, "第 %d 轮已经收口，不能再补第 %d 轮的发言"
                                     % (state["max_round"], rnd))
            participants = {p["role"]: p["pubkey"] for p in
                            (state["opened"] or {}).get("participants", [])}
            if event_type == "debate.round" and role in participants:
                if participants[role] != event["pubkey"]:
                    return self._blocked(tid, "角色 %s 的签名者不是 opened 登记的人" % role)
            if event_type in JUDGE_EVENTS:
                if event["pubkey"] in participants.values():
                    return self._blocked(tid, "签名者无 judge 权限："
                                         "judge 不能是下场辩论的 agent", status="rejected")
                judge_pub = (state["opened"] or {}).get("judge_pubkey")
                if judge_pub and judge_pub != event["pubkey"]:
                    return self._blocked(tid, "签名者无 judge 权限：不是本场登记的 judge",
                                         status="rejected")

        # 4) claim 与引用（辩论不是聊天室）
        refs = content.get("refs") or []
        claims = content.get("claims") or []
        # 裁决与收口本来就不带 claim（schema: claims maxItems 0），只要求发言轮有。
        if event_type in ("debate.opened", "debate.round") and not claims:
            return self._blocked(tid, "第 %d 轮没有 claim（辩论不是聊天室，"
                                 "空口发言不入实录）" % rnd)
        early = {cid for cid, c in state["claims"].items() if c["round"] < rnd}
        if event_type == "debate.round" and not refs:
            return self._blocked(tid, "第 %d 轮没有 refs（必须引用上一轮至少一个 claim）" % rnd)
        bad = [r for r in refs if r not in early]
        if bad:
            return self._blocked(tid, "引用了不存在的 claim：%s（只能引用更早轮次已定义的）"
                                 % ", ".join(bad))
        if event_type == "debate.verdict":
            if not any(state["claims"].get(r, {}).get("round") == 4 for r in refs):
                return self._blocked(tid, "裁决必须引用第 4 轮至少一个 claim"
                                     "（真引用的才算理由）")
        for claim in claims:
            cid = str(claim.get("id") or "")
            if not cid.startswith("c-%d-" % rnd):
                return self._blocked(tid, "claim id %r 与轮次 %d 不符（应为 c-%d-<seq>）"
                                     % (cid, rnd, rnd))
            if cid in state["claims"]:
                return self._blocked(tid, "claim id %r 已经存在，不能覆盖" % cid)

        # 5) 契约校验（schema / 标签 / 分型一致性）；签名与权限单独归类
        _content, errors = vc.validate_debate_event(event, self.schema)
        hard = [e for e in errors if e not in _sig_errors(errors)]
        perm = _permission_errors(hard)
        if perm:
            return self._blocked(tid, "签名者无 judge 权限：" + perm[0].strip(),
                                 status="rejected")
        if hard:
            return self._blocked(tid, "校验失败：" + hard[0].strip(), status="rejected")

        # 6) 开辩：参与者必须覆盖 proposer/challenger
        if event_type == "debate.opened":
            opened = content.get("card") or {}
            parts = opened.get("participants") or []
            roles = [p.get("role") for p in parts]
            missing = [r for r in ("proposer", "challenger") if r not in roles]
            if missing:
                return self._blocked(tid, "缺角色：%s（debate.opened.participants 未登记，"
                                     "补齐后用新 attempt 重开）" % ", ".join(missing))
            state["opened"] = {"id": event["id"], "attempt": attempt,
                               "participants": parts, "judge_pubkey": None,
                               "card": opened}
            state["closed"] = None
        if event_type in JUDGE_EVENTS:
            (state["opened"] or {})["judge_pubkey"] = event["pubkey"]

        # 7) 收下：先写实录，再记账，再投影
        line = self._line(event, content, sig_ok=True)
        self.append_line(tid, line)
        for claim in claims:
            state["claims"][claim["id"]] = {"round": rnd, "text": claim["text"],
                                            "kind": claim["kind"], "role": role}
        state["rounds"][key] = line
        state["max_round"] = max(state["max_round"], rnd)
        state["blocked"] = None
        if event_type == "debate.verdict":
            state["verdict"] = content.get("card") or {}
        if event_type == "debate.closed":
            state["closed"] = content.get("card") or {}
        self.save_state(tid, state)
        projection = self._project(event, content, tid)
        self.write_status(tid, blocked=None, last_event=event_type,
                          round=rnd, role=role)
        return {"status": "projected", "reason": "",
                "line": line, "projection": projection}

    # -- 内部 ------------------------------------------------------------- #
    def _content(self, event: dict):
        try:
            return json.loads(event.get("content") or "")
        except (TypeError, ValueError):
            return None

    def _tid_of(self, event: dict):
        content = self._content(event) or {}
        return content.get("tid")

    def _line(self, event: dict, content: dict, sig_ok: bool):
        try:
            return {
                "round": int(content["round"]),
                "role": str(content["role"]),
                "pubkey": str(event.get("pubkey", "")),
                "claim_ids": [c.get("id") for c in (content.get("claims") or [])],
                "refs": list(content.get("refs") or []),
                "idem": str(content.get("idem", "")),
                "ts": int(event.get("created_at") or 0),
                "sig_ok": bool(sig_ok),
            }
        except (KeyError, TypeError, ValueError):
            return None

    def _project(self, event: dict, content: dict, tid: str):
        payload = {
            "channel": "task-" + tid,
            "kind": int(event.get("kind", 0)),
            "event_id": event.get("id"),
            "type": content.get("event"),
            "round": content.get("round"),
            "role": content.get("role"),
            "content": content,
        }
        if self.sink is not None:
            self.sink(payload["channel"], payload)
        return payload

    def _blocked(self, tid: str, reason: str, status: str = "blocked") -> dict:
        log("%s：%s" % (tid, reason))
        if TID_RE.match(tid or ""):
            state = self.load_state(tid)
            state["blocked"] = reason
            self.save_state(tid, state)
            self.write_status(tid, blocked=reason)
        return {"status": status, "reason": reason, "line": None, "projection": None}

    def _reject(self, tid: str, reason: str) -> dict:
        return self._blocked(tid, reason, status="rejected")


def export_jsonl(results_root, tid: str) -> Path:
    """实录就是 `results/<tid>/debate.jsonl` 本身；导出=返回路径，不重写、不补轮。"""
    return Path(results_root) / tid / "debate.jsonl"
