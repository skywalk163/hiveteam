#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D3 bridge：hive 卡片 → Buzz 签名事件，D10/D11 起双向闭环（契约 v0）。

读 hive 的卡片状态，按 `docs/事件映射契约.md` 拼事件，用 `buzz raw publish
--event-json` 发到 Buzz 频道；本地账本按 `idem` 去重。

边界（详见 bridge/README.md、docs/d3-只读投影.md）：

- 卡片状态只读 hive（task list / lease / status / result）；唯一的写操作是
  D11 的 `hive take <tid> --agent <agent>`（agent 在频道里认领时以该 agent 名义领取）。
- D9 起管理频道生命周期：每张新卡首次投影前建 `task-<tid>` 私有频道（stream/private），
  人钥为 owner，认领后补 agent 成员；频道 uuid 落账本，重复投影不重建。
- D10 起审批闭环：轮询线程根上的 emoji 反应，只认人钥公钥投的审批（👍/+ 等）；
  发 `card.approved`（人钥签，带 approver/commit/checks），再用 `hive chat post`
  把审批回写到卡的留言线程。审批校验不过不动 hive；重复审批不重复回写。
- D11 起认领闭环：轮询频道里的认领请求（`claim T-xxxx`，agent 钥签的文本消息，
  不是状态事件），只认 agent 钥公钥，然后以该 agent 名义调
  `hive take <tid> --agent <agent>` 回写 hive；抢不到/租约冲突时不写 hive，
  改发 `card.blocked` 说明原因。详见 `docs/d11-认领回写.md`。
- D12 起常驻：`--watch` 按 `--interval`（默认 30s）循环调 `run_cycle`，每轮重读
  卡片/租约、靠账本 idem 只投变化的事件；单轮 relay/hive 失败不退出进程，
  收到 SIGINT/SIGTERM/SIGHUP 跑完当前轮再退（exit 0）。`--once`/默认仍是单轮。
- D13 起审计镜像：每个已发布的 `card.*` 事件都会在单一私有频道 `hive-audit`
  （默认，`BRIDGE_AUDIT_CHANNEL` 可改）追加一条 bridge 签的 `card.audit`，
  带 `mirror_of` 原事件 id、原事件类型/频道/签名者，供回溯与演示；镜像只追加，
  不改原频道线程，失败留待下一轮按原顺序重试（账本 `audit.mirrored` 去重）。
- D8 起按契约 §4.2 分签：`card.created`/`card.approved` 用人钥，
  `card.claimed` 用 agent 钥，`card.landed`/`card.blocked` 用 bridge 钥；
  三类密钥读取 D6 的 `D6_<ROLE>_KEY(_FILE)`，缺对应密钥直接报错（exit 2），
  **绝不降级为单钥**。
- 私钥只进子进程环境，不进日志、不进账本。

退出码：0 = 正常（含“无新事件”）；2 = 配置错误；3 = relay 不可达；4 = 契约校验失败。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

VERSION = "0.8.0"
CONTRACT_VERSION = "hive.v0"

# 契约校验时把事件类型落到 schema 的具体分支，报错才能点到字段
CONTENT_BRANCH = {
    "card.created": "created",
    "card.claimed": "claimed",
    "card.approved": "approved",
    "card.landed": "landed",
    "card.blocked": "blocked",
}

# T-0806：给离线集成测试/门禁看的进程内计数器。
# 只回答“这一轮/这次进程里发生了什么”，**不写 metrics.json**——运行指标归 T-0803
# （G1-T03），两张卡不在同一处写盘，避免互相打架。
STATS = {
    "cycles": 0,
    "events_planned": 0,
    "events_published": 0,
    "duplicates": 0,
    "skipped": 0,
    "contract_violations": 0,
    "last_error": "",
}


def reset_stats() -> dict:
    for key in STATS:
        STATS[key] = 0
    return STATS


# T-0803（G1-T03）运维可观测：每轮结束落一份 metrics.json，看板 /api/metrics 直接读。
# 路径可用 BRIDGE_METRICS_FILE 覆盖（测试必须覆盖，别写到真实家目录）。
DEFAULT_METRICS_FILE = "~/.hiveteam/bridge/metrics.json"


def metrics_file() -> str:
    return os.path.expanduser(os.environ.get("BRIDGE_METRICS_FILE") or DEFAULT_METRICS_FILE)


def _read_metrics_totals() -> dict:
    try:
        with open(metrics_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_metrics(stats: dict, *, interval: float = 0.0, last_error: str = "") -> None:
    """原子写 metrics.json：临时文件 + rename，写失败只告警，绝不影响本轮事件发布。"""
    prev = _read_metrics_totals()
    def _num(key):
        try:
            return int(prev.get(key) or 0)
        except (TypeError, ValueError):
            return 0
    payload = {
        "schema_version": 1,
        "bridge_last_cycle_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "events_published_total": _num("events_published_total") + int(stats.get("events_published") or 0),
        "contract_violations_total": _num("contract_violations_total") + int(stats.get("contract_violations") or 0),
        "last_error": (last_error or stats.get("last_error") or "") or None,
        "interval": float(interval or 0.0),
    }
    path = metrics_file()
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".metrics-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        log("metrics.json 写盘失败（忽略，不影响发布）：%s" % exc)


def write_stats(path: str) -> None:
    """原子写一份计数器快照（临时文件 + rename），供 `--stats-file` 与测试用。"""
    if not path:
        return
    payload = dict(STATS)
    payload["schema_version"] = 1
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".stats-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

# D10 审批：只认这些人钥投的 emoji（Buzz reactions 用 emoji 字符，不是名字）
APPROVAL_MARKS = ("👍", "+", "✅", "✔️", "✔")

# D11 认领：agent 在频道里发的认领请求用 kind:9 文本消息承载（不是状态事件），
# 前缀 + tid 是唯一识别口径；真正的状态迁移仍由 bridge 用 agent 钥签的
# `card.claimed` 承载（契约 §1：kind:7/9 不得代替状态事件）。
CLAIM_PREFIX = "claim"
CLAIM_RE = re.compile(r"^\s*claim\s+(T-[0-9]{4})\s*$", re.IGNORECASE)

# D8 分签：事件类型 → 签名者角色（契约 v0 §4.2）
ROLE_HUMAN = "human"
ROLE_AGENT = "agent"
ROLE_BRIDGE = "bridge"
ROLES = (ROLE_HUMAN, ROLE_AGENT, ROLE_BRIDGE)
ROLE_FOR_EVENT = {
    "card.created": ROLE_HUMAN,
    "card.approved": ROLE_HUMAN,
    "card.claimed": ROLE_AGENT,
    "card.landed": ROLE_BRIDGE,
    "card.blocked": ROLE_BRIDGE,
}

# D9 频道生命周期：一卡一私有频道 task-<tid>
CHANNEL_TYPE = "stream"
CHANNEL_VISIBILITY = "private"
CHANNEL_MEMBER_ROLE = {ROLE_HUMAN: "owner", ROLE_AGENT: "member"}


PLACEHOLDER_CHANNEL = "00000000-0000-4000-8000-000000000000"
# D13 审计镜像：单一只追加频道，成员=人(owner)+bridge(创建者/写入者)
AUDIT_CHANNEL_NAME = "hive-audit"
AUDIT_EVENT = "card.audit"

EVENT_KIND = {
    "card.created": 45001,
    "card.claimed": 45003,
    "card.approved": 45003,
    "card.landed": 45003,
    "card.blocked": 45003,
}
EVENT_STATE = {
    "card.created": "ready",
    "card.claimed": "claimed",
    "card.approved": "approved",
    "card.landed": "landed",
    "card.blocked": "blocked",
}
# hive 显示态 → 契约事件。没列到的状态（cancelled/archived/...）不投影。
STATE_TO_EVENT = {
    "ready": "card.created",
    "claimed": "card.claimed",
    "running": "card.claimed",
    "approved": "card.approved",
    "landed": "card.landed",
    "done": "card.landed",
    "submitted": "card.landed",
    "blocked": "card.blocked",
    "failed": "card.blocked",
}
TID_RE = re.compile(r"^T-[0-9]{4}$")

# 契约 §6 的 reason_code 枚举（blocked 事件用）
BLOCKED_REASON_CODES = ("relay_unreachable", "rejected", "auth",
                        "upstream_kind_missing", "path_violation", "other")

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_RELAY = 3
EXIT_CONTRACT = 4


# --------------------------------------------------------------------------
# 日志（永不打印私钥）
# --------------------------------------------------------------------------
_SECRETS = []


def register_secret(value: str) -> None:
    if value and value not in _SECRETS:
        _SECRETS.append(value)


def redact(text: str) -> str:
    out = str(text)
    for secret in _SECRETS:
        if secret and secret in out:
            out = out.replace(secret, "<redacted>")
    return out


_KEYLIKE = re.compile(r"(?:nsec1[0-9a-z]{20,}|[0-9a-f]{64})", re.IGNORECASE)


def scrub(text) -> str:
    """把形似密钥的串打码：nsec1… 与 64 位十六进制（pubkey/私钥）都不进日志。"""
    return _KEYLIKE.sub("<redacted>", redact(str(text)))


def log(msg: str) -> None:
    sys.stderr.write("[bridge] %s\n" % scrub(msg))


# T-0803 结构化日志：一行一个 JSON，字段固定，看板/运维直接按字段过滤。
# 只写 id、事件名、结果、耗时——密钥、正文、本机路径一律不进日志。
LOG_FIELDS = ("tid", "event", "kind", "outcome", "duration_ms")


def log_event(*, tid: str = "", event: str = "", kind: str = "bridge",
              outcome: str = "", duration_ms=None, **extra) -> None:
    payload = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "component": "bridge",
        "tid": scrub(tid)[:64],
        "event": scrub(event)[:64],
        "kind": str(kind)[:32],
        "outcome": scrub(outcome)[:64],
        "duration_ms": None if duration_ms is None else int(duration_ms),
    }
    for key, value in extra.items():
        if key.startswith("_") or value is None:
            continue
        if isinstance(value, (int, float, bool)):
            payload[key] = value
        else:
            payload[key] = scrub(value)[:200]
    sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------
# secp256k1（只为从私钥推 pubkey，BIP340 x-only）
# --------------------------------------------------------------------------
P_CURVE = 2 ** 256 - 2 ** 32 - 977
G_POINT = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)
BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _point_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if a[0] == b[0] and (a[1] + b[1]) % P_CURVE == 0:
        return None
    if a == b:
        lam = (3 * a[0] * a[0]) * pow(2 * a[1], P_CURVE - 2, P_CURVE) % P_CURVE
    else:
        lam = (b[1] - a[1]) * pow(b[0] - a[0], P_CURVE - 2, P_CURVE) % P_CURVE
    x = (lam * lam - a[0] - b[0]) % P_CURVE
    return (x, (lam * (a[0] - x) - a[1]) % P_CURVE)


def _point_mul(k, pt):
    result = None
    while k:
        if k & 1:
            result = _point_add(result, pt)
        pt = _point_add(pt, pt)
        k >>= 1
    return result


def pubkey_from_secret(sk_hex: str) -> str:
    sk = int(sk_hex, 16)
    if not 0 < sk < 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141:
        raise ValueError("私钥不在 secp256k1 合法区间")
    point = _point_mul(sk, G_POINT)
    if point is None:
        raise ValueError("私钥导出的点为空")
    return "%064x" % point[0]


def bech32_to_hex(raw: str) -> str:
    """nsec1… → 32 字节 hex。只做解码，不校验 checksum（garbage 会在区间检查时被拒）。"""
    text = raw.strip().lower()
    pos = text.rfind("1")
    if pos <= 1 or not text.startswith("nsec"):
        raise ValueError("不是 nsec 字符串")
    data = [BECH32.index(c) for c in text[pos + 1:]]
    if len(data) < 6:
        raise ValueError("nsec 数据段太短")
    data = data[:-6]  # 去掉 6 字符 checksum
    acc = 0
    bits = 0
    out = bytearray()
    for value in data:
        acc = (acc << 5) | value
        bits += 5
        while bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    return bytes(out).hex()


def secret_hex(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise ValueError("私钥文件为空")
    if text.startswith("nsec"):
        return bech32_to_hex(text)
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return text.lower()
    raise ValueError("私钥格式无法识别（要 64 位 hex 或 nsec1…）")


# --------------------------------------------------------------------------
# 时间
# --------------------------------------------------------------------------
def parse_iso_epoch(text) -> int | None:
    if not text:
        return None
    value = str(text).strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def time_string(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# 卡片（md front matter 子集 + hive task list --json 覆盖）
# --------------------------------------------------------------------------
# 任务指针（T-0754）：bridge 可能被单独拷到协调仓，所以 import 失败时退回
# 同公式的本地实现；tests/test_task_ref.py 断言两条路径结果一致。
try:  # pragma: no cover - 正常部署走 import
    from pointers import evidence_from_result as _evidence_from_result
    from pointers import task_ref_for as _task_ref_for
except Exception:  # pragma: no cover
    _task_ref_for = None
    _evidence_from_result = None


def _fallback_task_ref(repo: str, tid: str) -> str:
    import base64 as _b64
    digest = hashlib.blake2b(("%s:%s" % (str(repo).lower(), str(tid).upper())).encode(),
                             digest_size=16).digest()
    return "ht_" + _b64.b32encode(digest).decode().rstrip("=").lower()[:22]


def task_ref_of(card: "Card") -> str:
    repo = card.repo or "hiveteam"
    if _task_ref_for is not None:
        return _task_ref_for(repo, card.tid)
    return _fallback_task_ref(repo, card.tid)


def envelope_refs(card: "Card") -> dict:
    """对外身份：指针 + 内部编号（internal_id 只给排障，不参与寻址）。"""
    return {"task_ref": task_ref_of(card), "internal_id": card.tid}


@dataclass
class Card:
    tid: str
    state: str
    repo: str
    title: str = ""
    series: str = ""
    priority: str = "P1"
    project: str = ""
    paths: list = field(default_factory=list)
    needs: list = field(default_factory=list)
    verify: list = field(default_factory=list)
    depends_on: list = field(default_factory=list)
    timeout_minutes: int = 0
    created_epoch: int | None = None
    finished_epoch: int | None = None
    owner: str = ""
    result: str = ""
    source_path: str = ""
    source_sha256: str = ""


def _scalar(value: str):
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
    if text.startswith("'") and text.endswith("'"):
        return text[1:-1]
    if text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    if text in ("null", "~", ""):
        return "" if text == "" else None
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    return text


def parse_front_matter(text: str) -> dict:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    meta = {}
    key = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith(("  ", "\t")) and key:
            item = line.strip()
            if item.startswith("- "):
                if not isinstance(meta.get(key), list):
                    meta[key] = []
                meta[key].append(_scalar(item[2:]))
            continue
        if ":" in line:
            name, _, raw = line.partition(":")
            key = name.strip()
            meta[key] = _scalar(raw)
    return meta


def load_cards_from_md(tasks_dir: str) -> dict:
    cards = {}
    if not os.path.isdir(tasks_dir):
        return cards
    for name in sorted(os.listdir(tasks_dir)):
        if not name.endswith(".md"):
            continue
        path = os.path.join(tasks_dir, name)
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            text = raw.decode("utf-8")
        except OSError as exc:
            log("读卡失败 %s：%s" % (path, exc))
            continue
        meta = parse_front_matter(text)
        tid = str(meta.get("id") or name[:-3])
        if not TID_RE.match(tid):
            continue
        list_fields = {}
        for key, value in (
            ("paths", "paths"), ("needs", "needs"), ("verify", "verify"),
            ("depends_on", "depends_on"),
        ):
            got = meta.get(key) or []
            list_fields[value] = got if isinstance(got, list) else [got]
        cards[tid] = Card(
            tid=tid,
            state=str(meta.get("state") or "ready"),
            repo=str(meta.get("repo") or ""),
            title=str(meta.get("title") or ""),
            series=str(meta.get("series") or ""),
            priority=str(meta.get("priority") or "P1"),
            project=str(meta.get("project") or ""),
            timeout_minutes=int(meta.get("timeout_minutes") or 0),
            created_epoch=parse_iso_epoch(meta.get("created")),
            source_path=os.path.relpath(path, os.path.dirname(tasks_dir)),
            source_sha256=hashlib.sha256(raw).hexdigest(),
            **list_fields,
        )
    return cards


def _run_hive(cfg, args, timeout):
    """调 hive CLI（只读子命令）；失败返回 None，不抛。"""
    cmd = [cfg.python_bin, cfg.hive_py, "--dir", cfg.hive_dir] + list(args)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            env=cfg.hive_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log("hive 调用失败 %r：%s" % (args, exc))
        return None
    if proc.returncode != 0:
        log("hive %r rc=%d：%s" % (args, proc.returncode,
                                  (proc.stderr or b"").decode("utf-8", "replace").strip()[:300]))
        return None
    try:
        return json.loads((proc.stdout or b"").decode("utf-8", "replace"))
    except ValueError:
        log("hive %r 输出不是 JSON" % (args,))
        return None


def load_cards(cfg) -> dict:
    cards = load_cards_from_md(cfg.tasks_dir)
    if not os.path.isfile(cfg.hive_py):
        log("没找到 %s，只用卡面 md（状态以 md 为准）" % cfg.hive_py)
        return cards
    data = _run_hive(cfg, ["task", "list", "--json", "--project", cfg.project], cfg.hive_timeout)
    if not isinstance(data, list):
        log("hive task list 不可用，退化到 md 解析")
        return cards
    for row in data:
        tid = str(row.get("id") or "")
        if not TID_RE.match(tid):
            continue
        card = cards.get(tid) or Card(tid=tid, state="ready", repo=str(row.get("repo") or ""))
        card.state = str(row.get("card_state") or row.get("state") or card.state)
        card.owner = str(row.get("owner") or "")
        card.result = str(row.get("result") or "")
        card.finished_epoch = parse_iso_epoch(row.get("finished_at"))
        if not card.title:
            card.title = str(row.get("title") or "")
        if not card.repo:
            card.repo = str(row.get("repo") or "")
        if not card.series:
            card.series = str(row.get("series") or "")
        cards[tid] = card
    return cards


def load_leases(cfg, cards=None) -> dict:
    """租约来源有两个，必须合并：

    - `hive lease list --json`：file 后端（老）的租约；
    - `hive status --json` 每行的 `lease_id/lease_until/claimed_at/claim_agent`：
      store 后端（cluster serve --claim-backend store）的租约只在这里有，
      T-0650 就是这种情况——lease list 里查不到，却在 status 里有完整租约。

    只有确实有卡处于 claimed/running 且缺租约时才去拉 status（它比 lease list 慢）。
    """
    leases = {}
    if os.path.isfile(cfg.hive_py):
        data = _run_hive(cfg, ["lease", "list", "--json"], cfg.hive_timeout)
        if isinstance(data, dict):
            leases = dict(data)
    missing = []
    for tid, card in (cards or {}).items():
        if card.state in ("claimed", "running") and not (leases.get(tid) or {}).get("lease_id"):
            missing.append(tid)
    if not missing or not os.path.isfile(cfg.hive_py):
        return leases
    rows = _run_hive(cfg, ["status", "--json"], cfg.status_timeout)
    if not isinstance(rows, list):
        log("status --json 不可用，store 后端的租约这次拿不到")
        return leases
    return merge_status_claims(leases, rows)


def merge_status_claims(leases: dict, rows: list) -> dict:
    merged = dict(leases)
    for row in rows:
        tid = str(row.get("id") or "")
        lease_id = str(row.get("lease_id") or "")
        if not TID_RE.match(tid) or not lease_id:
            continue
        merged[tid] = {
            "task_id": tid,
            "lease_id": lease_id,
            "lease_until": row.get("lease_until") or "",
            "claimed_at": row.get("claimed_at") or "",
            "agent": row.get("claim_agent") or row.get("owner") or "",
            "owner": row.get("owner") or "",
        }
    return merged


def load_result(cfg, tid: str):
    if not os.path.isfile(cfg.hive_py):
        return None
    data = _run_hive(cfg, ["result", tid, "--json"], cfg.hive_timeout)
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------
# 账本
# --------------------------------------------------------------------------
class Ledger:
    def __init__(self, path: str):
        self.path = path
        self.data = {"version": 1, "events": {}, "cards": {}}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, ValueError) as exc:
                raise ValueError("账本无法读取：%s" % exc)

    def card(self, tid: str) -> dict:
        return self.data.setdefault("cards", {}).setdefault(
            tid, {"last_event": "", "root_id": "", "first_seen": 0, "counts": {},
                  "channel": "", "members": {}, "approval": {}}
        )

    def channel(self, tid: str) -> str:
        card = self.card(tid)
        known = str(card.get("channel") or "")
        if known:
            return known
        for tag in (card.get("last_template") or {}).get("tags") or []:
            if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "h":
                return str(tag[1])
        return ""

    def set_channel(self, tid: str, uuid: str) -> None:
        self.card(tid)["channel"] = str(uuid or "")

    # -- D10 审批 ----------------------------------------------------------
    def approval(self, tid: str) -> dict:
        card = self.card(tid)
        entry = card.get("approval")
        if not isinstance(entry, dict):
            entry = card["approval"] = {}
        return entry

    def set_approval(self, tid: str, reaction: str, approver: str, pubkey: str,
                     occurred: int) -> None:
        entry = self.approval(tid)
        entry.update({
            "reaction": str(reaction), "approver": str(approver),
            "pubkey": str(pubkey), "occurred": int(occurred),
        })

    def mark_approved(self, tid: str, event_id: str, commit: str = "",
                      checks=None) -> None:
        entry = self.approval(tid)
        entry["event_id"] = str(event_id)
        entry["commit"] = str(commit or "")
        entry["checks"] = list(checks or [])
        entry["writeback"] = "pending"

    def mark_writeback(self, tid: str, status: str) -> None:
        entry = self.approval(tid)
        entry["writeback"] = str(status)
        entry["writeback_at"] = int(time.time())

    def pending_writebacks(self) -> list:
        out = []
        for tid, card in sorted(self.data.get("cards", {}).items()):
            entry = card.get("approval") or {}
            if entry.get("event_id") and entry.get("writeback") in ("pending", "failed"):
                out.append((tid, entry))
        return out

    # -- D11 认领 ----------------------------------------------------------
    def claim(self, tid: str) -> dict:
        card = self.card(tid)
        entry = card.get("claim")
        if not isinstance(entry, dict):
            entry = card["claim"] = {}
        return entry

    def set_claim(self, tid: str, event_id: str, agent: str, pubkey: str,
                  occurred: int) -> None:
        """记下“频道里有人认领了”的事实，但还没回写 hive。"""
        entry = self.claim(tid)
        entry.update({
            "event_id": str(event_id), "agent": str(agent),
            "pubkey": str(pubkey), "occurred": int(occurred),
            "writeback": "pending",
        })

    def mark_claim_writeback(self, tid: str, status: str, detail: str = "") -> None:
        entry = self.claim(tid)
        entry["writeback"] = str(status)
        entry["writeback_at"] = int(time.time())
        if detail:
            entry["detail"] = str(detail)[:500]

    def pending_claims(self) -> list:
        out = []
        for tid, card in sorted(self.data.get("cards", {}).items()):
            entry = card.get("claim") or {}
            if entry.get("event_id") and entry.get("writeback") in ("pending", "failed"):
                out.append((tid, entry))
        return out

    def mark_claim_blocked(self, tid: str, event_id: str) -> None:
        """冲突的 card.blocked 已发出，记下 event_id 避免下一轮重发。"""
        entry = self.claim(tid)
        entry["blocked_event_id"] = str(event_id)
        entry["writeback"] = "blocked"
        entry["writeback_at"] = int(time.time())

    def has_member(self, tid: str, role: str) -> bool:
        return bool(self.card(tid).get("members", {}).get(role))

    def mark_member(self, tid: str, role: str, pubkey: str) -> None:
        self.card(tid).setdefault("members", {})[role] = str(pubkey or "")

    def published(self, idem: str) -> dict | None:
        entry = self.data.get("events", {}).get(idem)
        if entry and entry.get("status") == "published":
            return entry
        return None

    def counts(self, tid: str) -> dict:
        return self.card(tid).setdefault("counts", {})

    def next_revision(self, tid: str, event: str) -> int:
        return int(self.counts(tid).get(event, 0)) + 1

    def mark_published(self, tid: str, event: str, revision: int, idem: str,
                       event_id: str, created_at: int, template: dict) -> None:
        self.data.setdefault("events", {})[idem] = {
            "tid": tid,
            "event": event,
            "revision": revision,
            "event_id": event_id,
            "created_at": created_at,
            "published_at": int(time.time()),
            "status": "published",
            # D13：镜像时要从原模板里取 channel/actor，避免另存一份身份字段
            "template": template,
        }
        card = self.card(tid)
        card["last_event"] = event
        card["counts"][event] = revision
        if event == "card.created":
            card["root_id"] = event_id
        channel = ""
        for tag in template.get("tags") or []:
            if isinstance(tag, list) and len(tag) >= 2 and tag[0] == "h":
                channel = str(tag[1])
                break
        if channel and channel != PLACEHOLDER_CHANNEL:
            card["channel"] = channel
        card["first_seen"] = card.get("first_seen") or created_at
        card["last_template"] = template

    def mark_failed(self, tid: str, event: str, revision: int, idem: str, reason: str) -> None:
        self.data.setdefault("events", {})[idem] = {
            "tid": tid,
            "event": event,
            "revision": revision,
            "status": "failed",
            "reason": reason[:500],
            "failed_at": int(time.time()),
        }

    # -- D13 审计镜像 ------------------------------------------------------
    def audit(self) -> dict:
        entry = self.data.setdefault("audit", {})
        entry.setdefault("channel", "")
        entry.setdefault("mirrored", {})
        return entry

    def audit_channel(self) -> str:
        return str(self.audit().get("channel") or "")

    def set_audit_channel(self, uuid: str) -> None:
        self.audit()["channel"] = str(uuid or "")

    def audit_backlog(self) -> list:
        """已发布但还没镜像的 card.* 事件，按原发生时间排序（含历史账本无模板项）。"""
        mirrored = self.audit().get("mirrored") or {}
        rows = []
        for idem, entry in (self.data.get("events") or {}).items():
            if not isinstance(entry, dict) or entry.get("status") != "published":
                continue
            event = str(entry.get("event") or "")
            if not event.startswith("card.") or event == AUDIT_EVENT:
                continue
            if idem in mirrored:
                continue
            rows.append((idem, entry))
        rows.sort(key=lambda kv: (int(kv[1].get("created_at") or 0),
                                  int(kv[1].get("published_at") or 0), kv[0]))
        return rows

    def mark_mirrored(self, idem: str, audit_event_id: str) -> None:
        self.audit().setdefault("mirrored", {})[idem] = {
            "event_id": str(audit_event_id or ""),
            "mirrored_at": int(time.time()),
        }

    def audit_member(self, role: str) -> bool:
        return bool(self.audit().setdefault("members", {}).get(role))

    def mark_audit_member(self, role: str, pubkey: str) -> None:
        self.audit().setdefault("members", {})[role] = str(pubkey or "")

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        handle, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def _env(name, default=""):
    value = os.environ.get(name)
    return default if value is None else value.strip()


@dataclass
class Config:
    repo_root: str
    hive_dir: str
    project: str
    state_dir: str
    relay_url: str
    nsec_file: str
    buzz_bin: str
    python_bin: str
    channel_uuid: str
    channel_map: dict
    bridge_id: str
    human_key_file: str = ""
    agent_key_file: str = ""
    bridge_key_file: str = ""
    human_id: str = "skywalk"
    agent_id: str = ""
    #: agent 公钥 → hive agent 名（D11 身份映射；见 agent_id_for_pubkey）
    agent_map: dict = field(default_factory=dict)
    channel_type: str = "stream"
    channel_visibility: str = "private"
    #: D13 审计镜像频道名（单一、只追加）
    audit_channel_name: str = AUDIT_CHANNEL_NAME
    hive_timeout: int = 90
    status_timeout: int = 150
    publish_timeout: int = 60

    @property
    def hive_py(self) -> str:
        return os.path.join(self.hive_dir, "hive.py")

    @property
    def tasks_dir(self) -> str:
        return os.path.join(self.hive_dir, "tasks", self.project)

    @property
    def ledger_path(self) -> str:
        return os.path.join(self.state_dir, "ledger.json")

    def hive_env(self) -> dict:
        env = os.environ.copy()
        # hive.py 的 JSON 输出里有中文/符号（`↔` 等）。子进程按父进程 locale
        # 编码写 stdout，在 Windows 的 GBK 控制台下会抛 UnicodeEncodeError 变成
        # 空输出；强制 UTF-8 让 bridge 在两种平台上拿到同一份字节。
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return env

    def channel_for(self, tid: str) -> str:
        if tid in self.channel_map:
            return self.channel_map[tid]
        key = "task-%s" % tid
        if key in self.channel_map:
            return self.channel_map[key]
        return self.channel_uuid

    @classmethod
    def from_env(cls, dry_run: bool) -> "Config":
        here = os.path.dirname(os.path.abspath(__file__))
        repo_root = os.path.dirname(here)
        hive_dir = _env("HIVE_DIR")
        if not hive_dir:
            raise ValueError("缺 HIVE_DIR（hive 协调仓根目录，里面有 hive.py 和 tasks/）")
        state_dir = _env("BRIDGE_STATE_DIR") or os.path.join(here, ".state")
        channel_map = {}
        raw_map = _env("BUZZ_CHANNEL_MAP")
        if raw_map:
            try:
                parsed = json.loads(raw_map)
            except ValueError as exc:
                raise ValueError("BUZZ_CHANNEL_MAP 不是合法 JSON：%s" % exc)
            if isinstance(parsed, dict):
                channel_map = {str(k): str(v) for k, v in parsed.items()}
        agent_map = {}
        raw_agents = _env("BUZZ_AGENT_MAP")
        if raw_agents:
            try:
                parsed_agents = json.loads(raw_agents)
            except ValueError as exc:
                raise ValueError("BUZZ_AGENT_MAP 不是合法 JSON：%s" % exc)
            if isinstance(parsed_agents, dict):
                agent_map = {str(k).lower(): str(v) for k, v in parsed_agents.items()}
        cfg = cls(
            repo_root=repo_root,
            hive_dir=os.path.abspath(hive_dir),
            project=_env("PROJECT", "hiveteam") or "hiveteam",
            state_dir=os.path.abspath(state_dir),
            relay_url=_env("BUZZ_RELAY_URL", "http://127.0.0.1:3000"),
            nsec_file=_env("BUZZ_NSEC_FILE"),
            buzz_bin=_env("BUZZ_BIN", "buzz") or "buzz",
            python_bin=_env("PYTHON_BIN", sys.executable or "python3"),
            channel_uuid=_env("BUZZ_CHANNEL_UUID"),
            channel_map=channel_map,
            bridge_id=_env("BUZZ_BRIDGE_ID", "hive-buzz-bridge"),
            human_key_file=_env("D6_HUMAN_KEY_FILE"),
            agent_key_file=_env("D6_AGENT_KEY_FILE"),
            # 兼容 D3：老的 BUZZ_NSEC_FILE 就是 bridge 服务钥
            bridge_key_file=_env("D6_BRIDGE_KEY_FILE") or _env("BUZZ_NSEC_FILE"),
            human_id=_env("D6_HUMAN_ID", "skywalk") or "skywalk",
            agent_id=_env("D6_AGENT_ID"),
            agent_map=agent_map,
            channel_type=_env("BUZZ_CHANNEL_TYPE", CHANNEL_TYPE) or CHANNEL_TYPE,
            channel_visibility=_env("BUZZ_CHANNEL_VISIBILITY", CHANNEL_VISIBILITY) or CHANNEL_VISIBILITY,
            audit_channel_name=_env("BRIDGE_AUDIT_CHANNEL", AUDIT_CHANNEL_NAME) or AUDIT_CHANNEL_NAME,
        )
        return cfg


# --------------------------------------------------------------------------
# D8 分签：三类密钥
# --------------------------------------------------------------------------
def placeholder_pubkey(role: str) -> str:
    """dry-run 缺钥时的占位 pubkey（合法 hex64，绝不会被当成真身份发布）。"""
    return hashlib.sha256(("dry-run:%s" % role).encode("utf-8")).hexdigest()


def role_key_path(cfg: "Config", role: str) -> str:
    return {
        ROLE_HUMAN: cfg.human_key_file,
        ROLE_AGENT: cfg.agent_key_file,
        ROLE_BRIDGE: cfg.bridge_key_file,
    }.get(role, "")


def _secret_text(role: str, path: str) -> str:
    inline = _env("D6_%s_KEY" % role.upper())
    if inline:
        return inline
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    return ""


def load_signers(cfg: "Config", dry_run: bool = False) -> dict:
    """返回 {role: {"secret":…, "pubkey":…}}；真实投递缺钥直接报错，不降级。"""
    signers = {}
    missing = []
    for role in ROLES:
        raw = _secret_text(role, role_key_path(cfg, role))
        if raw:
            secret = secret_hex(raw)
            register_secret(secret)
            register_secret(raw)
            signers[role] = {"secret": secret, "pubkey": pubkey_from_secret(secret)}
        elif dry_run:
            signers[role] = {"secret": "", "pubkey": placeholder_pubkey(role)}
        else:
            missing.append(role)
    if missing:
        raise ValueError(
            "缺 %s 密钥（D6_<ROLE>_KEY / D6_<ROLE>_KEY_FILE；bridge 也接受 BUZZ_NSEC_FILE）；"
            "D8 分签不允许降级为单钥" % "/".join(missing))
    return signers


def actor_id_for(role: str, cfg: "Config", card: "Card", lease: dict) -> str:
    if role == ROLE_HUMAN:
        return cfg.human_id or "skywalk"
    if role == ROLE_AGENT:
        return str((lease or {}).get("agent") or (lease or {}).get("owner")
                   or card.owner or cfg.agent_id or "agent")
    return cfg.bridge_id


def agent_id_for_pubkey(cfg: "Config", pubkey: str) -> str:
    """agent 公钥 → hive agent 名（D11 身份映射）。

    三级来源，前一级为空才落到下一级：
      1. `BUZZ_AGENT_MAP`（JSON `{"<hex64>": "<agent 名>"}`）——多 agent 部署的唯一正确做法；
      2. `D6_AGENT_ID`——单 agent 部署的默认身份；
      3. 空串——调用方必须当成「映射不上」处理，**绝不猜名字**。
    """
    key = str(pubkey or "").strip().lower()
    if key:
        mapped = (cfg.agent_map or {}).get(key)
        if mapped:
            return str(mapped)
    return str(cfg.agent_id or "")


# --------------------------------------------------------------------------
# 事件构造
# --------------------------------------------------------------------------
def canonical_id(pubkey: str, created_at: int, kind: int, tags: list, content: str) -> str:
    payload = [0, pubkey, created_at, kind, tags, content]
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def created_card_payload(card: Card) -> dict:
    return {
        "title": card.title,
        "series": card.series,
        "priority": card.priority,
        "paths": list(card.paths),
        "needs": list(card.needs),
        "verify": list(card.verify),
        "depends_on": list(card.depends_on),
        "timeout_minutes": card.timeout_minutes,
        "source": {"path": card.source_path, "sha256": card.source_sha256},
    }


def claimed_card_payload(card: Card, lease: dict, worktree_root: str) -> dict:
    return {
        "agent": lease.get("agent") or lease.get("owner") or card.owner or "unknown",
        "lease_id": str(lease.get("lease_id") or ""),
        "lease_expires_at": time_string(parse_iso_epoch(lease.get("lease_until")) or 0),
        "branch": "task/%s" % card.tid,
        "worktree": "%s/%s" % (worktree_root.rstrip("/"), card.tid),
    }


def verify_checks(result: dict | None) -> list:
    checks = []
    for item in (result or {}).get("verify") or []:
        if isinstance(item, dict) and item.get("cmd"):
            checks.append({"cmd": str(item["cmd"])[:512], "rc": int(item.get("code", 0))})
    return checks


def landed_card_payload(result: dict) -> dict:
    payload = {
        "branch": str(result.get("branch") or ""),
        "commit": str(result.get("head") or ""),
        "merged_at": time_string(parse_iso_epoch(result.get("finished_at")) or 0),
        "verify": verify_checks(result),
    }
    # 证据包（T-0754 §3.3）：只搬结果里真实存在的字段，缺 head 就没有 evidence。
    evidence = _evidence_from_result(result) if _evidence_from_result is not None else None
    if evidence:
        payload["evidence"] = evidence
    return payload


def approved_card_payload(approval: dict, result: dict) -> dict:
    return {
        "approver": str(approval.get("approver") or "")[:64],
        "approver_kind": "human",
        "commit": str(result.get("head") or ""),
        "checks": verify_checks(result),
    }


def blocked_card_payload(card: Card, result: dict | None, since: int,
                         detail: str = "", reason_code: str = "other") -> dict:
    text = str(detail or "")
    if not text and isinstance(result, dict):
        for line in str(result.get("summary") or "").splitlines():
            if line.strip():
                text = line.strip()
                break
        if not text and result.get("exit_code") is not None:
            text = "hive result status=%s exit_code=%s" % (
                result.get("status"), result.get("exit_code"))
    if not text:
        text = "hive 卡片状态为 %s" % card.state
    return {
        "reason_code": reason_code if reason_code in BLOCKED_REASON_CODES else "other",
        "detail": text[:1500],
        "since": time_string(since),
    }


def occurred_epoch_for(event: str, card: Card, lease: dict, result: dict, first_seen: int,
                       approval: dict | None = None, claim: dict | None = None) -> int:
    if event == "card.created" and card.created_epoch:
        return card.created_epoch
    if event == "card.claimed":
        stamp = parse_iso_epoch(lease.get("claimed_at")) if lease else None
        # D11：agent 在频道里认领的时间比 lease 的 claimed_at 更贴近“人看到的那一刻”，
        # 但契约要求 occurred_at 取 hive 状态时间，所以只在没有租约时间时兜底。
        return stamp or int((claim or {}).get("occurred") or 0) or card.finished_epoch or first_seen
    if event == "card.approved":
        return int((approval or {}).get("occurred") or first_seen)
    if event == "card.blocked":
        # D11 认领冲突：occurred 取“频道里认领那一刻”，否则取 hive 结果时间。
        conflict = int((claim or {}).get("occurred") or 0)
        if conflict and (claim or {}).get("writeback") == "blocked":
            return conflict
        stamp = parse_iso_epoch((result or {}).get("finished_at")) or card.finished_epoch
        return stamp or first_seen
    if event == "card.landed":
        stamp = parse_iso_epoch((result or {}).get("finished_at")) or card.finished_epoch
        return stamp or first_seen
    return first_seen


# --------------------------------------------------------------------------
# 计划
# --------------------------------------------------------------------------
@dataclass
class PlanItem:
    tid: str
    event: str
    revision: int
    idem: str
    created_at: int
    template: dict
    event_id: str
    signer_role: str = ROLE_BRIDGE
    #: 这条 blocked 是 D11 认领冲突造成的（发完要在账本记 blocked_event_id）
    claim_conflict: bool = False


def normalize_paths(paths) -> list:
    out = []
    for item in paths or []:
        text = str(item).strip().strip("/")
        if re.fullmatch(r"[A-Za-z0-9._-]+", text):
            out.append(text)
    return out


def plan(cfg: Config, cards: dict, leases: dict, ledger: Ledger, signers: dict,
         result_loader=None, worktree_root="/home/skywalk/.hive/wt"):
    planned, skipped = [], []
    for tid in sorted(cards):
        card = cards[tid]
        entry = ledger.card(tid)
        approval = entry.get("approval") or {}
        conflict = entry.get("claim") or {}
        # D11：频道里认领失败 → 改发 card.blocked（说明为什么没回写 hive）。
        # 优先级最高：它描述的是“刚刚发生的认领被拒”，比卡面状态更新。
        conflict_blocked = (conflict.get("writeback") == "blocked"
                            and bool(conflict.get("detail"))
                            and not conflict.get("blocked_event_id"))
        approved_idem = "%s:card.approved:%d" % (
            tid, int(ledger.counts(tid).get("card.approved", 0)) + 1)
        if conflict_blocked:
            event = "card.blocked"
        elif approval and not approval.get("event_id") \
                and not ledger.published(approved_idem):
            # D10：Buzz 里已有合格审批、但还没发过 card.approved，优先补
            # （哪怕卡面已经是 done）。发过之后 approval.event_id 已落账，
            # 不能再抢在 landed/blocked 前面，否则卡永远停在 approved。
            event = "card.approved"
        elif approval and approval.get("event_id") \
                and card.state in ("ready", "claimed", "running"):
            # 审批已投影、卡还没到 submitted/done：不倒退去重发 created/claimed，
            # 等卡面推进后再发 landed。
            skipped.append((tid, "already_approved_waiting_land"))
            continue
        else:
            event = STATE_TO_EVENT.get(card.state)
            if not event:
                skipped.append((tid, "state_%s_not_mapped" % card.state))
                continue
            if event == "card.approved":
                skipped.append((tid, "approval_not_observed（Buzz 里还没有合格审批）"))
                continue
        if not entry.get("first_seen"):
            # 记在内存里：dry-run 不落盘，真实投递成功后才保存
            entry["first_seen"] = int(time.time())

        root_id = entry.get("root_id") or ""
        if event != "card.created" and not root_id:
            # 线程根还没落库：本轮先补 card.created，迁移留到下一轮（契约 §5 顺序约束）
            skipped.append((tid, "root_first（本轮先建线程根 %s）" % event))
            event = "card.created"

        revision = ledger.next_revision(tid, event)
        if not conflict_blocked and entry.get("last_event") == event and ledger.published(
                "%s:%s:%d" % (tid, event, ledger.counts(tid).get(event, 0))):
            skipped.append((tid, "already_%s" % event.split(".", 1)[1]))
            continue
        if conflict_blocked and ledger.published(
                "%s:%s:%d" % (tid, "card.blocked", ledger.counts(tid).get("card.blocked", 0))):
            skipped.append((tid, "already_blocked"))
            continue

        lease = leases.get(tid) or {}
        result = None
        if event in ("card.landed", "card.blocked", "card.approved") and result_loader:
            result = result_loader(tid)

        if event == "card.created":
            payload = created_card_payload(card)
            if not payload["paths"] or not payload["verify"] or not payload["series"]:
                skipped.append((tid, "card_meta_incomplete（paths/verify/series 缺）"))
                continue
            payload["paths"] = normalize_paths(payload["paths"])
            if not payload["paths"]:
                skipped.append((tid, "card_meta_incomplete（paths 不合契约命名）"))
                continue
        elif event == "card.claimed":
            lease_id = str(lease.get("lease_id") or "")
            if not lease_id:
                skipped.append((tid, "lease_unknown（没有 active lease 记录）"))
                continue
            payload = claimed_card_payload(card, lease, worktree_root)
        elif event == "card.approved":
            if not approval.get("pubkey") or not approval.get("approver"):
                skipped.append((tid, "approval_incomplete（缺审批者）"))
                continue
            if not isinstance(result, dict):
                skipped.append((tid, "approval_result_missing（hive result 不可读）"))
                continue
            payload = approved_card_payload(approval, result)
            if not re.fullmatch(r"[0-9a-f]{7,64}", payload["commit"]):
                skipped.append((tid, "approval_commit_missing（result.head 不是 hex）"))
                continue
            if not payload["checks"]:
                skipped.append((tid, "approval_checks_missing（result.verify 为空）"))
                continue
        elif event == "card.landed":
            if not isinstance(result, dict):
                skipped.append((tid, "result_missing"))
                continue
            payload = landed_card_payload(result)
            if not payload["commit"] or not payload["branch"] or not payload["verify"]:
                skipped.append((tid, "result_incomplete（branch/commit/verify 缺）"))
                continue
            if not re.fullmatch(r"[0-9a-f]{7,64}", payload["commit"]):
                skipped.append((tid, "result_commit_not_hex"))
                continue
        else:  # card.blocked
            if not isinstance(result, dict):
                result = None
            if conflict_blocked:
                payload = blocked_card_payload(
                    card, result, int(conflict.get("occurred") or entry["first_seen"]),
                    detail=str(conflict["detail"]), reason_code="other")
            else:
                payload = blocked_card_payload(
                    card, result, card.finished_epoch or entry["first_seen"])

        occurred = occurred_epoch_for(event, card, lease, result or {}, entry["first_seen"],
                                       approval=approval, claim=conflict)
        occurred = max(int(occurred), 1)
        idem = "%s:%s:%d" % (tid, event, revision)
        role = ROLE_FOR_EVENT[event]
        signer = signers.get(role)
        if not signer:
            raise ValueError("缺 %s 密钥，无法签 %s（%s）" % (role, event, tid))
        signer_pubkey = signer["pubkey"]
        actor_id = actor_id_for(role, cfg, card, lease)
        if event == "card.claimed" and conflict.get("agent"):
            actor_id = str(conflict["agent"])
        content = {
            "v": 0,
            "event": event,
            "idem": idem,
            "tid": tid,
            **envelope_refs(card),
            "repo": card.repo or cfg.project,
            "revision": revision,
            "occurred_at": time_string(occurred),
            "channel": "task-%s" % tid,
            "state": EVENT_STATE[event],
            "actor": {"kind": role,
                      "id": actor_id[:64],
                      "pubkey": signer_pubkey},
            "card": payload,
        }
        content_text = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        channel = ledger.channel(tid) or cfg.channel_for(tid) or PLACEHOLDER_CHANNEL
        tags = [
            ["h", channel],
            ["t", "hive.card." + event.split(".", 1)[1]],
            ["t", CONTRACT_VERSION],
            ["p", signer_pubkey],
        ]
        if event != "card.created":
            tags.append(["e", root_id, "", "root"])
        template = {"kind": EVENT_KIND[event], "content": content_text,
                    "tags": tags, "created_at": occurred}
        planned.append(PlanItem(
            tid=tid, event=event, revision=revision, idem=idem, created_at=occurred,
            template=template,
            event_id=canonical_id(signer_pubkey, occurred, EVENT_KIND[event], tags, content_text),
            signer_role=role,
            claim_conflict=conflict_blocked and event == "card.blocked",
        ))
    # 同 tid 串行：本轮有 created 就不发该卡后续事件（契约 §5 顺序约束）
    root_new = {item.tid for item in planned if item.event == "card.created"}
    kept = []
    for item in planned:
        if item.event != "card.created" and item.tid in root_new:
            skipped.append((item.tid, "deferred_after_new_root"))
            continue
        kept.append(item)
    return kept, skipped


# --------------------------------------------------------------------------
# 发布
# --------------------------------------------------------------------------
class PublishError(Exception):
    exit_code = EXIT_RELAY


class RelayUnreachable(PublishError):
    exit_code = EXIT_RELAY


class AuthFailed(PublishError):
    exit_code = EXIT_RELAY


@dataclass
class PublishResult:
    event_id: str
    accepted: bool
    message: str
    rc: int


class BuzzCliPublisher:
    def __init__(self, cfg: Config, signers: dict | None = None):
        self.cfg = cfg
        self.signers = signers or load_signers(cfg)
        # 兼容旧调用方：默认展示 bridge 身份
        self.pubkey = self.signers[ROLE_BRIDGE]["pubkey"]

    def publish(self, template: dict, role: str = ROLE_BRIDGE) -> PublishResult:
        signer = self.signers.get(role) or {}
        secret = signer.get("secret") or ""
        if not secret:
            raise PublishError("缺 %s 私钥，拒绝发布（不降级）" % role)
        env = os.environ.copy()
        env["BUZZ_PRIVATE_KEY"] = secret
        env["BUZZ_RELAY_URL"] = self.cfg.relay_url
        cmd = [self.cfg.buzz_bin, "raw", "publish", "--event-json",
               json.dumps(template, ensure_ascii=False, separators=(",", ":"))]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=self.cfg.publish_timeout, env=env)
        except subprocess.TimeoutExpired:
            raise RelayUnreachable("buzz raw publish 超时（%ss）" % self.cfg.publish_timeout)
        except OSError as exc:
            raise RelayUnreachable("buzz 无法执行：%s" % exc)
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode == 2:
            raise RelayUnreachable("relay 不可达/网络错误：%s" % redact(stderr)[:400])
        if proc.returncode == 3:
            raise AuthFailed("鉴权失败：%s" % redact(stderr)[:400])
        if proc.returncode != 0:
            raise PublishError("buzz 退出码 %d：%s" % (proc.returncode, redact(stderr)[:400]))
        try:
            payload = json.loads(stdout)
        except ValueError:
            raise PublishError("无法解析 buzz 输出：%s" % redact(stdout)[:300])
        return PublishResult(
            event_id=str(payload.get("event_id") or ""),
            accepted=bool(payload.get("accepted", True)),
            message=str(payload.get("message") or ""),
            rc=proc.returncode,
        )


class NullPublisher:
    """dry-run 用：不发，只给 pubkey（dry-run 允许没有密钥）。"""

    def __init__(self, pubkey: str, signers: dict | None = None):
        self.pubkey = pubkey
        self.signers = signers or {}

    def publish(self, template: dict, role: str = ROLE_BRIDGE):  # pragma: no cover
        raise PublishError("dry-run 不发布")


# --------------------------------------------------------------------------
# D9 频道生命周期：task-<tid> 私有频道
# --------------------------------------------------------------------------
def channel_name(tid: str) -> str:
    return "task-%s" % tid


def buzz_json(cfg: Config, args, secret: str, timeout: int | None = None):
    """调 buzz CLI 的 --format json 子命令，返回解析后的 JSON。"""
    env = os.environ.copy()
    env["BUZZ_PRIVATE_KEY"] = secret
    env["BUZZ_RELAY_URL"] = cfg.relay_url
    cmd = [cfg.buzz_bin, "--format", "json"] + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout or cfg.publish_timeout, env=env)
    except subprocess.TimeoutExpired:
        raise RelayUnreachable("buzz %r 超时（%ss）" % (args[:2], timeout or cfg.publish_timeout))
    except OSError as exc:
        raise RelayUnreachable("buzz 无法执行：%s" % exc)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if proc.returncode == 2:
        raise RelayUnreachable("relay 不可达/网络错误：%s" % redact(stderr)[:400])
    if proc.returncode == 3:
        raise AuthFailed("鉴权失败：%s" % redact(stderr)[:400])
    if proc.returncode != 0:
        raise PublishError("buzz 退出码 %d：%s" % (proc.returncode, redact(stderr or stdout)[:400]))
    try:
        return json.loads(stdout)
    except ValueError:
        raise PublishError("无法解析 buzz 输出：%s" % redact(stdout)[:300])


def list_channels(cfg: Config, secret: str) -> list:
    data = buzz_json(cfg, ["channels", "list"], secret)
    return data if isinstance(data, list) else []


def find_channel(cfg: Config, secret: str, name: str) -> str:
    """按名字找已存在的频道；relay 允许重名，必须客户端查重。"""
    for item in list_channels(cfg, secret):
        if isinstance(item, dict) and str(item.get("name") or "") == name:
            return str(item.get("channel_id") or "")
    return ""


def create_channel(cfg: Config, secret: str, name: str) -> str:
    data = buzz_json(cfg, ["channels", "create", "--name", name,
                           "--type", cfg.channel_type,
                           "--visibility", cfg.channel_visibility], secret)
    if not isinstance(data, dict) or not data.get("accepted", False):
        raise PublishError("建频道 %s 被拒：%s" % (name, redact(str(data))[:300]))
    uuid = str(data.get("channel_id") or "")
    if not uuid:
        raise PublishError("建频道 %s 没回 channel_id：%s" % (name, redact(str(data))[:300]))
    return uuid


def add_member(cfg: Config, secret: str, uuid: str, pubkey: str, role: str) -> None:
    data = buzz_json(cfg, ["channels", "add-member", "--channel", uuid,
                           "--pubkey", pubkey, "--role", role], secret)
    if not isinstance(data, dict) or not data.get("accepted", False):
        raise PublishError("加成员 %s(%s) 被拒：%s" % (pubkey[:12], role, redact(str(data))[:300]))


def seed_members(cfg: Config, ledger: "Ledger", tid: str, uuid: str,
                 signers: dict, roles) -> None:
    secret = signers[ROLE_BRIDGE]["secret"]
    for role in roles:
        pubkey = (signers.get(role) or {}).get("pubkey") or ""
        if not pubkey or ledger.has_member(tid, role):
            continue
        add_member(cfg, secret, uuid, pubkey, CHANNEL_MEMBER_ROLE[role])
        ledger.mark_member(tid, role, pubkey)
        log("频道 %s 加成员 %s(%s)" % (channel_name(tid), pubkey[:12], CHANNEL_MEMBER_ROLE[role]))


def ensure_channel(cfg: Config, ledger: "Ledger", tid: str, signers: dict) -> str:
    """幂等：账本有就用账本的；否则按名字查，查不到才建，最后补人成员。"""
    uuid = ledger.channel(tid)
    name = channel_name(tid)
    secret = signers[ROLE_BRIDGE]["secret"]
    if uuid:
        seed_members(cfg, ledger, tid, uuid, signers, (ROLE_HUMAN,))
        return uuid
    uuid = find_channel(cfg, secret, name)
    if uuid:
        log("频道 %s 已存在（%s），复用" % (name, uuid[:8]))
    else:
        uuid = create_channel(cfg, secret, name)
        log("已建私有频道 %s → %s" % (name, uuid))
    ledger.set_channel(tid, uuid)
    seed_members(cfg, ledger, tid, uuid, signers, (ROLE_HUMAN,))
    return uuid


# --------------------------------------------------------------------------
# D13 审计镜像：所有 card.* → hive-audit（只追加，带原事件 id）
# --------------------------------------------------------------------------
def audit_channel_name(cfg: Config) -> str:
    return cfg.audit_channel_name or AUDIT_CHANNEL_NAME


def ensure_audit_channel(cfg: Config, ledger: "Ledger", signers: dict) -> str:
    """幂等拿审计频道：账本优先，其次按名字查，最后建；人钥补 owner。"""
    uuid = ledger.audit_channel()
    name = audit_channel_name(cfg)
    secret = signers[ROLE_BRIDGE]["secret"]
    if not uuid:
        uuid = find_channel(cfg, secret, name)
        if uuid:
            log("审计频道 %s 已存在（%s），复用" % (name, uuid[:8]))
        else:
            uuid = create_channel(cfg, secret, name)
            log("已建审计频道 %s → %s" % (name, uuid))
        ledger.set_audit_channel(uuid)
    human = signers.get(ROLE_HUMAN) or {}
    if human.get("pubkey") and not ledger.audit_member(ROLE_HUMAN):
        add_member(cfg, secret, uuid, human["pubkey"],
                   CHANNEL_MEMBER_ROLE[ROLE_HUMAN])
        ledger.mark_audit_member(ROLE_HUMAN, human["pubkey"])
        log("审计频道加成员 %s(owner)" % human["pubkey"][:12])
    return uuid


def audit_template(cfg: Config, uuid: str, signers: dict, idem: str,
                   entry: dict) -> dict:
    """把一条已发布事件压成审计镜像：保留原事件 id/类型/频道/签名者。

    镜像本身由 bridge 钥签，`card.mirror_of` + `e` tag 指回原事件；原事件仍在
    `task-<tid>` 频道，审计频道只做集中、只追加的证据索引。
    """
    template = entry.get("template") or {}
    try:
        source = json.loads(template.get("content") or "{}")
    except ValueError:
        source = {}
    if not isinstance(source, dict):
        source = {}
    tid = str(entry.get("tid") or source.get("tid") or "")
    event = str(entry.get("event") or source.get("event") or "")
    source_id = str(entry.get("event_id") or "")
    occurred = int(entry.get("created_at") or 0) or int(time.time())
    bridge_pub = signers[ROLE_BRIDGE]["pubkey"]
    name = audit_channel_name(cfg)
    content = {
        "v": 0,
        "event": AUDIT_EVENT,
        "idem": "%s:audit" % idem,
        "tid": tid,
        "repo": source.get("repo") or cfg.project,
        "revision": int(source.get("revision") or entry.get("revision") or 1),
        "occurred_at": source.get("occurred_at") or time_string(occurred),
        "channel": name,
        "state": source.get("state") or EVENT_STATE.get(event, ""),
        "actor": {"kind": ROLE_BRIDGE, "id": cfg.bridge_id[:64],
                  "pubkey": bridge_pub},
        "card": {
            "mirror_of": source_id,
            "source_event": event,
            "source_idem": idem,
            "source_channel": source.get("channel") or "task-%s" % tid,
            "source_actor": source.get("actor") or {},
        },
    }
    action = event.split(".", 1)[1] if "." in event else event
    tags = [
        ["h", uuid],
        ["t", "hive.audit"],
        ["t", "hive.card." + action],
        ["t", CONTRACT_VERSION],
        ["p", bridge_pub],
        ["e", source_id, "", "audit"],
    ]
    content_text = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return {"kind": EVENT_KIND.get(event, 45003), "content": content_text,
            "tags": tags, "created_at": occurred}


def mirror_audit(cfg: Config, ledger: "Ledger", signers: dict, publisher) -> int:
    """把账本里未镜像的 card.* 按原顺序补进审计频道，返回本轮镜像条数。

    单条失败即停（保序），不退出进程；下一轮从同一条重试。镜像 created_at 用
    原事件时间、内容确定，重发会得到同一 id，relay 按 duplicate 幂等吸收。
    """
    backlog = ledger.audit_backlog()
    if not backlog:
        return 0
    try:
        uuid = ensure_audit_channel(cfg, ledger, signers)
    except PublishError as exc:
        log("审计频道不可用，镜像留待下轮：%s" % exc)
        ledger.save()
        return 0
    sent = 0
    for idem, entry in backlog:
        template = audit_template(cfg, uuid, signers, idem, entry)
        try:
            result = publisher.publish(template, ROLE_BRIDGE)
        except PublishError as exc:
            log("审计镜像失败（%s），留待下轮：%s" % (idem, exc))
            ledger.save()
            break
        duplicate = "duplicate" in str(result.message or "").lower()
        if not result.accepted and not duplicate:
            log("审计镜像被拒（%s）：%s" % (idem, str(result.message)[:300]))
            ledger.save()
            break
        event_id = result.event_id or canonical_id(
            signers[ROLE_BRIDGE]["pubkey"], template["created_at"],
            template["kind"], template["tags"], template["content"])
        ledger.mark_mirrored(idem, event_id)
        ledger.save()
        sent += 1
    if sent:
        log("审计镜像：%d 条已进 %s" % (sent, audit_channel_name(cfg)))
    return sent


# --------------------------------------------------------------------------
# D10 审批：Buzz 反应 → card.approved（人签）→ 回写 hive
# --------------------------------------------------------------------------
def list_reactions(cfg: Config, secret: str, event_id: str) -> list:
    data = buzz_json(cfg, ["reactions", "get", "--event", event_id], secret)
    rows = data.get("reactions") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else []


def collect_approvals(cfg: Config, cards: dict, ledger: "Ledger", signers: dict,
                      fetch=None) -> tuple:
    """轮询每卡线程根的 emoji 反应：只认人钥公钥，别的签名者记拒绝、不动 hive。

    返回 ({tid: approval}, [(tid, pubkey, reason)])；审批一旦记账就不再重复识别。
    """
    human_pubkey = (signers.get(ROLE_HUMAN) or {}).get("pubkey") or ""
    secret = (signers.get(ROLE_BRIDGE) or {}).get("secret") or ""
    if not human_pubkey or not secret:
        return {}, []
    fetch = fetch or (lambda uuid, root: list_reactions(cfg, secret, root))
    approvals, rejected = {}, []
    for tid in sorted(cards):
        entry = ledger.card(tid)
        root = str(entry.get("root_id") or "")
        uuid = ledger.channel(tid)
        if not root or not uuid or ledger.approval(tid).get("pubkey"):
            continue
        try:
            rows = fetch(uuid, root)
        except PublishError as exc:
            log("读审批失败（%s）：%s" % (tid, exc))
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            emoji = str(row.get("emoji") or "")
            if emoji not in APPROVAL_MARKS:
                continue
            for pubkey in row.get("pubkeys") or []:
                if str(pubkey) != human_pubkey:
                    rejected.append((tid, str(pubkey), "approval_from_non_human"))
                    continue
                ledger.set_approval(tid, "reaction:%s" % emoji, cfg.human_id,
                                    human_pubkey, int(time.time()))
                approvals[tid] = ledger.approval(tid)
                log("收到审批 %s（%s，%s）" % (tid, cfg.human_id, emoji))
                break
            if tid in approvals:
                break
    return approvals, rejected


class WritebackError(Exception):
    pass


class HiveChatWriter:
    """把审批回写到 hive 卡的留言线程：`hive chat post --task …`。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def post(self, tid: str, approver: str, text: str) -> None:
        cmd = [self.cfg.python_bin, self.cfg.hive_py, "--dir", self.cfg.hive_dir,
               "chat", "post", "--task", tid, "--kind", "note",
               "--from", "human:%s" % approver, "--json", text]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=self.cfg.hive_timeout, env=self.cfg.hive_env())
        except (OSError, subprocess.SubprocessError) as exc:
            raise WritebackError("hive chat post 无法执行：%s" % exc)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise WritebackError("hive chat post rc=%d：%s"
                                 % (proc.returncode, redact(detail)[:300]))
        try:
            data = json.loads((proc.stdout or "").strip())
        except ValueError:
            raise WritebackError("hive chat post 输出不是 JSON：%s"
                                 % redact((proc.stdout or "").strip())[:200])
        if isinstance(data, dict) and data.get("ok") is False:
            raise WritebackError("hive chat post 拒绝：%s" % redact(str(data))[:300])


def approval_text(tid: str, entry: dict) -> str:
    commit = str(entry.get("commit") or "")
    checks = entry.get("checks") or []
    ok = sum(1 for c in checks if int(c.get("rc", 0)) == 0)
    lines = [
        "审批通过（Buzz 人工）%s：approver=%s（human）" % (tid, entry.get("approver") or "?"),
        "commit=%s" % (commit or "?"),
        "checks=%d/%d 全绿" % (ok, len(checks)),
    ]
    for c in checks[:8]:
        lines.append("- %s → rc=%s" % (c.get("cmd"), c.get("rc")))
    if entry.get("event_id"):
        lines.append("Buzz card.approved event_id=%s" % entry["event_id"])
    return "\n".join(lines)[:1800]


# --------------------------------------------------------------------------
# D11 认领：Buzz 频道里 agent 认领 → hive take → card.claimed（agent 签）
# --------------------------------------------------------------------------
def claim_request_tid(text) -> str:
    """从频道消息正文里取出认领的 tid；不是认领请求就返回空串。

    只认 `<CLAIM_PREFIX> <T-xxxx>` 这一种写法（大小写不敏感、允许前后空白），
    避免把频道里的闲聊误当认领。正文若是 JSON（agent 用结构化消息发），
    取其中的 `tid` 字段再校验同一口径。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            tid = str(payload.get("tid") or "").strip()
            action = str(payload.get("action") or payload.get("intent") or "").strip().lower()
            if TID_RE.match(tid) and action in (CLAIM_PREFIX, "take"):
                return tid
            return ""
    match = CLAIM_RE.match(raw)
    return match.group(1).upper() if match else ""


def list_messages(cfg: Config, secret: str, uuid: str, limit: int = 200) -> list:
    data = buzz_json(cfg, ["messages", "get", "--channel", uuid, "--limit", str(limit)], secret)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("events", "messages", "items"):
            rows = data.get(key)
            if isinstance(rows, list):
                return rows
    return []


def collect_claim_requests(cfg: Config, cards: dict, ledger: "Ledger", signers: dict,
                           fetch=None) -> tuple:
    """轮询频道消息，挑出 agent 钥签的认领请求。

    只认 `D6_AGENT_KEY` 对应公钥签的消息：别的钥发的认领一律记
    `claim_from_non_agent` 并拒绝，**不动 hive**（与 D10 审批同一套安全口径）。
    返回 ({tid: claim_entry}, [(tid, pubkey, reason)])。
    """
    agent_pubkey = (signers.get(ROLE_AGENT) or {}).get("pubkey") or ""
    secret = (signers.get(ROLE_BRIDGE) or {}).get("secret") or ""
    if not agent_pubkey or not secret:
        return {}, []
    fetch = fetch or (lambda uuid: list_messages(cfg, secret, uuid))
    claims, rejected = {}, []
    for tid in sorted(cards):
        uuid = ledger.channel(tid)
        if not uuid:
            continue
        known = ledger.claim(tid)
        if known.get("event_id"):
            continue  # 已经识别过（不管回写成功与否，不重复识别）
        try:
            rows = fetch(uuid)
        except PublishError as exc:
            log("读认领失败（%s）：%s" % (tid, exc))
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            wanted = claim_request_tid(row.get("content"))
            if not wanted or wanted != tid:
                continue
            author = str(row.get("pubkey") or "")
            if author != agent_pubkey:
                rejected.append((tid, author, "claim_from_non_agent"))
                continue
            occurred = int(row.get("created_at") or 0) or int(time.time())
            agent_name = agent_id_for_pubkey(cfg, author)
            if not agent_name:
                # 映射不上就不回写：拿错名字去 hive take 等于替别人领卡。
                rejected.append((tid, author, "claim_agent_unmapped"))
                continue
            ledger.set_claim(tid, str(row.get("id") or ""), agent_name, author, occurred)
            claims[tid] = ledger.claim(tid)
            log("收到认领 %s（agent 钥 %s → %s）" % (tid, author[:12], agent_name))
            break
    return claims, rejected


class ClaimWritebackError(Exception):
    """认领回写失败。`conflict=True` 表示卡已被别人领走/已关闭，不该重试。"""

    def __init__(self, message: str, conflict: bool = False):
        super().__init__(message)
        self.conflict = bool(conflict)


@dataclass
class TakeResult:
    ok: bool
    detail: str = ""
    conflict: bool = False


def _hive_error_text(raw: str) -> str:
    """从 hive CLI 的 stderr 里挑出「错误: …」那一行。

    hive.py 在 Python 3.14 上会先打一条 SyntaxWarning，混进错误详情里既干扰
    `card.blocked.detail` 也干扰冲突判定；只留真正的错误行。
    """
    text = str(raw or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith(("错误:", "error:", "错误："))]
    if errors:
        return errors[0]
    return "\n".join(lines)[-400:]


class HiveTakeWriter:
    """把频道里的认领回写 hive：`hive take <tid> --agent <agent>`。

    这是 bridge 唯一的写操作，且**只以 agent 自己的名义**领取——不代签、不改卡面
    之外的东西。抢不到（已被别人领走 / 已有结果）时抛 ClaimWritebackError 并
    带上冲突原因，调用方据此发 `card.blocked`。
    """

    #: hive 明确「这张卡不能给你」的文案特征（hive.py 的 HiveError）。只看
    #: **错误行**，不要把日志里的「store 领取失败」也算进来——那是集群故障，
    #: 属于可重试，误判成冲突会把一次网络抖动写成终态。
    CONFLICT_MARKERS = ("已被", "已经有结果", "已关闭", "领不了", "已搁置")

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def take(self, tid: str, agent: str) -> TakeResult:
        if not agent:
            raise ClaimWritebackError("认领事件里没有 agent 身份，无法回写 hive")
        cmd = [self.cfg.python_bin, self.cfg.hive_py, "--dir", self.cfg.hive_dir,
               "take", "--agent", agent, tid]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=self.cfg.status_timeout,
                                  env=self.cfg.hive_env())
        except (OSError, subprocess.SubprocessError) as exc:
            raise ClaimWritebackError("hive take 无法执行：%s" % exc)
        if proc.returncode == 0:
            return TakeResult(ok=True, detail="hive take 成功")
        raw = (proc.stderr or b"").decode("utf-8", "replace") or \
            (proc.stdout or b"").decode("utf-8", "replace")
        detail = _hive_error_text(raw)
        conflict = any(marker in detail for marker in self.CONFLICT_MARKERS)
        raise ClaimWritebackError("hive take %s：rc=%d %s"
                                  % ("冲突" if conflict else "失败", proc.returncode,
                                     redact(detail)[:300]),
                                  conflict=conflict)


def claim_text(tid: str, entry: dict) -> str:
    return ("认领回写（Buzz 频道）%s：agent=%s\n"
            "hive take 成功；Buzz 认领消息 event_id=%s"
            % (tid, entry.get("agent") or "?", str(entry.get("event_id") or "")[:16]))[:1800]


def claim_conflict_detail(tid: str, entry: dict, error) -> str:
    return ("%s 在频道里被认领，但 hive 认领失败：%s（认领者 %s）"
            % (tid, str(error)[:400], entry.get("agent") or "?"))[:1500]


def take_claims(cfg: Config, cards: dict, ledger: "Ledger", signers: dict,
                writer=None) -> bool:
    """把账本里待回写的认领逐条 `hive take`。

    返回 True = 本轮没有致命错误（成功的、冲突的都已记账）；
    False = hive 不可用（调用方按 relay 侧失败处理，下一轮重试）。
    冲突不返回 False：冲突是终态，记 `writeback=blocked` 并交给 plan() 发 card.blocked。
    """
    pending = ledger.pending_claims()
    if not pending:
        return True
    if writer is None:
        writer = HiveTakeWriter(cfg)
    fatal = True
    for tid, entry in pending:
        agent = str(entry.get("agent") or "")
        try:
            writer.take(tid, agent)
        except ClaimWritebackError as exc:
            if exc.conflict:
                ledger.mark_claim_writeback(tid, "blocked", str(exc))
                ledger.save()
                log("认领冲突（%s）：%s" % (tid, exc))
                continue
            ledger.mark_claim_writeback(tid, "failed", str(exc))
            ledger.save()
            log("认领回写失败（%s）：%s" % (tid, exc))
            fatal = False
            continue
        ledger.mark_claim_writeback(tid, "done")
        ledger.save()
        log("认领已回写 hive：%s（%s）" % (tid, agent or "?"))
    return fatal


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def verify_content(cfg: Config, template: dict) -> str:
    """用 D2 的 schema 做一次结构自检；返回错误串（空串=通过）。"""
    schema_path = os.path.join(cfg.repo_root, "contracts", "events.schema.json")
    if not os.path.isfile(schema_path):
        return ""
    try:
        # 复用 D2 校验器但不许它在 scripts/ 下落 __pycache__
        sys.dont_write_bytecode = True
        sys.path.insert(0, os.path.join(cfg.repo_root, "scripts"))
        import validate_contract as vc  # noqa: E402  复用 D2 的零依赖校验器
    except Exception as exc:  # pragma: no cover - 只在仓不完整时
        log("无法加载 contracts 校验器：%s" % exc)
        return ""
    try:
        with open(schema_path, encoding="utf-8") as fh:
            schema = json.load(fh)
        content = json.loads(template["content"])
        # 先按事件类型落到具体分支再校验：oneOf 的报错只有“命中 0 个分支”，
        # 定位不到字段；按 $defs.<event> 校验才能报出 actor.pubkey 这类具体路径。
        branch = CONTENT_BRANCH.get(str(content.get("event") or ""))
        if branch and branch in schema.get("$defs", {}):
            errors = vc.validate(content, schema["$defs"][branch], schema, "content")
        else:  # pragma: no cover - 未知事件类型才走 oneOf
            errors = vc.validate(content, schema["$defs"]["content"], schema, "content")
    except Exception as exc:  # pragma: no cover
        return "校验器异常：%s" % exc
    return "；".join(errors[:3])


def run_cycle(cfg: Config, signers: dict, publisher, ledger: "Ledger", args,
              hive_writer=None, take_writer=None) -> int:
    """跑一轮投影，并在退出时落一次计数器快照（`--stats-file`，T-0806）。"""
    try:
        return _run_cycle(cfg, signers, publisher, ledger, args,
                          hive_writer=hive_writer, take_writer=take_writer)
    finally:
        try:
            write_stats(getattr(args, "stats_file", "") or "")
        except OSError as exc:  # pragma: no cover - 磁盘满等
            log("计数器写盘失败（忽略）：%s" % exc)
        write_metrics(STATS, interval=getattr(args, "interval", 0) or 0)


def _run_cycle(cfg: Config, signers: dict, publisher, ledger: "Ledger", args,
               hive_writer=None, take_writer=None) -> int:
    """跑一轮投影（原 `--once` 的全部逻辑）。常驻模式按间隔反复调用它。"""
    STATS["cycles"] += 1
    cards = load_cards(cfg)
    leases = load_leases(cfg, cards)
    log("读到 %d 张卡、%d 条 lease" % (len(cards), len(leases)))
    worktree_root = _env("HIVE_WORKTREE_ROOT", "/home/skywalk/.hive/wt")

    if not args.dry_run:
        approvals, rejected = collect_approvals(cfg, cards, ledger, signers)
        for tid, pubkey, reason in rejected:
            log("拒绝审批 %s（%s）：%s" % (tid, pubkey[:12], reason))
        if approvals:
            ledger.save()

    # D11：先处理频道里的认领（回写 hive take），再按 hive 最新状态投影
    if not args.dry_run:
        claims, rejected_claims = collect_claim_requests(cfg, cards, ledger, signers)
        for tid, pubkey, reason in rejected_claims:
            log("拒绝认领 %s（%s）：%s" % (tid, pubkey[:12], reason))
        if claims:
            ledger.save()
        if claims and not take_claims(cfg, cards, ledger, signers, writer=take_writer):
            return EXIT_RELAY
        cards = load_cards(cfg)
        leases = load_leases(cfg, cards)

    planned, skipped = plan(
        cfg, cards, leases, ledger, signers,
        result_loader=lambda tid: load_result(cfg, tid),
        worktree_root=worktree_root,
    )
    STATS["events_planned"] += len(planned)

    # D9：先把频道准备好（created 建私有频道 + 人成员；claimed 补 agent 成员）
    if not args.dry_run:
        prepared = []
        for item in planned:
            try:
                if item.event == "card.created":
                    uuid = ensure_channel(cfg, ledger, item.tid, signers)
                    if uuid:
                        item.template["tags"][0] = ["h", uuid]
                        item.event_id = canonical_id(
                            signers[item.signer_role]["pubkey"], item.created_at,
                            item.template["kind"], item.template["tags"], item.template["content"])
                    ledger.save()
                elif item.event == "card.claimed":
                    uuid = ledger.channel(item.tid)
                    if uuid:
                        seed_members(cfg, ledger, item.tid, uuid, signers, (ROLE_AGENT,))
                        ledger.save()
                if item.template["tags"][0][1] == PLACEHOLDER_CHANNEL:
                    skipped.append((item.tid, "channel_unknown（线程根频道未映射）"))
                    log("跳过 %s：找不到线程根频道" % item.tid)
                    continue
                prepared.append(item)
            except PublishError as exc:
                log("频道准备失败（%s）：%s" % (item.tid, exc))
                ledger.save()
                return EXIT_RELAY
        planned[:] = prepared

    contract_errors = 0
    for item in list(planned):
        error = verify_content(cfg, item.template)
        if error:
            contract_errors += 1
            STATS["contract_violations"] += 1
            planned.remove(item)
            skipped.append((item.tid, "contract_violation：%s" % error))
            log("跳过 %s（契约不合法）：%s" % (item.idem, error))

    if args.dry_run:
        for item in planned:
            print(json.dumps({
                "tid": item.tid,
                "event": item.event,
                "kind": item.template["kind"],
                "idem": item.idem,
                "event_id": item.event_id,
                "created_at": item.created_at,
                "tags": item.template["tags"],
                "content": json.loads(item.template["content"]),
            }, ensure_ascii=False))
        for tid, reason in skipped:
            log("skip %s：%s" % (tid, reason))
        STATS["skipped"] += len(skipped)
        log("dry-run：%d 条待发事件，%d 条跳过" % (len(planned), len(skipped)))
        return EXIT_CONTRACT if (args.strict and contract_errors) else EXIT_OK

    published = duplicates = 0
    for item in planned:
        publish_started = time.monotonic()
        try:
            result = publisher.publish(item.template, item.signer_role)
        except RelayUnreachable as exc:
            log("发布失败（relay）：%s" % exc)
            ledger.mark_failed(item.tid, item.event, item.revision, item.idem, str(exc))
            ledger.save()
            return EXIT_RELAY
        except PublishError as exc:
            log("发布失败（%s）：%s" % (item.idem, exc))
            ledger.mark_failed(item.tid, item.event, item.revision, item.idem, str(exc))
            ledger.save()
            return EXIT_RELAY
        publish_ms = int(round((time.monotonic() - publish_started) * 1000))
        is_duplicate = "duplicate" in result.message.lower()
        if result.accepted or is_duplicate:
            ledger.mark_published(item.tid, item.event, item.revision, item.idem,
                                  result.event_id or item.event_id, item.created_at,
                                  item.template)
            if item.event == "card.approved":
                content = json.loads(item.template["content"])
                ledger.mark_approved(item.tid, result.event_id or item.event_id,
                                     content["card"]["commit"], content["card"]["checks"])
            if item.claim_conflict:
                ledger.mark_claim_blocked(item.tid, result.event_id or item.event_id)
            published += 1
            duplicates += 1 if is_duplicate else 0
            if result.event_id and result.event_id != item.event_id:
                log("注意：relay 回了不同 event_id（本地算出 %s，relay 说 %s）——"
                    "说明 CLI 改动了模板" % (item.event_id[:16], result.event_id[:16]))
            log("已发 %s → %s%s" % (item.idem, (result.event_id or item.event_id)[:16],
                                   "（duplicate，幂等）" if is_duplicate else ""))
            log_event(tid=item.tid, event=item.event, kind="publish",
                      outcome="duplicate" if is_duplicate else "accepted",
                      duration_ms=publish_ms)
        else:
            log("relay 拒收 %s：%s" % (item.idem, result.message[:300]))
            ledger.mark_failed(item.tid, item.event, item.revision, item.idem, result.message)
            ledger.save()
            return EXIT_RELAY
    ledger.save()

    # D13：本轮新发 + 历史欠账，按原顺序镜像到 hive-audit（失败不阻塞投影）
    mirror_audit(cfg, ledger, signers, publisher)

    # T-0760：提案 → #tasks 摘要广播（只发 proposed/accepted；不阻塞卡片投影）
    try:
        project_proposals(cfg, publisher, ledger, args)
    except PublishError as exc:
        log("提案广播失败（留待下轮）：%s" % exc)

    # D10：审批落 Buzz 后回写 hive 留言线程（幂等：只处理 writeback=pending/failed）
    pending = ledger.pending_writebacks()
    if pending:
        writer = hive_writer
        if writer is None and os.path.isfile(cfg.hive_py):
            writer = HiveChatWriter(cfg)
        for tid, entry in pending:
            if writer is None:
                log("审批回写跳过 %s：hive.py 不可用，留待下轮" % tid)
                continue
            try:
                writer.post(tid, str(entry.get("approver") or cfg.human_id),
                            approval_text(tid, entry))
            except WritebackError as exc:
                log("审批回写失败（%s）：%s" % (tid, exc))
                ledger.mark_writeback(tid, "failed")
                ledger.save()
                return EXIT_RELAY
            ledger.mark_writeback(tid, "done")
            log("审批已回写 hive：%s（%s）" % (tid, entry.get("event_id", "")[:16]))
    ledger.save()

    STATS["events_published"] += published
    STATS["duplicates"] += duplicates
    STATS["skipped"] += len(skipped)
    for tid, reason in skipped:
        log("skip %s：%s" % (tid, reason))
    log("完成：待发 %d，成功 %d（其中 duplicate %d），跳过 %d"
        % (published + 0, published, duplicates, len(skipped)))
    log_event(event="bridge.cycle", kind="cycle", outcome="ok",
              published=published, duplicates=duplicates, skipped=len(skipped),
              contract_violations=STATS["contract_violations"])
    if args.strict and contract_errors:
        return EXIT_CONTRACT
    return EXIT_OK


def project_proposals(cfg: Config, publisher, ledger: "Ledger", args) -> int:
    """T-0760：把提案状态投影到 #tasks（只发 proposed/accepted 两条摘要）。

    返回本轮发出的条数；没配 `HIVE_PROPOSALS_FILE` / `BUZZ_TASKS_CHANNEL` 时静默跳过。
    """
    path = _env("HIVE_PROPOSALS_FILE", "")
    channel = _env("BUZZ_TASKS_CHANNEL", "")
    if not path or not channel or not os.path.isfile(path):
        return 0
    import proposal_feed
    rows = proposal_feed.load_proposals(path)
    sent = ledger.data.setdefault("proposals", {}).setdefault("sent", {})
    events, sent = proposal_feed.pending(rows, sent, channel)
    ledger.data["proposals"]["sent"] = sent
    if not events:
        return 0
    if args.dry_run:
        for event in events:
            print(json.dumps({k: v for k, v in event.items() if k != "idem"}, ensure_ascii=False))
        ledger.save()
        return len(events)
    published = 0
    for event in events:
        template = {k: event[k] for k in ("kind", "tags", "created_at", "content")}
        result = publisher.publish(template, ROLE_BRIDGE)
        if not (result.accepted or "duplicate" in result.message.lower()):
            log("提案广播被拒（%s）：%s" % (event["idem"], result.message[:200]))
            continue
        ledger.data["proposals"]["sent"] = proposal_feed.mark_sent(
            ledger.data["proposals"]["sent"], event["idem"], result.event_id)
        published += 1
    ledger.save()
    log("提案广播：待发 %d，发出 %d" % (len(events), published))
    return published


def watch_forever(cfg: Config, signers: dict, publisher, ledger: "Ledger", args,
                  hive_writer=None, take_writer=None) -> int:
    """常驻守护：按间隔反复跑 run_cycle，单轮失败不退出。

    - 每轮重新读卡/租约（`run_cycle` 内部做），账本按 idem 去重 → 只投影变化的卡；
    - relay/hive 抖动只影响本轮，记日志后下一轮继续（进程级崩溃交给 systemd
      `Restart=always` / cron `@reboot`）；
    - SIGINT/SIGTERM/SIGHUP 置停止标记，当前轮跑完再退，退出码 0。
    """
    stop = {"flag": False, "reason": ""}
    previous = {}

    def _handle(signum, _frame):
        stop["flag"] = True
        stop["reason"] = "signal %s" % signum

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle)
        except (ValueError, OSError):  # 非主线程/平台不支持
            pass

    interval = max(0, int(getattr(args, "interval", 30) or 0))
    max_cycles = max(0, int(getattr(args, "max_cycles", 0) or 0))
    cycle = 0
    try:
        while not stop["flag"]:
            cycle += 1
            started = time.time()
            try:
                code = run_cycle(cfg, signers, publisher, ledger, args,
                                 hive_writer=hive_writer, take_writer=take_writer)
            except Exception as exc:  # 守护进程不允许被单轮异常打死
                code = EXIT_RELAY
                log("第 %d 轮异常（已捕获，继续常驻）：%s: %s"
                    % (cycle, type(exc).__name__, redact(str(exc))[:300]))
                try:
                    ledger.save()
                except OSError as save_exc:
                    log("账本保存失败（忽略）：%s" % save_exc)
            log("第 %d 轮结束：exit=%d，用时 %.1fs；下一轮 %ds 后"
                % (cycle, code, time.time() - started, interval))
            if max_cycles and cycle >= max_cycles:
                break
            if stop["flag"]:
                break
            if interval:
                time.sleep(interval)
    finally:
        for sig, handler in previous.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    log("bridge 常驻退出（%s），共 %d 轮" % (stop["reason"] or "max-cycles", cycle))
    return EXIT_OK


def run(argv=None, hive_writer=None, take_writer=None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive_buzz_bridge",
        description="hive 卡片 ↔ Buzz 频道双向同步（契约 v0）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印将发的事件，不发布")
    parser.add_argument("--once", action="store_true", help="跑一轮就退出（默认行为）")
    parser.add_argument("--watch", action="store_true",
                        help="常驻守护：按 --interval 循环投影（D12）")
    parser.add_argument("--interval", type=int,
                        default=int(_env("BRIDGE_INTERVAL", "30") or 30),
                        help="常驻模式下一轮的间隔秒数（默认 30，0=不停顿）")
    parser.add_argument("--max-cycles", dest="max_cycles", type=int, default=0,
                        help="常驻模式最多跑几轮（0=无限，测试用）")
    parser.add_argument("--strict", action="store_true", help="契约校验失败则以 exit 4 退出")
    parser.add_argument("--stats-file", default="",
                        help="把本轮计数器（契约违规/已发/跳过）原子写到这个文件（T-0806 观测钩子）")
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args(argv)
    reset_stats()

    try:
        cfg = Config.from_env(dry_run=args.dry_run)
    except ValueError as exc:
        log("配置错误：%s" % exc)
        return EXIT_CONFIG

    try:
        signers = load_signers(cfg, dry_run=args.dry_run)
    except ValueError as exc:
        log("配置错误：%s" % exc)
        return EXIT_CONFIG

    publisher = (NullPublisher(signers[ROLE_BRIDGE]["pubkey"], signers)
                 if args.dry_run else BuzzCliPublisher(cfg, signers))
    log("bridge %s 启动：project=%s relay=%s signers=%s%s" % (
        VERSION, cfg.project, cfg.relay_url,
        ",".join("%s:%s" % (role, signers[role]["pubkey"][:12]) for role in ROLES),
        "（dry-run）" if args.dry_run else ""))

    try:
        ledger = Ledger(cfg.ledger_path)
    except ValueError as exc:
        log(str(exc))
        return EXIT_CONFIG

    if args.watch:
        log("常驻模式：interval=%ss，max_cycles=%s"
            % (args.interval, args.max_cycles or "∞"))
        return watch_forever(cfg, signers, publisher, ledger, args,
                             hive_writer=hive_writer, take_writer=take_writer)
    return run_cycle(cfg, signers, publisher, ledger, args,
                     hive_writer=hive_writer, take_writer=take_writer)


def main():
    sys.exit(run())


if __name__ == "__main__":
    main()
