#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hiveteam 证据包 Evidence Bundle v1：导出 / 现取 / 离线校验。

契约：contracts/evidence-bundle.schema.json
说明：docs/证据包-v1.md

纯标准库、默认离线（只有 `fetch` 会发起 GET /api/card/<tid>）。
签名事件验签复用仓库既有 `comms.keys`（BIP340）与 `comms.events`（Nostr 事件 id 重算）。

用法：
  python scripts/evidence_bundle.py export --input card.json [--tid T-0001]
         [--instance NAME] [--base-url URL] [--events-file events.json]
         [--out bundle.json] [--now ISO]
  python scripts/evidence_bundle.py fetch --base-url https://hiveteam.example --tid T-0001
         [--instance NAME] [--events-file events.json] [--out bundle.json] [--now ISO]
  python scripts/evidence_bundle.py verify bundle.json [--pubkey HEX] [--json]
  python scripts/evidence_bundle.py verify --bundle bundle.json [--pubkey HEX] [--json]

`--pubkey <hex>`：钉住期望的签名者/实例公钥（64 位 hex x-only）。
  * 证据包含签名事件时：额外要求每条事件 `pubkey` 与钉住公钥一致，且事件 id 重算 + BIP340 验签通过；
    公钥不符 → 退出码 2（pubkey_ok=false）；
  * 证据包没有签名事件时：只输出「仅快照哈希，无签名事件」；此时已钉公钥也无法验证来源 → 退出码 2。

退出码约定（verify）：
  0 = 通过（schema/必需字段合法 + 快照与整包哈希匹配 + 若有签名事件则全部验签通过且公钥匹配钉住值）
  2 = 哈希不匹配 / 签名事件验签失败 / 事件公钥与钉住公钥不匹配 / 钉了公钥但无签名事件
  3 = 契约/schema 不合法（未知 schema 或未知 major、缺必需字段、类型不对、含禁止内容、--pubkey 格式不对）
export / fetch：
  0 = 成功；1 = IO / 网络 / HTTP 非 200 等运行错误；3 = 输入不合契约或含禁止内容（拒绝写入）
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHEMA_ID = "hiveteam.evidence-bundle/v1"
SCHEMA_MAJOR = 1
CANONICALIZATION = "hiveteam.canonical-json/v1"
HASH_ALGORITHM = "sha256"

REQUIRED_TOP = (
    "schema", "generated_at", "source", "card", "timeline", "verify",
    "delivery", "hashes",
)
REQUIRED_SOURCE = (
    "instance", "base_url", "endpoint", "fetched_at",
    "data_generated_at", "data_time_source",
)
REQUIRED_DELIVERY = (
    "state", "result", "result_summary", "commit", "verify", "finished_at",
)
REQUIRED_HASHES = (
    "algorithm", "canonicalization", "snapshot_sha256", "bundle_sha256",
)
REQUIRED_TIMELINE_ITEM = ("step", "at", "actor", "missing", "note")
TIMELINE_STEPS = ("created", "claimed", "submitted", "finished")
EVENT_FIELDS = ("id", "pubkey", "created_at", "kind", "tags", "content", "sig")

# 与 scripts/public_projection.py 的 DEFAULT_INTERNAL_NAMES 保持一致：
# 这些是内部机器/账号名，不允许出现在对外证据包里（出现即拒绝，不静默改写）。
FORBIDDEN_INTERNAL_NAMES = (
    "skywalk", "doubao-win", "doubao-win10", "scnet-win", "workbuddy",
    "fb98-dsh", "fb88-dsh", "mac-trae", "trae-win",
)

_FORBIDDEN_VALUE_PATTERNS = (
    (re.compile(r"\b[A-Za-z]:\\"), "本地绝对路径（Windows）"),
    (re.compile(r"(?<![\w.-])/(?:home|Users|root)/"), "本地绝对路径（主目录）"),
    (re.compile(r"\bssh://"), "ssh 目标"),
    (re.compile(r"\bnsec1[0-9a-z]{20,}\b", re.I), "Nostr 私钥"),
    (re.compile(r"\b(?:hv|hk)_[A-Za-z0-9_-]{12,}\b"), "明文令牌"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer 凭据"),
    (re.compile(r"(?i)\b(?:password|passwd|secret|token)\s*[=:]\s*\S+"), "明文凭据"),
)

_FORBIDDEN_KEY_RE = re.compile(
    r"(?:^|_)(?:secret|passwd|password|token|nsec|private_key|keyfile)(?:$|_)",
    re.I,
)

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
_SCHEMA_RE = re.compile(r"^hiveteam\.evidence-bundle/v(\d+)$")


class ContractError(ValueError):
    """输入/输出不合证据包契约（对应退出码 3）。"""


def canonical_json(value) -> str:
    """规范化 JSON：对象键名升序、数组保序、无多余空白、UTF-8。

    与 web/proof.html 的 canonical() 口径一致（ASCII 键下按字典序等价）。
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_bundle_hash(bundle: dict) -> str:
    """整包哈希：把 hashes.bundle_sha256 置空串后的规范化 JSON 取 SHA-256。"""
    b = copy.deepcopy(bundle)
    h = b.get("hashes")
    if isinstance(h, dict):
        h["bundle_sha256"] = ""
    return sha256_hex(canonical_json(b))


def find_forbidden(value, path: str = "") -> list[str]:
    """递归扫描禁止内容（本地绝对路径 / 内部账号名 / 令牌与凭据）。"""
    hits: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            k = str(key)
            here = f"{path}.{k}" if path else k
            if _FORBIDDEN_KEY_RE.search(k):
                hits.append(f"{here}：禁止的字段名（凭据/密钥类）")
            hits.extend(find_forbidden(item, here))
        return hits
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            hits.extend(find_forbidden(item, f"{path}[{i}]"))
        return hits
    if isinstance(value, str):
        for pat, why in _FORBIDDEN_VALUE_PATTERNS:
            if pat.search(value):
                hits.append(f"{path or '<root>'}：含{why}")
                break
        for name in FORBIDDEN_INTERNAL_NAMES:
            if re.search(r"(?<![\w.-])%s(?![\w.-])" % re.escape(name), value):
                hits.append(f"{path or '<root>'}：含内部账号/机器名")
                break
    return hits


def _iso_now(now: str = "") -> str:
    if now:
        return str(now)
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _infer_instance(base_url: str) -> str:
    try:
        netloc = urllib.parse.urlparse(str(base_url or "")).netloc
    except ValueError:
        netloc = ""
    return netloc


def _verify_list(card: dict) -> list[dict]:
    """与验卡页 verifyList 同口径：数组 / 单条对象 / evidence_summary.verify。"""
    v = card.get("verify")
    items = []
    if isinstance(v, list):
        items = v
    elif isinstance(v, dict) and ("cmd" in v or "code" in v):
        items = [v]
    else:
        ev = card.get("evidence_summary") if isinstance(card.get("evidence_summary"), dict) else {}
        evv = ev.get("verify")
        if isinstance(evv, list):
            items = evv
    out: list[dict] = []
    for item in items:
        if isinstance(item, str):
            out.append({"cmd": item, "code": None})
        elif isinstance(item, dict):
            cmd = str(item.get("cmd") or "")
            code = item.get("code")
            if code is not None:
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = None
            out.append({"cmd": cmd, "code": code})
    return out


def derive_timeline(card: dict) -> list[dict]:
    """从公开快照派生四段事件线；缺段如实标 missing，不补造时间/人物。"""
    scope = card.get("timeline_scope") if isinstance(card.get("timeline_scope"), dict) else {}
    rows: list[dict] = []

    created = str(card.get("created") or "").strip()
    if created:
        rows.append({"step": "created", "at": created, "actor": "", "missing": False, "note": ""})
    else:
        note = "该卡无此段记录"
        if scope.get("created") == "not_in_snapshot":
            note += "（公开快照未含创建时间）"
        rows.append({"step": "created", "at": "", "actor": "", "missing": True, "note": note})

    claim_agent = str(card.get("claim_agent") or "").strip()
    claimed_at = str(card.get("claimed_at") or "").strip()
    if not claim_agent:
        note = "该卡无此段记录"
        if scope.get("claimed") == "not_in_snapshot":
            note += "（公开快照未含认领段）"
        rows.append({"step": "claimed", "at": "", "actor": "", "missing": True, "note": note})
    elif claimed_at:
        rows.append({"step": "claimed", "at": claimed_at, "actor": claim_agent,
                     "missing": False, "note": ""})
    else:
        rows.append({"step": "claimed", "at": "", "actor": claim_agent,
                     "missing": False, "note": "接口未给领取时刻"})

    commit = str(card.get("commit") or "").strip()
    has_submit = bool(card.get("result") or card.get("result_summary") or commit)
    if has_submit:
        note = ("commit " + commit) if commit else "有结果记录（无 commit）"
        rows.append({"step": "submitted", "at": "", "actor": str(card.get("result_agent") or ""),
                     "missing": False, "note": note})
    else:
        rows.append({"step": "submitted", "at": "", "actor": "", "missing": True,
                     "note": "该卡无此段记录"})

    finished = str(card.get("finished_at") or "").strip()
    rows.append({"step": "finished", "at": finished,
                 "actor": str(card.get("result_agent") or "") if finished else "",
                 "missing": not bool(finished), "note": "" if finished else "该卡无此段记录"})
    return rows


def build_delivery(card: dict) -> dict:
    return {
        "state": str(card.get("state") or ""),
        "result": str(card.get("result") or ""),
        "result_summary": str(card.get("result_summary") or ""),
        "commit": str(card.get("commit") or ""),
        "verify": _verify_list(card),
        "finished_at": str(card.get("finished_at") or ""),
    }


def _check_events_shape(events) -> list[str]:
    if not isinstance(events, list):
        return ["events 必须是数组"]
    errs: list[str] = []
    for i, ev in enumerate(events):
        errs.extend(_event_shape_errors(ev, i))
    return errs


def _event_shape_errors(ev, i: int) -> list[str]:
    if not isinstance(ev, dict):
        return [f"events[{i}] 不是 JSON 对象"]
    errs: list[str] = []
    for k in EVENT_FIELDS:
        if k not in ev:
            errs.append(f"events[{i}] 缺字段 {k}（不补造）")
    if "id" in ev and not (isinstance(ev["id"], str) and _HEX64_RE.match(ev["id"])):
        errs.append(f"events[{i}].id 必须是 64 位小写 hex")
    if "pubkey" in ev and not (isinstance(ev["pubkey"], str) and _HEX64_RE.match(ev["pubkey"])):
        errs.append(f"events[{i}].pubkey 必须是 64 位小写 hex")
    if "created_at" in ev and (
            isinstance(ev["created_at"], bool) or not isinstance(ev["created_at"], int)
            or ev["created_at"] < 1):
        errs.append(f"events[{i}].created_at 必须是正整数")
    if "kind" in ev and (
            isinstance(ev["kind"], bool) or not isinstance(ev["kind"], int) or ev["kind"] < 0):
        errs.append(f"events[{i}].kind 必须是非负整数")
    if "tags" in ev:
        tags = ev["tags"]
        if not isinstance(tags, list) or any(
                not isinstance(t, list) or any(not isinstance(x, str) for x in t) for t in tags):
            errs.append(f"events[{i}].tags 必须是字符串数组的数组")
    if "content" in ev and not isinstance(ev["content"], str):
        errs.append(f"events[{i}].content 必须是字符串")
    if "sig" in ev and not (isinstance(ev["sig"], str) and _HEX128_RE.match(ev["sig"])):
        errs.append(f"events[{i}].sig 必须是 128 位小写 hex")
    extra = sorted(set(ev) - set(EVENT_FIELDS))
    if extra:
        errs.append(f"events[{i}] 含未知字段：{','.join(extra)}")
    return errs


def build_bundle(raw_card, *, instance: str = "", base_url: str = "",
                 events=None, now: str = "", tid: str = "") -> dict:
    """把 /api/card/<tid> 的 JSON 对象包成证据包（不改写 card 原快照）。"""
    if not isinstance(raw_card, dict):
        raise ContractError("卡片快照必须是 JSON 对象")
    card = copy.deepcopy(raw_card)
    card_id = str(card.get("id") or "").strip()
    tid = str(tid or card_id).strip()
    if not card_id:
        raise ContractError("卡片快照缺少 id：拒绝补造缺失字段")
    if tid and tid != card_id:
        raise ContractError(f"--tid {tid} 与快照 id {card_id} 不一致：拒绝改写快照")
    if events is not None:
        errs = _check_events_shape(events)
        if errs:
            raise ContractError("events 不合契约：" + "；".join(errs[:5]))

    ts = _iso_now(now)
    updated_at = str(card.get("updated_at") or "").strip()
    source = {
        "instance": str(instance or _infer_instance(base_url) or ""),
        "base_url": str(base_url or ""),
        "endpoint": f"/api/card/{card_id}",
        "fetched_at": ts,
        "data_generated_at": updated_at or None,
        "data_time_source": "api-card.updated_at" if updated_at else "unknown",
    }
    bundle: dict = {
        "schema": SCHEMA_ID,
        "generated_at": ts,
        "source": source,
        "card": card,
        "timeline": derive_timeline(card),
        "verify": _verify_list(card),
        "delivery": build_delivery(card),
    }
    if events is not None:
        bundle["events"] = copy.deepcopy(events)
    bundle["hashes"] = {
        "algorithm": HASH_ALGORITHM,
        "canonicalization": CANONICALIZATION,
        "snapshot_sha256": sha256_hex(canonical_json(card)),
        "bundle_sha256": "",
    }
    bundle["hashes"]["bundle_sha256"] = compute_bundle_hash(bundle)

    leaks = find_forbidden(bundle)
    if leaks:
        raise ContractError("证据包含禁止内容，拒绝写入：" + "；".join(leaks[:5]))
    return bundle


def load_events_file(path: str):
    """读取签名事件文件：JSON 数组或 {"events": [...]}。"""
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ContractError(f"events 文件不是合法 JSON：{exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        data = data["events"]
    if not isinstance(data, list):
        raise ContractError("events 文件必须是事件数组或 {\"events\": [...]}")
    errs = _check_events_shape(data)
    if errs:
        raise ContractError("events 不合契约：" + "；".join(errs[:5]))
    return data


def _read_input(path: str = "") -> object:
    if path:
        text = Path(path).read_text(encoding="utf-8")
    else:
        if sys.stdin is None or getattr(sys.stdin, "isatty", lambda: False)():
            raise EOFError("没有 --input：请用管道把 /api/card/<tid> 的 JSON 喂给 stdin")
        text = sys.stdin.read()
    return json.loads(text)


def fetch_card(base_url: str, tid: str, timeout: float = 15.0) -> dict:
    """现取 {base_url}/api/card/<tid>：不登录、不带凭据、不缓存、非 200 明确失败。"""
    base = str(base_url or "").strip()
    if not base:
        raise ValueError("--base-url 不能为空")
    tid = str(tid or "").strip()
    if not tid:
        raise ValueError("--tid 不能为空")
    url = base.rstrip("/") + "/api/card/" + urllib.parse.quote(tid, safe="")
    headers = {
        "Accept": "application/json",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "User-Agent": "hiveteam-evidence-bundle/1 (offline-verifiable export)",
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"GET {url} 返回 HTTP {exc.code}（{exc.reason}）：非 200 明确失败") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GET {url} 失败：{exc.reason}") from exc
    if status != 200:
        raise RuntimeError(f"GET {url} 返回 HTTP {status}：非 200 明确失败")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"GET {url} 返回的不是合法 UTF-8 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"GET {url} 返回的不是 JSON 对象")
    return data


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------

def verify_signed_event(ev: dict) -> tuple[bool, str]:
    """重算 Nostr 事件 id + BIP340 验签（复用 comms.keys / comms.events）。"""
    try:
        from comms import events as comms_events
        from comms import keys as comms_keys
    except Exception as exc:  # pragma: no cover - 仓库缺失时才触发
        return False, f"无法加载 comms（{exc}）"
    try:
        recomputed = comms_events.compute_id(ev)
    except Exception:
        return False, "事件 id 无法重算"
    if ev.get("id") != recomputed:
        return False, "事件 id 重算不一致"
    try:
        ok = comms_keys.bip340_verify(ev["pubkey"], bytes.fromhex(recomputed), ev["sig"])
    except Exception:
        return False, "BIP340 验签异常"
    return (True, "") if ok else (False, "BIP340 验签失败")


def verify_bundle(bundle, *, label: str = "<bundle>", pubkey: str = "") -> dict:
    """离线校验证据包；返回结构化结果（含 exit_code：0/2/3）。不打印、不写文件。

    `pubkey` 非空时钉住期望的事件公钥：有签名事件时要求每条事件 pubkey 一致且验签通过；
    没有签名事件时如实报「仅快照哈希，无签名事件」并判不通过（无法归因来源）。
    """
    pinned = str(pubkey or "").strip().lower()
    res: dict = {
        "bundle": label,
        "schema": "",
        "schema_ok": False,
        "schema_error": "",
        "required_ok": False,
        "forbidden_ok": False,
        "snapshot_hash_ok": False,
        "bundle_hash_ok": False,
        "hash_ok": False,
        "pinned_pubkey": pinned,
        "pubkey_ok": None,
        "events_present": False,
        "events_total": 0,
        "events_verified": 0,
        "events_failed": 0,
        "events_detail": [],
        "boundary": "",
        "errors": [],
        "ok": False,
        "exit_code": 3,
    }
    if not isinstance(bundle, dict):
        res["schema_error"] = "顶层必须是 JSON 对象"
        res["errors"].append(res["schema_error"])
        res["boundary"] = "契约不合法，未做任何哈希或验签。"
        return res

    schema = bundle.get("schema")
    res["schema"] = schema if isinstance(schema, str) else str(schema or "")
    if not isinstance(schema, str) or not schema.strip():
        res["schema_error"] = "缺少 schema 字段"
        res["errors"].append(res["schema_error"])
        res["boundary"] = "契约不合法，未做任何哈希或验签。"
        return res
    m = _SCHEMA_RE.match(schema)
    if not m:
        res["schema_error"] = f"未知 schema：{schema}（期望 {SCHEMA_ID}）"
        res["errors"].append(res["schema_error"])
        res["boundary"] = "契约不合法，未做任何哈希或验签。"
        return res
    if int(m.group(1)) != SCHEMA_MAJOR:
        res["schema_error"] = f"拒绝未知 major 版本：{schema}（本工具只认 v{SCHEMA_MAJOR}）"
        res["errors"].append(res["schema_error"])
        res["boundary"] = "契约不合法，未做任何哈希或验签。"
        return res
    res["schema_ok"] = True

    if pinned and not _HEX64_RE.match(pinned):
        res["errors"].append("--pubkey 必须是 64 位 hex 公钥（x-only）")
        res["boundary"] = "契约不合法（钉住公钥格式不对），未做任何哈希或验签。"
        return res

    errs: list[str] = []
    missing = [k for k in REQUIRED_TOP if k not in bundle]
    if missing:
        errs.append("缺少必需字段：" + ", ".join(missing) + "（不补造）")
    for name, req, typ in (("source", REQUIRED_SOURCE, dict),
                           ("delivery", REQUIRED_DELIVERY, dict),
                           ("hashes", REQUIRED_HASHES, dict)):
        val = bundle.get(name)
        if name in bundle:
            if not isinstance(val, typ):
                errs.append(f"{name} 必须是 JSON 对象")
            else:
                sub = [k for k in req if k not in val]
                if sub:
                    errs.append(f"{name} 缺少必需字段：{', '.join(sub)}（不补造）")
    card = bundle.get("card")
    if "card" in bundle and not isinstance(card, dict):
        errs.append("card 必须是 JSON 对象（公开快照）")
    elif isinstance(card, dict) and "id" not in card:
        errs.append("card 缺少 id（不补造）")
    if "timeline" in bundle:
        tl = bundle["timeline"]
        if not isinstance(tl, list):
            errs.append("timeline 必须是数组")
        else:
            if [r.get("step") for r in tl if isinstance(r, dict)] != list(TIMELINE_STEPS):
                errs.append("timeline 必须按 created/claimed/submitted/finished 四段给出")
            for i, row in enumerate(tl):
                if not isinstance(row, dict):
                    errs.append(f"timeline[{i}] 不是对象")
                    continue
                miss = [k for k in REQUIRED_TIMELINE_ITEM if k not in row]
                if miss:
                    errs.append(f"timeline[{i}] 缺字段 {', '.join(miss)}（不补造）")
    if "verify" in bundle:
        vv = bundle["verify"]
        if not isinstance(vv, list):
            errs.append("verify 必须是数组")
        else:
            for i, item in enumerate(vv):
                if not isinstance(item, dict) or "cmd" not in item or "code" not in item:
                    errs.append(f"verify[{i}] 必须含 cmd 与 code（空值如实保留）")
    if "hashes" in bundle and isinstance(bundle.get("hashes"), dict):
        h = bundle["hashes"]
        if h.get("algorithm") != HASH_ALGORITHM:
            errs.append("hashes.algorithm 必须是 sha256")
        if h.get("canonicalization") != CANONICALIZATION:
            errs.append(f"hashes.canonicalization 必须是 {CANONICALIZATION}")
        for k in ("snapshot_sha256", "bundle_sha256"):
            if k in h and not (isinstance(h[k], str) and _HEX64_RE.match(h[k])):
                errs.append(f"hashes.{k} 必须是 64 位小写 hex")
    if "events" in bundle:
        ev = bundle["events"]
        if not isinstance(ev, list):
            errs.append("events 必须是数组")
        else:
            for i, item in enumerate(ev):
                errs.extend(_event_shape_errors(item, i))
    if errs:
        res["errors"].extend(errs)
        res["boundary"] = "契约不合法，未做任何哈希或验签。"
        return res
    res["required_ok"] = True

    leaks = find_forbidden(bundle)
    if leaks:
        res["errors"].append("含禁止内容：" + "；".join(leaks[:5]))
        res["boundary"] = "证据包含禁止内容，拒绝验为通过。"
        return res
    res["forbidden_ok"] = True

    # 哈希：快照哈希（与验卡页同口径）与整包哈希分开报
    res["snapshot_hash_ok"] = (
        sha256_hex(canonical_json(bundle["card"])) == bundle["hashes"]["snapshot_sha256"]
    )
    res["bundle_hash_ok"] = compute_bundle_hash(bundle) == bundle["hashes"]["bundle_sha256"]
    res["hash_ok"] = bool(res["snapshot_hash_ok"] and res["bundle_hash_ok"])

    # 签名事件（若有）
    events = bundle.get("events")
    if isinstance(events, list) and len(events) > 0:
        res["events_present"] = True
        res["events_total"] = len(events)
        for i, ev in enumerate(events):
            ok, reason = verify_signed_event(ev)
            if ok:
                res["events_verified"] += 1
            else:
                res["events_failed"] += 1
            res["events_detail"].append({
                "index": i, "id": str(ev.get("id") or ""), "verified": bool(ok),
                "reason": reason,
            })
    else:
        res["events_present"] = False

    # 钉住公钥：有签名事件时要求每条事件 pubkey 与钉住公钥一致；
    # 没有签名事件时无法归因来源（pubkey_ok=False，不通过）。
    if pinned:
        if not res["events_present"]:
            res["pubkey_ok"] = False
            res["errors"].append(
                "已钉公钥（--pubkey）但证据包没有签名事件：仅快照哈希，无签名事件，无法验证来源")
        else:
            mismatched = [
                i for i, ev in enumerate(events)
                if str(ev.get("pubkey") or "").lower() != pinned
            ]
            res["pubkey_ok"] = len(mismatched) == 0
            if mismatched:
                res["errors"].append(
                    "事件公钥与钉住公钥不匹配：events[" + ",".join(str(i) for i in mismatched) + "]")
    else:
        res["pubkey_ok"] = None

    if not res["events_present"]:
        if pinned:
            res["boundary"] = (
                "仅快照哈希，无签名事件：已钉公钥但包内没有签名事件，无法验证来源；"
                "快照哈希只证明该 JSON 与本包一致，不证明链上事件或签名可信。"
            )
        else:
            res["boundary"] = (
                "仅快照哈希，无签名事件：只校验了快照的规范化哈希是否与本包一致，"
                "不证明链上事件或签名可信。"
            )
    elif res["events_failed"] > 0:
        res["boundary"] = (
            f"快照哈希{'匹配' if res['hash_ok'] else '不匹配'}；"
            f"签名事件验签失败 {res['events_failed']}/{res['events_total']}。"
        )
    elif pinned and res["pubkey_ok"] is False:
        res["boundary"] = (
            f"快照哈希{'匹配' if res['hash_ok'] else '不匹配'}；"
            f"签名事件验签 {res['events_verified']}/{res['events_total']}，"
            "但事件公钥与钉住公钥不一致：来源不可归因到该公钥。"
        )
    elif pinned:
        res["boundary"] = (
            f"快照哈希{'匹配' if res['hash_ok'] else '不匹配'}；"
            f"{res['events_total']} 条签名事件已通过 BIP340 验签，"
            "且事件公钥与钉住公钥一致（来源可归因到该公钥）；仍不证明链上已锚定。"
        )
    else:
        res["boundary"] = (
            f"快照哈希{'匹配' if res['hash_ok'] else '不匹配'}；"
            f"{res['events_total']} 条签名事件已通过 BIP340 验签（事件 id 按 Nostr 规则重算一致）。"
            "验签只证明持有对应公钥私钥者签过该事件，未钉公钥时不证明发布者身份，也不证明链上已锚定。"
        )

    passed = (
        res["hash_ok"]
        and (not res["events_present"] or res["events_failed"] == 0)
        and res["pubkey_ok"] is not False
    )
    res["exit_code"] = 0 if passed else 2
    res["ok"] = res["exit_code"] == 0
    return res


def format_verify_text(res: dict) -> str:
    def mark(b: bool, yes: str = "通过", no: str = "失败") -> str:
        return f"[{yes}]" if b else f"[{no}]"

    lines = [f"证据包校验：{res['bundle']}"]
    lines.append(f"schema: {res['schema'] or '(缺失)'} {mark(res['schema_ok'], '识别为 v1', '不合法')}")
    if res["schema_error"]:
        lines.append(f"  schema 错误：{res['schema_error']}")
    if res["schema_ok"]:
        lines.append(f"必需字段: {mark(res['required_ok'])}"
                     + ("" if res["required_ok"] else "（缺字段不补造）"))
        if res["required_ok"]:
            lines.append(f"禁止字段扫描（路径/内部名/令牌）: {mark(res['forbidden_ok'])}")
            lines.append("快照哈希（snapshot_sha256）: " + ("匹配" if res["snapshot_hash_ok"] else "不匹配"))
            lines.append("整包哈希（bundle_sha256）: " + ("匹配" if res["bundle_hash_ok"] else "不匹配"))
            if res.get("pinned_pubkey"):
                pk_ok = res.get("pubkey_ok")
                pk_word = "匹配" if pk_ok is True else ("不匹配" if pk_ok is False else "未检查")
                lines.append(f"钉住公钥（--pubkey）: {res['pinned_pubkey']} {pk_word}")
            if not res["events_present"]:
                lines.append("签名事件: 无签名事件——仅快照哈希，无签名事件")
            else:
                lines.append(
                    f"签名事件: 已验签 {res['events_verified']}/{res['events_total']} 条通过，"
                    f"失败 {res['events_failed']} 条"
                )
                for d in res["events_detail"]:
                    if not d["verified"]:
                        lines.append(f"  events[{d['index']}] id={d['id'][:16]}… 未通过：{d['reason']}")
        if res["errors"]:
            lines.append("错误：")
            for e in res["errors"]:
                lines.append(f"  - {e}")
    else:
        if res["errors"]:
            lines.append("错误：")
            for e in res["errors"]:
                lines.append(f"  - {e}")
    lines.append(f"边界: {res['boundary']}")
    verdict = {0: "通过", 2: "不通过（哈希/验签不匹配）", 3: "契约不合法"}.get(res["exit_code"], "失败")
    lines.append(f"结论: {verdict} (exit {res['exit_code']})")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _emit_bundle(bundle: dict, out_path: str = "") -> None:
    text = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    if out_path:
        p = Path(out_path)
        if p.parent and str(p.parent):
            p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)
        sys.stdout.flush()


def _cmd_export(args) -> int:
    try:
        raw = _read_input(args.input or "")
        events = load_events_file(args.events_file) if args.events_file else None
        bundle = build_bundle(raw, instance=args.instance, base_url=args.base_url,
                              events=events, now=args.now or "", tid=args.tid or "")
        _emit_bundle(bundle, args.out or "")
    except ContractError as exc:
        print(f"export 被拒绝（不合契约）：{exc}", file=sys.stderr)
        return 3
    except (OSError, EOFError, ValueError) as exc:
        print(f"export 失败：{exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_fetch(args) -> int:
    try:
        raw = fetch_card(args.base_url, args.tid, timeout=args.timeout)
    except Exception as exc:
        print(f"fetch 失败：{exc}", file=sys.stderr)
        return 1
    try:
        events = load_events_file(args.events_file) if args.events_file else None
        bundle = build_bundle(raw, instance=args.instance, base_url=args.base_url,
                              events=events, now=args.now or "", tid=args.tid)
        _emit_bundle(bundle, args.out or "")
    except ContractError as exc:
        print(f"fetch 被拒绝（不合契约）：{exc}", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"fetch 写入失败：{exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_verify(args) -> int:
    path = args.bundle or getattr(args, "bundle_opt", "") or ""
    if not path:
        print("verify 需要证据包路径：位置参数 <bundle> 或 --bundle <path>", file=sys.stderr)
        return 3
    pinned = str(getattr(args, "pubkey", "") or "").strip().lower()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"verify 读取失败：{exc}", file=sys.stderr)
        return 1
    try:
        bundle = json.loads(text)
    except ValueError as exc:
        msg = f"证据包不是合法 JSON：{exc}"
        if args.json:
            print(json.dumps({"bundle": path, "schema_ok": False, "required_ok": False,
                              "forbidden_ok": False, "snapshot_hash_ok": False,
                              "bundle_hash_ok": False, "hash_ok": False,
                              "pinned_pubkey": pinned, "pubkey_ok": None,
                              "events_present": False, "events_total": 0,
                              "events_verified": 0, "events_failed": 0,
                              "boundary": "契约不合法，未做任何哈希或验签。",
                              "errors": [msg], "ok": False, "exit_code": 3},
                             ensure_ascii=False, indent=2))
        else:
            print(f"证据包校验：{path}\nschema: (无法解析)\n错误：\n  - {msg}\n结论: 契约不合法 (exit 3)")
        return 3
    res = verify_bundle(bundle, label=path, pubkey=pinned)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_verify_text(res))
    return int(res["exit_code"])


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="evidence_bundle.py",
        description="hiveteam 证据包 Evidence Bundle v1：export / fetch / verify（纯标准库）",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("export", help="从 /api/card/<tid> 的 JSON 文件或 stdin 生成证据包")
    e.add_argument("--input", "-i", default="", help="卡片快照 JSON 文件；缺省读 stdin")
    e.add_argument("--tid", default="", help="卡号（可选；用于校验与 endpoint，缺省取快照 id）")
    e.add_argument("--instance", default="", help="来源实例标识（缺省从 --base-url 的主机名推断）")
    e.add_argument("--base-url", default="", help="来源实例 base URL（记录到 source.base_url）")
    e.add_argument("--events-file", default="", help="签名事件 JSON 文件（数组或 {events:[...]}）")
    e.add_argument("--out", "-o", default="", help="输出文件；缺省写 stdout")
    e.add_argument("--now", default="", help="固定 generated_at/fetched_at（ISO；测试/复现用）")
    e.set_defaults(func=_cmd_export)

    f = sub.add_parser("fetch", help="现取 {base_url}/api/card/<tid> 并生成证据包（不登录/不缓存）")
    f.add_argument("--base-url", required=True, help="实例 base URL，如 https://hiveteam.example")
    f.add_argument("--tid", required=True, help="卡号，如 T-0001")
    f.add_argument("--instance", default="", help="来源实例标识（缺省取 base_url 主机名）")
    f.add_argument("--events-file", default="", help="签名事件 JSON 文件（可选）")
    f.add_argument("--out", "-o", default="", help="输出文件；缺省写 stdout")
    f.add_argument("--now", default="", help="固定 generated_at/fetched_at（ISO；测试/复现用）")
    f.add_argument("--timeout", type=float, default=15.0, help="HTTP 超时秒数（默认 15）")
    f.set_defaults(func=_cmd_fetch)

    v = sub.add_parser("verify", help="离线校验证据包：schema/必需字段/哈希/签名事件（可选 --pubkey 钉公钥）")
    v.add_argument("bundle", nargs="?", default="", help="证据包 JSON 文件路径")
    v.add_argument("--bundle", dest="bundle_opt", default="",
                   help="证据包 JSON 文件路径（等价于位置参数，便于复制命令行）")
    v.add_argument("--pubkey", default="",
                   help="钉住期望的签名者/实例公钥（64 位 hex x-only；公钥不符或无签名事件退出 2）")
    v.add_argument("--json", action="store_true", help="输出 JSON 结果")
    v.set_defaults(func=_cmd_verify)
    return p


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
