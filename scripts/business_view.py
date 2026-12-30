# -*- coding: utf-8 -*-
"""T-1382 业务视图数据层（只读、纯函数、stdlib）。

把工程侧的状态（卡片 / Discovery / 轻量计划）翻译成业务方能直接看懂的三问：
  * 正在验证什么（validating）
  * 已经能用什么（ready；必须 done + 有 demo）
  * 卡在等谁（blocked；需业务方动作的标 needs_you + 「需要您确认」）
外加：本阶段明确不做（out_of_scope）、最近调整（changes）。

设计约束：
  * 状态文案全部来自 config/business-status-map.json（可用 BUSINESS_STATUS_MAP
    环境变量或 `--business-map` 覆盖），不在代码里写死业务话术；
  * 所有自由文本先过 public_projection.sanitize_text()，绝不让内网路径/机器名
    漏到业务视图；
  * 只读：只读协调仓 discovery/ 与 plans/ 的 markdown，不写任何文件；
  * 缺失文档/字段如实返回 null / 空数组，不编造内容，不抛 500。
"""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlparse

try:
    from public_projection import sanitize_text
except ImportError:  # pragma: no cover - 包方式导入兜底
    from .public_projection import sanitize_text


ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_STATUS_MAP_PATH = ROOT_DIR / "config" / "business-status-map.json"

# 兼容极简兜底：正常情况下全部文案来自配置文件；仅当配置文件丢失时用这份最小表。
_FALLBACK_STATUS_MAP = {
    "discovery_status": {
        "待访谈": "正在了解问题",
        "假设待验证": "正在验证假设",
        "已签字": "问题已确认",
        "已转 Build": "问题已确认",
        "pending": "正在验证假设",
        "signed": "问题已确认",
    },
    "card_states": {
        "running": "正在搭建",
        "assigned": "正在搭建",
        "done": "已验证可用",
        "closed": "已交付业务能力",
        "merged": "已交付业务能力",
        "blocked": "等待处理",
    },
    "blocked_reasons": {
        "等待 Discovery 签字": {"text": "等待业务负责人确认问题", "needs_you": True},
        "等待业务方确认规则": {"text": "等待业务方确认规则", "needs_you": True},
        "依赖未满足": {"text": "等待外部系统", "needs_you": False},
        "外部阻塞": {"text": "等待 IT 支持", "needs_you": False},
    },
    "blocked_default": {"text": "状态待确认", "needs_you": False},
    "labels": {
        "verified": "已验证可用",
        "pending_demo": "待补 demo",
        "unknown": "状态待确认",
        "needs_you": "需要您确认",
        "out_of_scope": "本阶段明确不做",
        "changes": "最近调整",
        "acceptance": "验收人",
    },
}

DISCOVERY_FIELDS = (
    "客户原始诉求",
    "真实问题假设",
    "伪需求 / 排除项",
    "最小验证实验",
    "成功标准",
    "业务负责人签字",
    "当前状态",
    "关联任务组",
)

# 文档里同一字段的常见写法 → 标准字段名
_DISCOVERY_ALIASES = {
    "客户原始诉求": "客户原始诉求",
    "真实问题假设": "真实问题假设",
    "伪需求/排除项": "伪需求 / 排除项",
    "伪需求·排除项": "伪需求 / 排除项",
    "伪需求／排除项": "伪需求 / 排除项",
    "排除项": "伪需求 / 排除项",
    "伪需求": "伪需求 / 排除项",
    "最小验证实验": "最小验证实验",
    "成功标准": "成功标准",
    "业务负责人签字": "业务负责人签字",
    "当前状态": "当前状态",
    "关联任务组": "关联任务组",
}

_STATUS_NORMALIZE = {
    "待访谈": "pending",
    "假设待验证": "pending",
    "已签字": "signed",
    "已转 Build": "signed",
    "已转build": "signed",
    "已转BUILD": "signed",
    "未引用": "unreferenced",
    "已过期": "expired",
    "pending": "pending",
    "signed": "signed",
    "expired": "expired",
    "unreferenced": "unreferenced",
}

_DELIVERED_STATES = {"done", "verified", "closed", "merged"}
_BLOCKING_STATES = {"blocked"}


# --------------------------------------------------------------------------- #
# 配置加载
# --------------------------------------------------------------------------- #
def load_status_map(path=None) -> dict:
    """读取状态映射表。

    优先级：显式 path 参数 > 环境变量 BUSINESS_STATUS_MAP > 仓库默认
    `config/business-status-map.json`。配置文件内容整体生效（改文案即可覆盖）。
    """
    candidates = []
    if path:
        candidates.append(path)
    env = os.environ.get("BUSINESS_STATUS_MAP")
    if env:
        candidates.append(env)
    candidates.append(DEFAULT_STATUS_MAP_PATH)
    for cand in candidates:
        p = Path(cand)
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                return data
    return dict(_FALLBACK_STATUS_MAP)


# --------------------------------------------------------------------------- #
# T-1424：多租户过滤（config/tenants.json，hiveteam.tenants/v1）
# --------------------------------------------------------------------------- #
DEFAULT_TENANTS_PATH = ROOT_DIR / "config" / "tenants.json"
TENANTS_ENV = "HIVE_BUSINESS_TENANTS"
TENANTS_SCHEMA = "hiveteam.tenants/v1"


def load_tenants(path=None) -> list:
    """T-1424：加载租户配置，返回规范化列表 [{tenant, name, series}]。

    优先级：显式 path > 环境变量 HIVE_BUSINESS_TENANTS > 仓库默认
    `config/tenants.json`（显式指定时不再回落默认，避免测试/部署串配置）。
    缺失 / 坏 JSON / schema 不符 → 返回 []（不抛异常、不编造租户）。
    """
    if path:
        candidates = [path]
    else:
        env = os.environ.get(TENANTS_ENV, "").strip()
        candidates = [env] if env else [DEFAULT_TENANTS_PATH]
    for cand in candidates:
        p = Path(cand)
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("schema") != TENANTS_SCHEMA:
            continue
        tenants = []
        for item in data.get("tenants") or []:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("tenant") or "").strip()
            if not tid:
                continue
            series = []
            for s in item.get("series") or []:
                name = str(s or "").strip()
                if name and name not in series:
                    series.append(name)
            tenants.append({
                "tenant": tid,
                "name": str(item.get("name") or tid).strip() or tid,
                "series": series,
            })
        return tenants
    return []


TENANTS_VIEW_SCHEMA = "hiveteam.tenants-view/v1"


def tenants_view(path=None) -> dict:
    """T-1462：GET /api/tenants 数据（仅 tenant/name/series_count，按 tenant 排序）。

    文件不存在/空 → {"schema":"hiveteam.tenants-view/v1","tenants":[]}（200，无 warning）；
    文件存在但坏 JSON / schema 不符 → tenants: [] 且带 "warning":"tenant_config_invalid"。
    """
    if path:
        cand = Path(path)
    else:
        env = os.environ.get(TENANTS_ENV, "").strip()
        cand = Path(env) if env else DEFAULT_TENANTS_PATH
    tenants = []
    warning = None
    if cand.is_file():
        raw = None
        try:
            raw = json.loads(cand.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            warning = "tenant_config_invalid"
        if warning is None:
            if not isinstance(raw, dict) or raw.get("schema") != TENANTS_SCHEMA:
                warning = "tenant_config_invalid"
            else:
                for item in raw.get("tenants") or []:
                    if not isinstance(item, dict):
                        continue
                    tid = str(item.get("tenant") or "").strip()
                    if not tid:
                        continue
                    series = []
                    for s in item.get("series") or []:
                        name = str(s or "").strip()
                        if name and name not in series:
                            series.append(name)
                    tenants.append({
                        "tenant": tid,
                        "name": str(item.get("name") or tid).strip() or tid,
                        "series_count": len(series),
                    })
    tenants.sort(key=lambda x: x["tenant"])
    out = {"schema": TENANTS_VIEW_SCHEMA, "tenants": tenants}
    if warning:
        out["warning"] = warning
    return out


def find_tenant(tenants, tenant_id):
    """T-1424：按租户 id 查找租户配置；找不到返回 None。"""
    tid = str(tenant_id or "").strip()
    if not tid:
        return None
    for item in tenants or []:
        if isinstance(item, dict) and str(item.get("tenant") or "") == tid:
            return item
    return None


def tenant_for_series(series, tenants=None) -> str | None:
    """T-1424：反查某个 series 所属租户 id；无归属返回 None。"""
    name = str(series or "").strip()
    if not name:
        return None
    if tenants is None:
        tenants = load_tenants()
    for item in tenants or []:
        if isinstance(item, dict) and name in (item.get("series") or []):
            return str(item.get("tenant") or "")
    return None


def filter_by_tenant(payload, tenant, tenants=None) -> dict:
    """T-1424：按租户裁剪业务视图 payload（纯函数）。

      * tenant 为空 → 原样返回副本（v0.2 行为不变）；
      * 未知租户 → {"error": "tenant_not_found", "tenant": ...}；
      * 已选 group/series 不在该租户名下 → {"error": "tenant_scope_denied", ...}；
      * 其余：groups / overview 只保留该租户 series，并附 tenant 元信息。
    """
    if not isinstance(payload, dict):
        return {}
    tid = str(tenant or "").strip()
    if not tid:
        return dict(payload)
    if tenants is None:
        tenants = load_tenants()
    hit = find_tenant(tenants, tid)
    if hit is None:
        return {"error": "tenant_not_found", "tenant": tid}
    allowed = list(hit.get("series") or [])
    allowed_set = set(allowed)
    out = dict(payload)
    out["tenant"] = {"id": hit["tenant"], "name": hit["name"], "series": allowed}
    if isinstance(out.get("groups"), list):
        out["groups"] = [
            g for g in out["groups"]
            if isinstance(g, dict)
            and str(g.get("name") or g.get("series") or "") in allowed_set
        ]
    if isinstance(out.get("overview"), list):
        out["overview"] = [
            g for g in out["overview"]
            if isinstance(g, dict)
            and str(g.get("name") or g.get("series") or "") in allowed_set
        ]
    selected = str(out.get("group") or out.get("series") or "").strip()
    if selected and selected not in allowed_set:
        return {"error": "tenant_scope_denied", "tenant": out["tenant"], "series": selected}
    return out


def tenant_series(tenant_id, tenants=None) -> list:
    """T-1457：列出租户的 series 集合；未知租户返回 None（与空集合 [] 区分）。"""
    tid = str(tenant_id or "").strip()
    if not tid:
        return None
    if tenants is None:
        tenants = load_tenants()
    hit = find_tenant(tenants, tid)
    if hit is None:
        return None
    return list(hit.get("series") or [])


def resolve_tenant_scope(tenant_id, series=None, tenants=None) -> dict:
    """T-1457：全接口共享的租户解析/校验（纯函数）。

    返回：
      * 空 tenant_id → {"ok": True, "tenant": None, "allowed": None}（不启用租户过滤）；
      * 未知租户 → {"ok": False, "error": "tenant_not_found", "tenant_id": tid}；
      * series 不在该租户名下 →
        {"ok": False, "error": "tenant_scope_denied", "tenant": {...}, "series": series}；
      * 合法 → {"ok": True, "tenant": {"id","name","series"}, "allowed": [...] }。
    """
    tid = str(tenant_id or "").strip()
    if not tid:
        return {"ok": True, "tenant": None, "allowed": None}
    if tenants is None:
        tenants = load_tenants()
    hit = find_tenant(tenants, tid)
    if hit is None:
        return {"ok": False, "error": "tenant_not_found", "tenant_id": tid}
    allowed = list(hit.get("series") or [])
    tenant_info = {"id": hit["tenant"], "name": hit["name"], "series": allowed}
    name = str(series or "").strip()
    if name and name not in allowed:
        return {"ok": False, "error": "tenant_scope_denied",
                "tenant": tenant_info, "series": name}
    return {"ok": True, "tenant": tenant_info, "allowed": allowed}


# --------------------------------------------------------------------------- #
# T-1459：业务周报历史归档（HIVE_BUSINESS_REPORTS_DIR / ~/.hive/business_reports）
# --------------------------------------------------------------------------- #
DEFAULT_REPORTS_DIR = Path.home() / ".hive" / "business_reports"
REPORTS_DIR_ENV = "HIVE_BUSINESS_REPORTS_DIR"
HISTORY_SCHEMA = "hiveteam.business-history/v1"
REPORT_WEEK_RE = re.compile(r"^\d{4}-W(0[1-9]|[1-4]\d|5[0-3])$")
REPORT_SERIES_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


def resolve_reports_dir(reports_dir=None) -> Path:
    """T-1459：周报归档目录：显式参数 > HIVE_BUSINESS_REPORTS_DIR > ~/.hive/business_reports。"""
    if reports_dir:
        return Path(reports_dir)
    env = os.environ.get(REPORTS_DIR_ENV, "").strip()
    if env:
        return Path(env)
    return DEFAULT_REPORTS_DIR


def write_report_archive(series, week, markdown, reports_dir=None,
                         force=False, dry_run=False) -> dict:
    """T-1459：把周报 Markdown 归档到 <dir>/<series>/<week>.md（原子写）。

    返回 {"path": str, "action": "written|unchanged|conflict|overwritten|dry_run",
          "bytes": N}：
      * 同内容已存在 → unchanged（跳过）；
      * 内容不同已存在 → 默认 conflict 不覆盖，force=True 才 overwritten 覆盖；
      * dry_run → 不落盘，action="dry_run"。
    """
    series_name = str(series or "").strip()
    wk = str(week or "").strip()
    data = markdown.encode("utf-8") if isinstance(markdown, str) else bytes(markdown or b"")
    dest = resolve_reports_dir(reports_dir) / series_name / f"{wk}.md"
    info = {"path": str(dest), "action": "", "bytes": len(data)}
    if dry_run:
        info["action"] = "dry_run"
        return info
    if dest.is_file():
        try:
            existing = dest.read_bytes()
        except OSError:
            existing = b""
        if existing == data:
            info["action"] = "unchanged"
            return info
        if not force:
            info["action"] = "conflict"
            return info
        action = "overwritten"
    else:
        action = "written"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    info["action"] = action
    return info


def list_report_weeks(series, reports_dir=None) -> dict:
    """T-1459：列出某组历史周报（按 week 倒序）；目录不存在 → weeks: []。"""
    name = str(series or "").strip()
    base = resolve_reports_dir(reports_dir) / name
    weeks = []
    if name and REPORT_SERIES_RE.fullmatch(name) and base.is_dir():
        for p in base.glob("*.md"):
            wk = p.stem
            if not REPORT_WEEK_RE.fullmatch(wk):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            updated = datetime.datetime.fromtimestamp(
                st.st_mtime, tz=datetime.timezone.utc).astimezone().isoformat(timespec="seconds")
            weeks.append({"week": wk, "bytes": int(st.st_size), "updated_at": updated})
    weeks.sort(key=lambda x: x["week"], reverse=True)
    return {"schema": HISTORY_SCHEMA, "series": name, "weeks": weeks}


def read_report_week(series, week, reports_dir=None) -> str | None:
    """T-1459：读取某组某周归档 Markdown；不存在/参数非法返回 None。"""
    name = str(series or "").strip()
    wk = str(week or "").strip()
    if not name or not REPORT_SERIES_RE.fullmatch(name):
        return None
    if not REPORT_WEEK_RE.fullmatch(wk):
        return None
    path = resolve_reports_dir(reports_dir) / name / f"{wk}.md"
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


# --------------------------------------------------------------------------- #
# T-1461：业务健康检查（快照新鲜度 / 签字超龄 / 租户归属）
# --------------------------------------------------------------------------- #
HEALTH_SCHEMA = "hiveteam.business-health/v1"
SNAPSHOT_LEDGER_ENV = "HIVE_BUSINESS_SNAPSHOT_LEDGER"
DEFAULT_SNAPSHOT_LEDGER_PATH = Path.home() / ".hive" / "business_snapshots.jsonl"
SNAPSHOT_MAX_DAYS = 7
SIGNED_MAX_DAYS = 30


def resolve_snapshot_ledger_path(ledger_path=None) -> Path:
    """T-1461：快照台账路径：显式 > HIVE_BUSINESS_SNAPSHOT_LEDGER > 默认家目录。"""
    if ledger_path:
        return Path(ledger_path)
    env = os.environ.get(SNAPSHOT_LEDGER_ENV, "").strip()
    if env:
        return Path(env)
    return DEFAULT_SNAPSHOT_LEDGER_PATH


def _load_latest_snapshot_dt(series, ledger_path=None):
    """T-1461：读取该组最新快照时间；无台账/无记录/坏行 → None。"""
    name = str(series or "").strip()
    if not name:
        return None
    p = resolve_snapshot_ledger_path(ledger_path)
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return None
    latest = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if str(rec.get("series") or "").strip() != name:
            continue
        dt = _metric_parse_dt(rec.get("at"))
        if dt is None:
            continue
        if latest is None or dt > latest:
            latest = dt
    return latest


def _health_now(now=None):
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if isinstance(now, datetime.datetime):
        dt = now
    else:
        dt = _metric_parse_dt(str(now))
        if dt is None:
            return datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def _age_days(now_dt, dt) -> int:
    delta = now_dt - dt
    secs = delta.total_seconds()
    if secs <= 0:
        return 0
    return int(secs // 86400)


def check_business_health(series, hive_dir=None, now=None, tenants=None,
                          ledger_path=None, signed_at=None) -> dict:
    """T-1461：业务健康检查（只读、纯函数、业务口径文案，不返回内部路径）。

    checks:
      * snapshot_recent：存在该组快照且最近一条 ≤ 7 天 → ok；否则 not ok；
      * signed_not_stale：discovery/<组>.sign.json 最新签字 ≤ 30 天 → ok；
        无记录/无法解析/超 30 天 → not ok；
      * tenant_assigned：该组在某租户 series 集合中 → ok；否则 not ok。
    任一 check 不 ok → status="warn"，全 ok → status="ok"。
    """
    name = str(series or "").strip()
    now_dt = _health_now(now)
    checks = []

    # 1) snapshot_recent
    latest_dt = _load_latest_snapshot_dt(name, ledger_path)
    if latest_dt is None:
        checks.append({"name": "snapshot_recent", "ok": False, "detail": "无快照记录"})
    else:
        age = _age_days(now_dt, latest_dt)
        if age <= SNAPSHOT_MAX_DAYS:
            checks.append({"name": "snapshot_recent", "ok": True,
                           "detail": f"最近快照于 {age} 天前"})
        else:
            checks.append({"name": "snapshot_recent", "ok": False,
                           "detail": f"最近快照已超过 {SNAPSHOT_MAX_DAYS} 天（{age} 天前）"})

    # 2) signed_not_stale
    signed_raw = signed_at if signed_at is not None else load_signed_at(hive_dir, name)
    signed_dt = _metric_parse_dt(signed_raw) if isinstance(signed_raw, str) else None
    if signed_dt is None:
        checks.append({"name": "signed_not_stale", "ok": False, "detail": "无签字记录"})
    else:
        age = _age_days(now_dt, signed_dt)
        if age <= SIGNED_MAX_DAYS:
            checks.append({"name": "signed_not_stale", "ok": True,
                           "detail": f"最近签字 {age} 天前"})
        else:
            checks.append({"name": "signed_not_stale", "ok": False,
                           "detail": f"签字已超过 {SIGNED_MAX_DAYS} 天（{age} 天前）"})

    # 3) tenant_assigned
    if tenants is None:
        tenants = load_tenants()
    owner = None
    for item in tenants or []:
        if not isinstance(item, dict):
            continue
        if name in (item.get("series") or []):
            owner = item
            break
    if owner is not None:
        checks.append({"name": "tenant_assigned", "ok": True,
                       "detail": f"已归属租户：{owner.get('name') or owner.get('tenant')}"})
    else:
        checks.append({"name": "tenant_assigned", "ok": False, "detail": "尚未归属任何租户"})

    all_ok = all(c["ok"] for c in checks)
    return {
        "schema": HEALTH_SCHEMA,
        "series": name,
        "status": "ok" if all_ok else "warn",
        "checks": checks,
    }


HEALTH_LEDGER_ENV = "HIVE_BUSINESS_HEALTH_LEDGER"
DEFAULT_HEALTH_LEDGER_PATH = Path.home() / ".hive" / "business_health.jsonl"
HEALTH_HISTORY_SCHEMA = "hiveteam.business-health-history/v1"


def resolve_health_ledger_path(ledger_path=None) -> Path:
    """T-1508：健康台账路径：显式 > HIVE_BUSINESS_HEALTH_LEDGER > ~/.hive/business_health.jsonl。"""
    if ledger_path:
        return Path(ledger_path)
    env = (os.environ.get(HEALTH_LEDGER_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_HEALTH_LEDGER_PATH


def record_health_ledger(series, hive_dir=None, now=None, ledger_path=None,
                         tenants=None, signed_at=None) -> dict:
    """T-1508：执行一次健康检查并把精简结果追加到健康台账（jsonl，一行一次）。

    行结构：{"at","series","status","checks":[{"name","ok"}]}；写失败不抛异常。
    """
    name = str(series or "").strip()
    now_dt = _health_now(now)
    health = check_business_health(name, hive_dir=hive_dir, now=now_dt,
                                   tenants=tenants, signed_at=signed_at)
    entry = {
        "at": now_dt.astimezone().isoformat(timespec="seconds"),
        "series": name,
        "status": str(health.get("status") or ""),
        "checks": [{"name": c.get("name"), "ok": bool(c.get("ok"))}
                   for c in (health.get("checks") or [])],
    }
    p = resolve_health_ledger_path(ledger_path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass
    return entry


def read_health_history(series, limit=12, ledger_path=None) -> dict:
    """T-1508：读健康台账 → {"schema":"hiveteam.business-health-history/v1",
    "series":"…","points":[{"at","status","failed":[未通过检查名]}]}（按时间倒序截断）。"""
    name = str(series or "").strip()
    try:
        limit_i = int(limit)
    except (TypeError, ValueError):
        limit_i = 12
    if limit_i <= 0:
        limit_i = 12
    limit_i = min(limit_i, 100)
    p = resolve_health_ledger_path(ledger_path)
    points = []
    if p.is_file():
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            text = ""
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if str(rec.get("series") or "").strip() != name:
                continue
            checks = rec.get("checks") if isinstance(rec.get("checks"), list) else []
            failed = []
            for c in checks:
                if isinstance(c, dict) and c.get("ok") is False:
                    failed.append(str(c.get("name") or ""))
            points.append({
                "at": str(rec.get("at") or ""),
                "status": str(rec.get("status") or ""),
                "failed": failed,
            })
    points.sort(key=lambda x: _metric_parse_dt(x["at"]) or datetime.datetime.min.replace(
        tzinfo=datetime.timezone.utc), reverse=True)
    points = points[:limit_i]
    return {"schema": HEALTH_HISTORY_SCHEMA, "series": name, "points": points}


def _map_value(status_map, section, key, default=""):
    table = (status_map or {}).get(section) or {}
    val = table.get(key)
    if val is None:
        return default
    return str(val)


def _label(status_map, key, default=""):
    table = (status_map or {}).get("labels") or {}
    return str(table.get(key) or default)


def normalize_discovery_status(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text in _STATUS_NORMALIZE:
        return _STATUS_NORMALIZE[text]
    low = text.lower()
    if "签字" in text or "已转" in text:
        return "signed"
    if "访谈" in text or "验证" in text or low in ("pending",):
        return "pending"
    if "过期" in text:
        return "expired"
    return text


# --------------------------------------------------------------------------- #
# Markdown 解析（纯函数，便于单测）
# --------------------------------------------------------------------------- #
def _table_cells(line: str):
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")):
        return None
    cells = [c.strip() for c in s.strip("|").split("|")]
    return cells if len(cells) >= 2 else None


def _is_separator(cells) -> bool:
    return all(re.fullmatch(r":?-{2,}:?", (c or "").strip() or "-") for c in cells)


def _strip_md(text: str) -> str:
    """去掉单元格两端的反引号/加粗标记，保留内容。"""
    s = (text or "").strip()
    s = re.sub(r"^`+|`+$", "", s)
    s = re.sub(r"^\*\*|\*\*$", "", s)
    return s.strip()


def parse_discovery_doc(text: str) -> dict:
    """解析 Discovery 文档：8 个字段 + 机读行，缺失字段留空字符串。"""
    doc = {k: "" for k in DISCOVERY_FIELDS}
    machine = {}
    for line in (text or "").splitlines():
        # 机读行：> 当前状态：已签字
        m = re.match(r"^\s*>\s*([^：:]{1,40}?)\s*[：:]\s*(.*?)\s*$", line)
        if m:
            key = re.sub(r"\s+", "", m.group(1))
            std = _DISCOVERY_ALIASES.get(key, key if key in doc else "")
            if std:
                machine[std] = _strip_md(m.group(2))
            continue
        cells = _table_cells(line)
        if not cells:
            continue
        raw_key = re.sub(r"\s+", "", cells[0])
        key = _DISCOVERY_ALIASES.get(raw_key)
        if not key:
            # 模板里是「伪需求 / 排除项」：去掉空白后再比对
            key = _DISCOVERY_ALIASES.get(raw_key.replace(" ", ""))
        if not key:
            continue
        if not doc[key]:
            doc[key] = _strip_md(cells[1])

    # 机读行优先于表格单元格（T-1377 约定）；机读行缺省时保留表格值
    for key, val in machine.items():
        if val:
            doc[key] = val

    doc["伪需求 / 排除项"] = doc.get("伪需求 / 排除项", "").strip()
    doc["status_raw"] = doc["当前状态"]
    doc["status"] = normalize_discovery_status(doc["当前状态"])
    doc["series"] = doc["关联任务组"].strip()
    doc["owner_sign"] = doc["业务负责人签字"]
    doc["hypothesis"] = doc["真实问题假设"]
    doc["experiment"] = doc["最小验证实验"]
    doc["success_criteria"] = doc["成功标准"]
    doc["exclusions"] = split_list_items(doc["伪需求 / 排除项"])
    return doc


def _parse_sections(text: str) -> dict:
    """把 `## 标题` 切成 {标题: 正文}（只取二级标题）。"""
    sections = {}
    current = None
    buf = []
    for line in (text or "").splitlines():
        m = re.match(r"^\s*##\s+(.+?)\s*$", line)
        if m:
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current = m.group(1).strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    return sections


def _find_section(sections: dict, *names):
    for name in names:
        if name in sections:
            return sections[name]
        for key, val in sections.items():
            if key.replace(" ", "") == name.replace(" ", ""):
                return val
    return ""


def split_list_items(text: str) -> list:
    """把「1. xx；2. yy」或 markdown 列表拆成条目（纯字符串列表）。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    items = []
    lines = raw.splitlines()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        # 先按中文/英文分号拆，再处理行内编号前缀
        parts = re.split(r"[；;]+", line)
        for part in parts:
            part = part.strip()
            part = re.sub(r"^(?:[-*+•]\s*|\d+\s*[.、)]\s*)", "", part).strip()
            if part:
                items.append(part)
    # 去重保序
    seen = set()
    out = []
    for it in items:
        if it not in seen:
            seen.add(it)
            out.append(it)
    return out


def _parse_change_rows(text: str) -> list:
    rows = []
    for line in (text or "").splitlines():
        cells = _table_cells(line)
        if not cells or len(cells) < 4:
            continue
        if _is_separator(cells):
            continue
        if cells[0].strip() in ("日期", "date"):
            continue
        rows.append({
            "日期": _strip_md(cells[0]),
            "变化": _strip_md(cells[1]),
            "原因": _strip_md(cells[2]),
            "影响": _strip_md(cells[3]),
        })
    return rows


def parse_plan_doc(text: str) -> dict:
    """解析轻量计划：当前假设 / 本阶段目标 / 验证路径 / 明确不做 / 变更记录。"""
    sections = _parse_sections(text or "")
    hypothesis = _find_section(sections, "当前假设").strip()
    goals = _find_section(sections, "本阶段目标").strip()
    validation = _find_section(sections, "验证路径").strip()
    out_of_scope_raw = _find_section(sections, "明确不做")
    out_of_scope = split_list_items(out_of_scope_raw)
    changes = _parse_change_rows(_find_section(sections, "变更记录"))
    doc = {
        "当前假设": hypothesis,
        "本阶段目标": goals,
        "验证路径": validation,
        "明确不做": out_of_scope,
        "变更记录": changes,
        "hypothesis": hypothesis,
        "goals": goals,
        "validation_path": validation,
        "out_of_scope": out_of_scope,
        "changes": changes,
    }
    return doc


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


# --------------------------------------------------------------------------- #
# 映射：状态、阻塞原因
# --------------------------------------------------------------------------- #
def map_discovery_label(raw_status, status_map) -> str:
    raw = str(raw_status or "").strip()
    if not raw:
        return ""
    table = (status_map or {}).get("discovery_status") or {}
    if raw in table:
        return sanitize_text(str(table[raw]))
    norm = normalize_discovery_status(raw)
    if norm in table:
        return sanitize_text(str(table[norm]))
    return sanitize_text(_label(status_map, "unknown", "状态待确认"))


def map_card_state_label(state, status_map) -> str:
    st = str(state or "").strip().lower()
    table = (status_map or {}).get("card_states") or {}
    if st in table:
        return sanitize_text(str(table[st]))
    return sanitize_text(_label(status_map, "unknown", "状态待确认"))


def map_blocked_reason(reason, status_map) -> tuple:
    """返回 (业务文案, needs_you)。映射表来自配置；未知原因走 blocked_default。"""
    text = str(reason or "").strip()
    reasons = (status_map or {}).get("blocked_reasons") or {}
    hit = None
    if text and text in reasons:
        hit = reasons[text]
    elif text:
        # 最长的键优先，避免短键把长键吃掉
        for key in sorted(reasons, key=len, reverse=True):
            if key and (key in text or text in key):
                hit = reasons[key]
                break
    if hit is None and text:
        if "Discovery" in text or "签字" in text:
            hit = reasons.get("等待 Discovery 签字")
        elif "规则" in text and ("业务" in text or "确认" in text):
            hit = reasons.get("等待业务方确认规则")
        elif "依赖" in text:
            hit = reasons.get("依赖未满足")
        elif "外部" in text:
            hit = reasons.get("外部阻塞")
        elif "IT" in text or "it" in text:
            hit = reasons.get("等待 IT 支持")
    if hit is None:
        hit = (status_map or {}).get("blocked_default") or {"text": "状态待确认", "needs_you": False}
    biz_text = sanitize_text(str(hit.get("text") or "状态待确认"))
    return biz_text, bool(hit.get("needs_you"))


def _is_blocked(card: dict) -> bool:
    return bool(str(card.get("blocked_reason") or "").strip()
                or str(card.get("state") or "").lower() in _BLOCKING_STATES)


# --------------------------------------------------------------------------- #
# 聚合
# --------------------------------------------------------------------------- #
def aggregate_groups(cards) -> list:
    """按卡片 series 聚合：组名 / 任务数 / 已完成 / 进行中 / 阻塞数。"""
    by_name = {}
    order = []
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        name = str(card.get("series") or "").strip()
        if not name:
            continue
        row = by_name.get(name)
        if row is None:
            row = by_name[name] = {"name": name, "total": 0, "done": 0,
                                   "running": 0, "blocked": 0}
            order.append(name)
        state = str(card.get("state") or "").lower()
        row["total"] += 1
        if state in ("done", "verified"):
            row["done"] += 1
        if state in ("assigned", "running"):
            row["running"] += 1
        if _is_blocked(card):
            row["blocked"] += 1
    return [by_name[n] for n in order]


def _safe(text) -> str:
    """自由文本统一脱敏；空值返回空串。"""
    if text is None:
        return ""
    return sanitize_text(str(text)).strip()


def _none_if_empty(text) -> str:
    s = _safe(text)
    return s if s else None


# --------------------------------------------------------------------------- #
# T-1402：demo_ref 形状校验
# --------------------------------------------------------------------------- #
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def classify_demo_ref(ref) -> dict:
    """T-1402：给 demo_ref 做形状分类。

    返回 {"kind": "url"|"path"|"empty"|"invalid", "shape_ok": bool, "reason": ""}。
    合法：http(s) URL（host 非空）或仓库内相对路径（无空白/盘符/反斜杠/../
    协议头/绝对路径）。
    """
    s = "" if ref is None else str(ref).strip()
    if not s:
        return {"kind": "empty", "shape_ok": False, "reason": "empty"}
    if any(ch.isspace() for ch in s):
        return {"kind": "invalid", "shape_ok": False, "reason": "whitespace"}
    low = s.lower()
    if low.startswith("http://") or low.startswith("https://"):
        try:
            from urllib.parse import urlparse
            parsed = urlparse(s)
            host = parsed.hostname
        except Exception:  # noqa: BLE001
            host = None
        if host:
            return {"kind": "url", "shape_ok": True, "reason": ""}
        return {"kind": "invalid", "shape_ok": False, "reason": "bad_url"}
    if _DRIVE_RE.match(s):
        return {"kind": "invalid", "shape_ok": False, "reason": "drive_letter"}
    if re.match(r"^[a-z][a-z0-9+.-]*:", low):
        return {"kind": "invalid", "shape_ok": False, "reason": "bad_scheme"}
    if s.startswith("\\\\") or s.startswith("//"):
        return {"kind": "invalid", "shape_ok": False, "reason": "unc_path"}
    if "\\" in s:
        return {"kind": "invalid", "shape_ok": False, "reason": "backslash"}
    if s.startswith("/"):
        return {"kind": "invalid", "shape_ok": False, "reason": "absolute_path"}
    if any(part == ".." for part in s.split("/")):
        return {"kind": "invalid", "shape_ok": False, "reason": "parent_traversal"}
    return {"kind": "path", "shape_ok": True, "reason": ""}


def _load_documents(hive_dir, series):
    base = Path(hive_dir) if hive_dir else ROOT_DIR
    disc_rel = f"discovery/{series}.md"
    plan_rel = f"plans/{series}-plan.md"
    disc_path = base / disc_rel
    plan_path = base / plan_rel
    if not plan_path.is_file():
        alt = base / "plans" / f"{series}.md"
        if alt.is_file():
            plan_path = alt
            plan_rel = f"plans/{series}.md"
    missing = []
    disc_text = _read_text(disc_path) if disc_path.is_file() else ""
    if not disc_path.is_file():
        missing.append(disc_rel)
    plan_text = _read_text(plan_path) if plan_path.is_file() else ""
    if not plan_text:
        missing.append(f"plans/{series}-plan.md")
    return disc_text, plan_text, disc_rel if disc_text else "", plan_rel if plan_text else "", missing


def _load_memory(hive_dir, series):
    """T-1403：读取业务记忆快照 discovery/<series>.memory.json（fde.memory/v1）。

    缺失 / 坏 JSON / schema 或 series 不一致 → 视为无（ignored=True 时提示），
    不报错、不加入 missing_documents。
    """
    base = Path(hive_dir) if hive_dir else ROOT_DIR
    path = base / "discovery" / f"{series}.memory.json"
    if not path.is_file():
        return None, False
    try:
        data = json.loads(_read_text(path))
    except (ValueError, OSError):
        return None, True
    if not isinstance(data, dict):
        return None, True
    if data.get("schema") != "fde.memory/v1":
        return None, True
    if str(data.get("series") or "") != str(series or ""):
        return None, True

    glossary = []
    for item in data.get("glossary") or []:
        if not isinstance(item, dict):
            continue
        term = _safe(item.get("term"))
        meaning = _safe(item.get("meaning"))
        if term or meaning:
            glossary.append({"term": term, "meaning": meaning})

    stakeholders = []
    for item in data.get("stakeholders") or []:
        if not isinstance(item, dict):
            continue
        name = _safe(item.get("name"))
        role = _safe(item.get("role"))
        if name or role:
            stakeholders.append({"name": name, "role": role})

    def _str_list(key):
        out = []
        for item in data.get(key) or []:
            clean = _safe(item)
            if clean:
                out.append(clean)
        return out

    return {
        "glossary": glossary,
        "stakeholders": stakeholders,
        "compliance_redlines": _str_list("compliance_redlines"),
        "data_quirks": _str_list("data_quirks"),
    }, False


def _build_ready_item(card, status_map, state_label=None):
    business_title = _safe(card.get("business_outcome") or card.get("title"))
    demo_ref = _safe(card.get("demo_ref"))
    acceptor_raw = card.get("result_agent") or card.get("acceptor") or card.get("owner") or ""
    label = state_label or map_card_state_label(card.get("state"), status_map)
    item = {
        "id": _safe(card.get("id")),
        "title": business_title,
        "business_title": business_title,
        "card_title": _safe(card.get("title")),
        "business_outcome": _safe(card.get("business_outcome")),
        "status": label,
        "status_label": label,
        "demo_ref": demo_ref,
        "acceptor": _safe(acceptor_raw),
        "owner": _safe(card.get("owner")),
        "state": str(card.get("state") or "").lower(),
    }
    return item


def _build_blocked_item(card, status_map):
    raw_reason = str(card.get("blocked_reason") or "").strip()
    if not raw_reason and str(card.get("state") or "").lower() in _BLOCKING_STATES:
        raw_reason = ""
    biz_text, needs_you = map_blocked_reason(raw_reason, status_map)
    needs_label = _label(status_map, "needs_you", "需要您确认")
    return {
        "id": _safe(card.get("id")),
        "title": _safe(card.get("title")),
        "biz_title": _safe(card.get("business_outcome") or card.get("title")),
        "business_reason": biz_text,
        "reason_text": biz_text,
        "needs_you": bool(needs_you),
        "needs_you_label": (needs_label if needs_you else ""),
        "blocked_reason": _safe(raw_reason),
        "state": str(card.get("state") or "").lower(),
    }


def build_business_view(cards, hive_dir, status_map=None, series=None,
                        data_generated_at=None, now=None) -> dict:
    """业务视图数据层主入口。

    参数：
      cards       card dict 列表（hive status 或 /api/summary 投影后的卡）
      hive_dir    协调仓根目录（读 discovery/ 与 plans/）
      status_map  映射表 dict 或路径；None 时按 env/默认配置加载
      series      任务组名；None 时只回 {"group": None, "groups": [...]}

    返回结构化 JSON-ready dict；只读、不抛业务异常。
    """
    cards = [c for c in (cards or []) if isinstance(c, dict)]
    if not isinstance(status_map, dict):
        status_map = load_status_map(status_map)
    groups = aggregate_groups(cards)

    group_name = str(series or "").strip()
    if not group_name:
        # 未指定 series：只回组列表（供 ?view=business 无参数时选组）
        return {"group": None, "groups": groups}

    series_cards = [c for c in cards
                    if str(c.get("series") or "").strip() == group_name]

    disc_text, plan_text, disc_rel, plan_rel, missing = _load_documents(hive_dir, group_name)
    disc = parse_discovery_doc(disc_text) if disc_text else {k: "" for k in DISCOVERY_FIELDS}
    plan = parse_plan_doc(plan_text) if plan_text else {
        "当前假设": "", "本阶段目标": "", "验证路径": "",
        "明确不做": [], "变更记录": [],
        "hypothesis": "", "goals": "", "validation_path": "",
        "out_of_scope": [], "changes": [],
    }
    has_discovery = bool(disc_text)
    has_plan = bool(plan_text)

    # ---- 正在验证什么 ----
    disc_status_label = map_discovery_label(disc.get("status_raw") or disc.get("status"), status_map) if has_discovery else ""
    validating = {
        "hypothesis": _none_if_empty(disc.get("真实问题假设") or plan.get("phenomenon") or plan.get("hypothesis")),
        "experiment": _none_if_empty(disc.get("最小验证实验") or plan.get("validation_path")),
        "expected": _none_if_empty(disc.get("成功标准")),
        "success_criteria": _none_if_empty(disc.get("成功标准")),
        "stage": disc_status_label or None,
        "status_raw": _none_if_empty(disc.get("当前状态")) if has_discovery else None,
        "goal": _none_if_empty(plan.get("本阶段目标")),
        "plan_hypothesis": _none_if_empty(plan.get("当前假设")),
        "validation_path": _none_if_empty(plan.get("验证路径")),
        "discovery_present": has_discovery,
        "plan_present": has_plan,
    }

    # ---- 已经能用什么 / 待补 demo / 卡在等谁 ----
    ready = []
    pending_demo = []
    blocked = []
    for card in series_cards:
        state = str(card.get("state") or "").lower()
        if _is_blocked(card):
            blocked.append(_build_blocked_item(card, status_map))
        if state in _DELIVERED_STATES:
            raw_demo = str(card.get("demo_ref") or "").strip()
            demo_status = classify_demo_ref(raw_demo)
            if raw_demo and demo_status["shape_ok"]:
                item = _build_ready_item(card, status_map)
                item["demo_status"] = {"kind": demo_status["kind"], "shape_ok": True}
                ready.append(item)
            elif raw_demo:
                # T-1402：形状非法的 demo_ref 绝不进「已能用」，进待补 demo 并标注
                label = _label(status_map, "pending_demo", "待补 demo")
                item = _build_ready_item(card, status_map, state_label=label)
                item["status"] = label
                item["status_label"] = label
                item["message"] = label
                item["demo_status"] = demo_status
                item["demo_ref_invalid"] = True
                pending_demo.append(item)
            else:
                label = _label(status_map, "pending_demo", "待补 demo")
                item = _build_ready_item(card, status_map, state_label=label)
                item["status"] = label
                item["status_label"] = label
                item["message"] = label
                pending_demo.append(item)

    # 阻塞置顶：需要您确认的排前面，其次按 id 稳定排序
    blocked.sort(key=lambda x: (0 if x.get("needs_you") else 1, x.get("id", "")))
    ready.sort(key=lambda x: x.get("id", ""))
    pending_demo.sort(key=lambda x: x.get("id", ""))

    # ---- 本阶段明确不做（Discovery 排除项 + 计划明确不做） ----
    out_of_scope = []
    seen = set()
    for item in list(disc.get("exclusions") or []) + list(plan.get("out_of_scope") or []):
        clean = _safe(item)
        if clean and clean not in seen:
            seen.add(clean)
            out_of_scope.append(clean)

    # ---- 最近调整（最近 5 条变更记录） ----
    changes = []
    for row in list(plan.get("changes") or [])[-5:]:
        changes.append({
            "日期": _safe(row.get("日期")),
            "变化": _safe(row.get("变化")),
            "原因": _safe(row.get("原因")),
            "影响": _safe(row.get("影响")),
            "date": _safe(row.get("日期")),
            "change": _safe(row.get("变化")),
            "reason": _safe(row.get("原因")),
            "impact": _safe(row.get("影响")),
        })

    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "series": group_name,
        "group": group_name,
        "groups": groups,
        "task_count": len(series_cards),
        "discovery": {
            "present": has_discovery,
            "ref": disc_rel or None,
            "status": normalize_discovery_status(disc.get("当前状态")) if has_discovery else "",
            "status_raw": disc.get("当前状态") if has_discovery else "",
            "status_label": disc_status_label or None,
            "owner_sign": _none_if_empty(disc.get("业务负责人签字")) if has_discovery else None,
        },
        "validating": validating,
        "ready": ready,
        "pending_demo": pending_demo,
        "blocked": blocked,
        "out_of_scope": out_of_scope,
        "out_of_scope_label": _label(status_map, "out_of_scope", "本阶段明确不做"),
        "changes": changes,
        "changes_label": _label(status_map, "changes", "最近调整"),
        "missing_documents": missing,
        "empty": not (has_discovery or has_plan or series_cards),
    }

    # 顶层也扁平静态文案，便于页面直接消费；缺文档时如实为空/null，不编造
    out["what_validating"] = validating["hypothesis"] or validating["experiment"]
    out["what_ready"] = [r["title"] for r in ready]
    out["what_blocked"] = [
        {"text": b["business_reason"], "needs_you": b["needs_you"],
         "needs_you_label": b["needs_you_label"]}
        for b in blocked
    ]
    out["freshness"] = build_freshness(data_generated_at, now=now)
    # T-1403：业务术语表等业务记忆（缺失/坏文件视为无，不报错）
    memory, memory_ignored = _load_memory(hive_dir, group_name)
    if memory:
        out["glossary"] = memory["glossary"]
        out["stakeholders"] = memory["stakeholders"]
        out["compliance_redlines"] = memory["compliance_redlines"]
        out["data_quirks"] = memory["data_quirks"]
    else:
        out["glossary"] = []
        out["stakeholders"] = []
        out["compliance_redlines"] = []
        out["data_quirks"] = []
    if memory_ignored:
        out["memory_ignored"] = True
    return out


# --------------------------------------------------------------------------- #
# T-1399：多组总览 + 数据新鲜度
# --------------------------------------------------------------------------- #
DEFAULT_STALE_S = 86400
_TIME_KEYS = ("created", "created_at", "updated_at", "finished_at")


def _parse_iso_ts(value):
    """把 ISO 时间字符串（支持 Z / ±HH:MM）转成 Unix 秒；解析不了返回 None。"""
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        from datetime import datetime
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt.timestamp()
    except Exception:  # noqa: BLE001 - 时间格式不合法按无时刻处理
        return None


def build_freshness(data_generated_at, now=None, stale_s=None) -> dict:
    """T-1399：数据新鲜度 {data_generated_at, age_seconds, stale}。"""
    if stale_s is None:
        raw = os.environ.get("BUSINESS_VIEW_STALE_S", "").strip()
        try:
            stale_s = int(raw) if raw else DEFAULT_STALE_S
        except ValueError:
            stale_s = DEFAULT_STALE_S
    if not data_generated_at:
        return {"data_generated_at": None, "age_seconds": None, "stale": True}
    ts = _parse_iso_ts(data_generated_at)
    if ts is None:
        return {"data_generated_at": str(data_generated_at), "age_seconds": None, "stale": True}
    now_ts = float(now) if now is not None else time.time()
    age = max(0, int(now_ts - ts))
    return {
        "data_generated_at": str(data_generated_at),
        "age_seconds": age,
        "stale": age > stale_s,
    }


def _last_updated_of(group_cards):
    values = []
    for card in group_cards:
        for key in _TIME_KEYS:
            val = str(card.get(key) or "").strip()
            if val:
                values.append(val)
    if not values:
        return None
    # ISO 时间字符串按字典序即时间序；若混格式再退回时间戳比较
    try:
        return max(values, key=lambda v: (_parse_iso_ts(v) if _parse_iso_ts(v) is not None else float("-inf"), v))
    except Exception:  # noqa: BLE001
        return max(values)


def _group_stage(group_name, group_cards, hive_dir, status_map):
    base = Path(hive_dir) if hive_dir else ROOT_DIR
    disc_path = base / "discovery" / f"{group_name}.md"
    if disc_path.is_file():
        disc = parse_discovery_doc(_read_text(disc_path))
        raw_status = disc.get("status_raw") or disc.get("status")
        if raw_status:
            label = map_discovery_label(raw_status, status_map)
            if label:
                return label
    # 无文档时用卡片阶段（最近更新的一张卡的状态文案），没有则「状态待确认」
    latest = None
    latest_key = None
    for card in group_cards:
        ts = None
        for key in _TIME_KEYS:
            candidate = card.get(key)
            parsed = _parse_iso_ts(candidate)
            if parsed is not None and (ts is None or parsed > ts):
                ts = parsed
        if latest is None or (ts is not None and (latest_key is None or ts > latest_key)):
            latest = card
            latest_key = ts
    if latest is not None:
        state = str(latest.get("state") or "").strip()
        if state:
            label = map_card_state_label(state, status_map)
            if label:
                return label
    return _label(status_map, "unknown", "状态待确认")


def build_overview(cards, hive_dir, status_map=None, now=None) -> dict:
    """T-1399：多组总览（按组聚合阶段 / 阻塞 / 需要您确认 / 最近更新）。"""
    if not isinstance(status_map, dict):
        status_map = load_status_map(status_map)
    cards = [c for c in (cards or []) if isinstance(c, dict)]
    groups = aggregate_groups(cards)
    by_name = {}
    for card in cards:
        name = str(card.get("series") or "").strip()
        if not name:
            continue
        by_name.setdefault(name, []).append(card)

    rows = []
    for g in groups:
        name = g["name"]
        group_cards = by_name.get(name, [])
        needs_you = 0
        for card in group_cards:
            if not _is_blocked(card):
                continue
            raw_reason = str(card.get("blocked_reason") or "").strip()
            _, nu = map_blocked_reason(raw_reason, status_map)
            if nu:
                needs_you += 1
        rows.append({
            "name": name,
            "total": g["total"],
            "done": g["done"],
            "running": g["running"],
            "blocked": g["blocked"],
            "needs_you": needs_you,
            "stage": _group_stage(name, group_cards, hive_dir, status_map),
            "last_updated": _last_updated_of(group_cards),
        })
    rows.sort(key=lambda r: (-r["needs_you"], -r["blocked"], r["name"]))
    return {
        "overview": rows,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


# --------------------------------------------------------------------------- #
# T-1425：分享访问审计只读查询（内部专用）
# --------------------------------------------------------------------------- #
DEFAULT_AUDIT_PATH = Path.home() / ".hive" / "business_share_audit.jsonl"
SHARE_AUDIT_ENV = "HIVE_BUSINESS_SHARE_AUDIT"
AUDIT_VIEW_SCHEMA = "hiveteam.business-audit-view/v1"
AUDIT_EXPORT_SCHEMA = "hiveteam.business-audit-export/v1"
AUDIT_CSV_FIELDS = ("at", "jti", "series", "ok", "reason")
_AUDIT_VIEW_FIELDS = ("at", "jti", "series", "ok", "reason")


def _audit_view_path(audit_path=None) -> Path:
    if audit_path:
        return Path(audit_path)
    env = os.environ.get(SHARE_AUDIT_ENV, "").strip()
    if env:
        return Path(env)
    return DEFAULT_AUDIT_PATH


def read_audit(audit_path=None) -> list:
    """T-1425：只读分享审计 jsonl，返回 list[dict]；缺文件返回 []。

    路径优先级：显式 audit_path > HIVE_BUSINESS_SHARE_AUDIT > ~/.hive/business_share_audit.jsonl。
    坏行/空行跳过，不抛异常（不编造记录）。
    """
    p = _audit_view_path(audit_path)
    if not p.is_file():
        return []
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    items = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            items.append(rec)
    return items


def _parse_audit_ok(ok):
    """把 ok 过滤值归一成 True/False/None；非法值抛 ValueError。"""
    if ok is None or ok == "":
        return None
    if isinstance(ok, bool):
        return ok
    s = str(ok).strip().lower()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no"):
        return False
    raise ValueError("bad_ok")


def _audit_public_item(rec) -> dict:
    item = {}
    for key in _AUDIT_VIEW_FIELDS:
        if key in rec:
            item[key] = rec.get(key)
    if "ok" in item:
        item["ok"] = item.get("ok") is True
    return item


def parse_audit_time(value, end_of_day=False):
    """T-1460：解析审计时间参数/条目 at（ISO 日期或时间），返回 aware datetime 或 None。

    日期（YYYY-MM-DD）：from 取当天 00:00:00，to（end_of_day=True）取当天 23:59:59.999999；
    无时区的 ISO 时间按本机本地时区理解；非法格式返回 None。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    local_tz = datetime.datetime.now().astimezone().tzinfo
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            d = datetime.date.fromisoformat(text)
        except ValueError:
            return None
        if end_of_day:
            return datetime.datetime(d.year, d.month, d.day, 23, 59, 59, 999999,
                                     tzinfo=local_tz)
        return datetime.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=local_tz)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz)
    return dt


def parse_audit_time_range(from_time=None, to_time=None):
    """T-1460：解析 from/to 时间范围（含端点）；非法或 from > to 抛 ValueError('bad_time_range')。"""
    from_raw = str(from_time or "").strip()
    to_raw = str(to_time or "").strip()
    start_dt = parse_audit_time(from_raw) if from_raw else None
    if from_raw and start_dt is None:
        raise ValueError("bad_time_range")
    end_dt = parse_audit_time(to_raw, end_of_day=True) if to_raw else None
    if to_raw and end_dt is None:
        raise ValueError("bad_time_range")
    if start_dt is not None and end_dt is not None and start_dt > end_dt:
        raise ValueError("bad_time_range")
    return start_dt, end_dt


def _audit_filtered_records(series=None, jti=None, ok=None, audit_path=None,
                            series_list=None, from_time=None, to_time=None) -> list:
    ok_filter = _parse_audit_ok(ok)
    series_filter = str(series or "").strip()
    jti_filter = str(jti or "").strip()
    start_dt, end_dt = parse_audit_time_range(from_time, to_time)
    allowed_set = None
    if series_list is not None:
        allowed_set = {str(x).strip() for x in (series_list or []) if str(x).strip()}
    records = read_audit(audit_path)
    filtered = []
    for rec in records:
        rec_series = str(rec.get("series") or "")
        if series_filter and rec_series != series_filter:
            continue
        if allowed_set is not None and rec_series not in allowed_set:
            continue
        if jti_filter and str(rec.get("jti") or "") != jti_filter:
            continue
        if ok_filter is not None and (rec.get("ok") is True) != ok_filter:
            continue
        if start_dt is not None or end_dt is not None:
            at_dt = parse_audit_time(rec.get("at"))
            if at_dt is None:
                continue
            if start_dt is not None and at_dt < start_dt:
                continue
            if end_dt is not None and at_dt > end_dt:
                continue
        filtered.append(rec)
    return filtered


def query_audit(series=None, jti=None, ok=None, limit=50, offset=0, audit_path=None,
                series_list=None, from_time=None, to_time=None) -> dict:
    """T-1425/T-1457/T-1460：过滤 + 分页后的审计视图。

    series_list（T-1457，可选）：series 集合白名单（如租户名下 series），
    与 series 同时给出时取交集（series 为空则仅按 series_list 过滤）。
    from_time/to_time（T-1460，可选）：ISO 时间/日期（含端点，按条目 at 比较）；
    非法或 from > to 抛 ValueError('bad_time_range')。
    返回 {"schema":"hiveteam.business-audit-view/v1","items":[...],"total":N,
          "limit":L,"offset":O}；items 仅白名单字段（不暴露任何令牌/密钥）。
    """
    try:
        lim = int(limit) if limit is not None else 50
    except (TypeError, ValueError):
        lim = 50
    try:
        off = int(offset) if offset is not None else 0
    except (TypeError, ValueError):
        off = 0
    lim = max(1, min(lim, 200))
    off = max(0, off)

    filtered = _audit_filtered_records(
        series=series, jti=jti, ok=ok, audit_path=audit_path,
        series_list=series_list, from_time=from_time, to_time=to_time)
    total = len(filtered)
    page = filtered[off:off + lim]
    items = [_audit_public_item(rec) for rec in page]
    return {
        "schema": AUDIT_VIEW_SCHEMA,
        "items": items,
        "total": total,
        "limit": lim,
        "offset": off,
    }


def export_audit(series=None, jti=None, ok=None, audit_path=None,
                 series_list=None, from_time=None, to_time=None) -> dict:
    """T-1460：导出全部符合条件的审计条目（不分页，白名单字段）。"""
    filtered = _audit_filtered_records(
        series=series, jti=jti, ok=ok, audit_path=audit_path,
        series_list=series_list, from_time=from_time, to_time=to_time)
    items = [_audit_public_item(rec) for rec in filtered]
    return {"schema": AUDIT_EXPORT_SCHEMA, "items": items, "total": len(items)}


def audit_to_csv(items) -> str:
    """T-1460：审计条目转 CSV 文本（表头 at,jti,series,ok,reason，按 CSV 规则转义）。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(list(AUDIT_CSV_FIELDS))
    for it in items or []:
        rec = it if isinstance(it, dict) else {}
        row = []
        for key in AUDIT_CSV_FIELDS:
            val = rec.get(key, "")
            if key == "ok":
                if val is True:
                    val = "true"
                elif val is False:
                    val = "false"
                elif val is None:
                    val = ""
                else:
                    val = str(val).lower()
            elif val is None:
                val = ""
            row.append(str(val))
        writer.writerow(row)
    return buf.getvalue()


AUDIT_CHAIN_SCHEMA = "hiveteam.business-audit-chain/v1"


def canonical_audit_body(rec: dict) -> str:
    """T-1503：哈希链规范 JSON（去 entry_hash/prev_hash，键排序、紧凑分隔符）。"""
    body = {k: v for k, v in (rec or {}).items() if k not in ("entry_hash", "prev_hash")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_audit_entry_hash(prev_hash, rec: dict) -> str:
    raw = f"{prev_hash or ''}{canonical_audit_body(rec)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _audit_has_hash(rec) -> bool:
    return (isinstance(rec, dict) and isinstance(rec.get("entry_hash"), str)
            and bool(rec.get("entry_hash"))
            and isinstance(rec.get("prev_hash"), str))


def verify_audit_chain(series=None, audit_path=None, series_list=None) -> dict:
    """T-1503：重算审计哈希链（只读纯函数）。

    规则：
      * 无哈希字段的旧条目按 legacy 跳过（不计入 checked，不判破链）；
      * 每条带哈希条目要求 prev_hash == 上一条 entry_hash（首条为空串），
        且 entry_hash == sha256(prev_hash + canonical_json(去哈希字段条目))；
      * 篡改条目或删中间行 → ok=False，broken_index 指向首个断裂位置（0 基，
        按过滤范围内的已校验条目计数）；
      * series / series_list 过滤只影响计入 checked 的条目，链条连续性仍按整文件顺序，
        这样删掉别组行导致后续 in-scope 条目 prev_hash 断裂同样能被发现；
      * 无过滤时 checked 为全部带哈希条目数。
    返回 {"schema":"hiveteam.business-audit-chain/v1","ok":bool,"checked":N,
          "broken_index":int|null,"detail":"..."}。
    """
    records = read_audit(audit_path)
    series_filter = str(series or "").strip()
    allowed = None
    if series_list is not None:
        allowed = {str(x).strip() for x in (series_list or []) if str(x).strip()}
    expected_prev = ""
    checked = 0
    broken_index = None
    detail = ""
    for rec in records:
        if not _audit_has_hash(rec):
            continue  # legacy 旧条目：跳过
        stored_prev = rec.get("prev_hash") or ""
        stored_hash = str(rec.get("entry_hash") or "")
        in_scope = True
        rec_series = str(rec.get("series") or "")
        if series_filter and rec_series != series_filter:
            in_scope = False
        if allowed is not None and rec_series not in allowed:
            in_scope = False
        mismatch = ""
        if stored_prev != expected_prev:
            mismatch = "prev_hash 不与上一条 entry_hash 衔接（可能删行或乱序）"
        elif compute_audit_entry_hash(stored_prev, rec) != stored_hash:
            mismatch = "entry_hash 重算不符（条目内容被篡改）"
        if mismatch and broken_index is None:
            # 任何断裂都判红（即便断在别的组，也说明日志被改过/删过行）；
            # broken_index 按当前已计入的条目数定位，断裂条本身计入 checked。
            broken_index = checked
            detail = f"第 {checked} 条断裂：{mismatch}"
        if in_scope or mismatch:
            checked += 1
        expected_prev = stored_hash
    ok = broken_index is None
    if ok:
        detail = f"哈希链完整（已校验 {checked} 条，legacy 跳过）"
    return {
        "schema": AUDIT_CHAIN_SCHEMA,
        "ok": ok,
        "checked": checked,
        "broken_index": broken_index,
        "detail": detail,
    }


HISTORY_DIFF_SCHEMA = "hiveteam.business-history-diff/v1"
_HISTORY_METRICS_RE = re.compile(r"<!--\s*hiveteam\.history\.metrics/v1\s*(\{.*?\})\s*-->", re.S)


def parse_history_metrics(markdown: str) -> dict:
    """T-1566：从归档周报 Markdown 解析进度指标（优先内嵌 metrics 注释，回退段落解析）。"""
    text = str(markdown or "")
    metrics = None
    m = _HISTORY_METRICS_RE.search(text)
    if m:
        try:
            data = json.loads(m.group(1))
            if isinstance(data, dict):
                metrics = data
        except ValueError:
            metrics = None
    if metrics is None:
        # 回退：解析「二、已经能用什么」「三、卡在等谁」文本段
        def _section(title):
            start = text.find(title)
            if start < 0:
                return ""
            rest = text[start + len(title):]
            stop = re.search(r"\n[一二三四五六七八九十]+、", rest)
            return rest[:stop.start()] if stop else rest

        ready = [ln for ln in _section("二、已经能用什么").splitlines()
                 if ln.startswith("- ") and ln.strip() != "- 暂无"]
        blocked = [ln for ln in _section("三、卡在等谁").splitlines()
                   if ln.startswith("- ") and ln.strip() != "- 暂无"]
        demo_covered = sum(1 for ln in ready if "demo:" in ln and "demo: 暂无" not in ln)
        metrics = {
            "total": len(ready) + len(blocked),
            "done": len(ready),
            "blocked": len(blocked),
            "demo_covered": demo_covered,
            "done_ids": sorted(set(re.findall(r"T-\d{4}", "\n".join(ready)))),
        }
    result = {"total": 0, "done": 0, "blocked": 0, "demo_covered": 0, "done_ids": []}
    for key in ("total", "done", "blocked", "demo_covered"):
        try:
            result[key] = int(metrics.get(key) or 0)
        except (TypeError, ValueError):
            result[key] = 0
    ids = metrics.get("done_ids")
    result["done_ids"] = sorted({str(x) for x in ids if re.fullmatch(r"T-\d{4}", str(x))}) \
        if isinstance(ids, list) else []
    result["demo_ratio"] = round(result["demo_covered"] / result["done"], 4) \
        if result["done"] else 0.0
    return result


def diff_report_weeks(series, from_week, to_week, reports_dir=None) -> dict:
    """T-1566：对比两份归档周报；缺周抛 ValueError('history_not_found')。"""
    name = str(series or "").strip()
    w_from = str(from_week or "").strip()
    w_to = str(to_week or "").strip()
    if not REPORT_WEEK_RE.fullmatch(w_from) or not REPORT_WEEK_RE.fullmatch(w_to):
        raise ValueError("bad_week")
    first = read_report_week(name, w_from, reports_dir)
    second = read_report_week(name, w_to, reports_dir)
    if first is None or second is None:
        raise ValueError("history_not_found")
    m_from = parse_history_metrics(first)
    m_to = parse_history_metrics(second)
    new_done = sorted(set(m_to["done_ids"]) - set(m_from["done_ids"]))
    return {
        "schema": HISTORY_DIFF_SCHEMA,
        "series": name,
        "from": w_from,
        "to": w_to,
        "from_metrics": m_from,
        "to_metrics": m_to,
        "delta": {
            "total": m_to["total"] - m_from["total"],
            "done": m_to["done"] - m_from["done"],
            "blocked": m_to["blocked"] - m_from["blocked"],
            "demo_ratio": round(m_to["demo_ratio"] - m_from["demo_ratio"], 4),
        },
        "new_done_ids": new_done,
    }


AUDIT_STATS_SCHEMA = "hiveteam.business-audit-stats/v1"
AUDIT_STATS_TOP_N = 10


def audit_stats_series(series, days=7, audit_path=None, now=None) -> dict:
    """T-1568：按 series 聚合近 N 天分享访问审计失败原因统计（只读纯函数）。"""
    try:
        days_val = int(days)
    except (TypeError, ValueError):
        raise ValueError("bad_days")
    if days_val < 1 or days_val > 365:
        raise ValueError("bad_days")
    name = str(series or "").strip()
    import datetime as _dt
    end_dt = _health_now(now)
    start_dt = end_dt - _dt.timedelta(days=days_val)
    total = ok_n = failed_n = 0
    reasons = {}
    for rec in read_audit(audit_path):
        if str(rec.get("series") or "") != name:
            continue
        at_dt = parse_audit_time(rec.get("at"))
        if at_dt is None or at_dt < start_dt or at_dt > end_dt:
            continue
        total += 1
        if rec.get("ok") is True:
            ok_n += 1
        else:
            failed_n += 1
            reason = str(rec.get("reason") or "").strip() or "unknown"
            reasons[reason] = reasons.get(reason, 0) + 1
    ordered = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:AUDIT_STATS_TOP_N]
    return {
        "schema": AUDIT_STATS_SCHEMA,
        "series": name,
        "days": days_val,
        "window_from": start_dt.isoformat(timespec="seconds"),
        "window_to": end_dt.isoformat(timespec="seconds"),
        "total": total,
        "ok": ok_n,
        "failed": failed_n,
        "by_reason": dict(ordered),
        "top_reasons": [{"reason": r, "count": c} for r, c in ordered],
    }


SUBSCRIPTIONS_VIEW_SCHEMA = "hiveteam.business-subscriptions/v1"


def mask_target(channel, target) -> str:
    """T-1507：订阅目标脱敏（绝不回原文）。

    * email：保留首 1-2 字符与域名（ab***@example.com）；
    * webhook：只显示 scheme://host，路径/查询串统一 /***；
    * 其它：前 4 后 4（长度 ≤ 8 直接 ***）。
    """
    text = str(target or "").strip()
    if not text:
        return ""
    ch = str(channel or "").strip().lower()
    if ch == "webhook" or text.lower().startswith(("http://", "https://")):
        try:
            parsed = urlparse(text)
        except Exception:  # noqa: BLE001
            return "***"
        host = parsed.hostname or ""
        if not host:
            return "***"
        return f"{parsed.scheme or 'webhook'}://{host}/***"
    if ch == "email" or ("@" in text and "://" not in text):
        local, _, domain = text.partition("@")
        if not domain:
            return "***"
        keep = local[:2] if len(local) >= 2 else local[:1]
        return f"{keep}***@{domain}"
    if len(text) > 8:
        return text[:4] + "***" + text[-4:]
    return "***"


SUBSCRIPTION_CHANNELS = ("webhook", "email", "dingtalk", "wecom", "sms")
SUBSCRIPTION_WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")


def list_business_subscriptions(series, subs_path=None, channel=None, week=None,
                                q=None) -> dict:
    """T-1507/T-1563：只读订阅清单（按 series 过滤；target 一律脱敏，绝不回原文/secret）。

    T-1563 可选筛选：channel（精确，大小写不敏感）、week（YYYY-WNN）、
    q（对已脱敏字段做子串匹配，绝不回查原文 target）；返回 total 字段；
    非法 channel / week 抛 ValueError('bad_channel'|'bad_week')。
    """
    name = str(series or "").strip()
    channel_filter = "" if channel is None else str(channel).strip().lower()
    if channel_filter and channel_filter not in SUBSCRIPTION_CHANNELS:
        raise ValueError("bad_channel")
    week_filter = "" if week is None else str(week).strip()
    if week_filter and not SUBSCRIPTION_WEEK_RE.fullmatch(week_filter):
        raise ValueError("bad_week")
    q_filter = "" if q is None else str(q).strip().lower()
    rows = []
    try:
        import business_notify as _bn
        data = _bn.load_subscriptions(subs_path)
    except Exception:  # noqa: BLE001 - 台账缺失/坏文件按空清单返回
        data = {"subscriptions": []}
    for item in (data.get("subscriptions") or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("series") or "") != name:
            continue
        row = {
            "series": name,
            "channel": str(item.get("channel") or ""),
            "target_masked": mask_target(item.get("channel"), item.get("target")),
            "week": str(item.get("week") or ""),
            "created_at": str(item.get("created_at") or ""),
        }
        if channel_filter and row["channel"].lower() != channel_filter:
            continue
        if week_filter and row["week"] != week_filter:
            continue
        if q_filter:
            haystack = " ".join(str(row.get(k) or "") for k in
                                ("channel", "week", "target_masked", "created_at")).lower()
            if q_filter not in haystack:
                continue
        rows.append(row)
    return {"schema": SUBSCRIPTIONS_VIEW_SCHEMA, "series": name,
            "total": len(rows), "subscriptions": rows}


SHARE_STATS_SCHEMA = "hiveteam.business-share-stats/v1"
SHARE_STATS_MAX_JTI = 20


def share_stats_series(series, audit_path=None) -> dict:
    """T-1464：按 series 聚合分享访问审计（只读、纯函数）。

    返回 schema hiveteam.business-share-stats/v1：
      {"series","total","ok","failed","by_reason":{reason:count},
       "by_jti":[{"jti","count","ok","failed","last_at"}],"last_at":ISO|null}
    规则：
      * 缺文件/无记录 → 全 0 / null / 空数组（200）；坏行由 read_audit 跳过；
      * by_reason 仅统计失败条目（reason 缺失记 "unknown"）；
      * by_jti 忽略空 jti，按 count 倒序（并列按 jti 升序），最多返回前 20 条；
      * last_at 取可解析 `at` 中最新一条的原始字符串。
    """
    name = str(series or "").strip()
    records = read_audit(audit_path)
    total = 0
    ok_n = 0
    failed_n = 0
    by_reason = {}
    by_jti = {}
    last_dt = None
    last_at = None
    for rec in records:
        if str(rec.get("series") or "") != name:
            continue
        total += 1
        is_ok = rec.get("ok") is True
        at_raw = str(rec.get("at") or "").strip() or None
        at_dt = parse_audit_time(at_raw) if at_raw else None
        if at_dt is not None and (last_dt is None or at_dt > last_dt):
            last_dt = at_dt
            last_at = at_raw
        if is_ok:
            ok_n += 1
        else:
            failed_n += 1
            reason = str(rec.get("reason") or "").strip() or "unknown"
            by_reason[reason] = by_reason.get(reason, 0) + 1
        jti = str(rec.get("jti") or "").strip()
        if jti:
            slot = by_jti.get(jti)
            if slot is None:
                slot = {"jti": jti, "count": 0, "ok": 0, "failed": 0,
                        "last_at": None, "_last_dt": None}
                by_jti[jti] = slot
            slot["count"] += 1
            if is_ok:
                slot["ok"] += 1
            else:
                slot["failed"] += 1
            if at_dt is not None and (slot["_last_dt"] is None or at_dt > slot["_last_dt"]):
                slot["_last_dt"] = at_dt
                slot["last_at"] = at_raw
    jti_list = []
    for slot in sorted(by_jti.values(), key=lambda x: (-x["count"], x["jti"]))[:SHARE_STATS_MAX_JTI]:
        jti_list.append({
            "jti": slot["jti"], "count": slot["count"], "ok": slot["ok"],
            "failed": slot["failed"], "last_at": slot["last_at"],
        })
    return {
        "schema": SHARE_STATS_SCHEMA,
        "series": name,
        "total": total,
        "ok": ok_n,
        "failed": failed_n,
        "by_reason": dict(sorted(by_reason.items())),
        "by_jti": jti_list,
        "last_at": last_at,
    }


# --------------------------------------------------------------------------- #
# T-1429：业务健康度指标（纯只读、分母 0/字段缺失一律 null，不造数）
# --------------------------------------------------------------------------- #
METRICS_SCHEMA = "hiveteam.business-metrics/v1"
_METRIC_DURATION_KEYS = ("duration_s", "lead_seconds", "done_seconds")


def _metric_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _metric_duration(card):
    if not isinstance(card, dict):
        return None
    for key in _METRIC_DURATION_KEYS:
        val = _metric_number(card.get(key))
        if val is not None and val >= 0:
            return val
    # 投影后的卡片通常不带 duration_s/lead_seconds，但保留 created/finished_at：
    # 两者都存在且先后合理时按真实时间差计（仍不估算，缺任一端返回 None）。
    start_dt = _metric_parse_dt(card.get("created"))
    end_dt = _metric_parse_dt(card.get("finished_at"))
    if start_dt is not None and end_dt is not None:
        delta = (end_dt - start_dt).total_seconds()
        if delta >= 0:
            return delta
    return None


def _metric_parse_dt(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def load_signed_at(hive_dir, series):
    """T-1429：读 discovery/<series>.sign.json 的签字事件时间（最新 action=sign 的 at）。

    缺文件/坏 JSON/无有效 at → None，不编造。
    """
    name = str(series or "").strip()
    if not name or not hive_dir:
        return None
    path = Path(hive_dir) / "discovery" / f"{name}.sign.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    events = data.get("events") if isinstance(data.get("events"), list) else []
    last_sign = None
    last_any = None
    for ev in events:
        if not isinstance(ev, dict):
            continue
        at = ev.get("at")
        if _metric_parse_dt(at) is None:
            continue
        last_any = str(at).strip()
        if str(ev.get("action") or "").strip().lower() == "sign":
            last_sign = str(at).strip()
    return last_sign or last_any


def compute_metrics(data) -> dict:
    """T-1429：按业务视图 payload / 卡片数据计算健康度指标（纯函数）。

    输出 schema hiveteam.business-metrics/v1：
      series, cards_total, done, blocked, demo_covered_done, demo_coverage,
      avg_done_seconds, stale_signed_days

    规则：
      * demo_coverage = demo_covered_done / done（done==0 → None，保留 4 位小数）；
      * avg_done_seconds 取卡数据已有 duration_s/lead_seconds（无 → None，不估算）；
      * stale_signed_days 由签字时间 signed_at/discovery.signed_at 与 now（缺省当前时间）
        计算整天数；签字时间缺失 → None；
      * 不造数、不改入参。

    data 可为 `build_business_view` 的 payload（含 ready/pending_demo/blocked/task_count，
    可选 signed_at），也可带 `cards`（list 或 id→card dict）以使用卡片上的时长字段。
    """
    data = data if isinstance(data, dict) else {}
    series = str(data.get("series") or data.get("group") or "").strip() or None

    cards_raw = data.get("cards")
    cards = None
    if isinstance(cards_raw, dict):
        cards = [c for c in cards_raw.values() if isinstance(c, dict)]
    elif isinstance(cards_raw, list):
        cards = [c for c in cards_raw if isinstance(c, dict)]
    if cards is not None and series:
        cards = [c for c in cards
                 if not str(c.get("series") or "").strip()
                 or str(c.get("series") or "").strip() == series]

    if cards is not None:
        cards_total = len(cards)
        done_cards = []
        blocked = 0
        demo_covered_done = 0
        for card in cards:
            state = str(card.get("state") or "").strip().lower()
            if _is_blocked(card):
                blocked += 1
            if state in _DELIVERED_STATES:
                done_cards.append(card)
                raw_demo = str(card.get("demo_ref") or "").strip()
                if raw_demo and classify_demo_ref(raw_demo).get("shape_ok"):
                    demo_covered_done += 1
        done = len(done_cards)
        durations = [d for d in (_metric_duration(c) for c in done_cards) if d is not None]
    else:
        ready = data.get("ready") if isinstance(data.get("ready"), list) else None
        pending = data.get("pending_demo") if isinstance(data.get("pending_demo"), list) else None
        blocked_list = data.get("blocked") if isinstance(data.get("blocked"), list) else None
        done_items = []
        if ready is not None or pending is not None:
            done_items = [i for i in list(ready or []) + list(pending or []) if isinstance(i, dict)]
            done = len(done_items)
            demo_covered_done = sum(1 for i in (ready or []) if isinstance(i, dict))
        else:
            done_num = _metric_number(data.get("done"))
            done = int(done_num) if done_num is not None and done_num >= 0 else 0
            demo_num = _metric_number(data.get("demo_covered_done"))
            demo_covered_done = int(demo_num) if demo_num is not None and demo_num >= 0 else 0
        if blocked_list is not None:
            blocked = sum(1 for b in blocked_list if isinstance(b, dict))
        else:
            blocked_num = _metric_number(data.get("blocked"))
            blocked = int(blocked_num) if blocked_num is not None and blocked_num >= 0 else 0
        task_count_num = _metric_number(data.get("task_count"))
        if task_count_num is not None and task_count_num >= 0:
            cards_total = int(task_count_num)
        else:
            ids = set()
            for lst in (ready or [], pending or [], blocked_list or []):
                for it in lst:
                    if isinstance(it, dict) and it.get("id"):
                        ids.add(str(it.get("id")))
            cards_total = len(ids) if ids else max(done, blocked) if (done or blocked) else 0
        durations = [d for d in (_metric_duration(c) for c in done_items) if d is not None]
        if not durations and isinstance(data.get("durations"), list):
            durations = [d for d in (_metric_number(v) for v in data["durations"])
                         if d is not None and d >= 0]

    demo_coverage = None
    if done > 0:
        demo_coverage = round(demo_covered_done / done, 4)

    avg_done_seconds = None
    if durations:
        avg_done_seconds = round(sum(durations) / len(durations), 2)

    signed_at = data.get("signed_at")
    if not signed_at and isinstance(data.get("discovery"), dict):
        signed_at = data["discovery"].get("signed_at")
    stale_signed_days = None
    sign_dt = _metric_parse_dt(signed_at)
    if sign_dt is not None:
        now_raw = data.get("now") or data.get("today")
        now_dt = _metric_parse_dt(now_raw) if now_raw else datetime.datetime.now(datetime.timezone.utc)
        if now_dt is not None:
            stale_signed_days = max(0, int((now_dt - sign_dt).total_seconds() // 86400))

    return {
        "schema": METRICS_SCHEMA,
        "series": series,
        "cards_total": cards_total,
        "done": done,
        "blocked": blocked,
        "demo_covered_done": demo_covered_done,
        "demo_coverage": demo_coverage,
        "avg_done_seconds": avg_done_seconds,
        "stale_signed_days": stale_signed_days,
    }


# --------------------------------------------------------------------------- #
# 外部投影（T-1397）：外部分享只留业务语言，不暴露工程字段
# --------------------------------------------------------------------------- #
def _external_ready_item(item: dict) -> dict:
    out = {
        "id": _safe(item.get("id")),
        "title": _safe(item.get("title")),
        "status": _safe(item.get("status")),
        "status_label": _safe(item.get("status_label")),
        "demo_ref": _safe(item.get("demo_ref")),
        "acceptor": _safe(item.get("acceptor")),
    }
    # 后续卡扩展的业务字段（有则保留，均为业务语言 / 已脱敏）
    for key in ("message", "demo_status", "demo_ref_invalid"):
        if key in item:
            out[key] = item.get(key)
    return out


BUSINESS_CARD_SCHEMA = "hiveteam.business-card/v1"


def business_card_detail(cards, series, card_id, status_map=None) -> dict | None:
    """T-1463：外部安全的卡片详情（只读纯函数）。

    仅返回 id/series/title/state_label/business_outcome/demo_ref/demo_status/updated_at；
    title 用业务口径（business_outcome 优先，不泄露内部工程标题）；不返回 state /
    blocked_reason / card_title / owner / paths 等工程字段；找不到匹配 series+id → None。
    """
    name = str(series or "").strip()
    tid = str(card_id or "").strip()
    if not name or not tid:
        return None
    if not isinstance(status_map, dict):
        status_map = load_status_map(status_map)
    hit = None
    for c in cards or []:
        if not isinstance(c, dict):
            continue
        if (str(c.get("id") or "").strip() == tid
                and str(c.get("series") or "").strip() == name):
            hit = c
            break
    if hit is None:
        return None
    state = str(hit.get("state") or "").strip().lower()
    if state in _BLOCKING_STATES:
        state_label, _ = map_blocked_reason(hit.get("blocked_reason"), status_map)
    else:
        state_label = map_card_state_label(state, status_map)
    raw_demo = str(hit.get("demo_ref") or "").strip()
    ds = classify_demo_ref(raw_demo)
    return {
        "id": _safe(hit.get("id")),
        "series": _safe(name),
        "title": _safe(hit.get("business_outcome") or hit.get("title")),
        "state_label": _safe(state_label),
        "business_outcome": _safe(hit.get("business_outcome")),
        "demo_ref": _safe(raw_demo),
        "demo_status": {"kind": ds.get("kind") or "empty",
                        "shape_ok": bool(ds.get("shape_ok"))},
        "updated_at": _safe(hit.get("updated_at") or hit.get("finished_at") or ""),
    }


BUSINESS_CARDS_SCHEMA = "hiveteam.business-cards/v1"
CARDS_MAX_LIMIT = 100


def list_business_cards(cards, series, state=None, q=None, limit=20, offset=0,
                        status_map=None) -> dict:
    """T-1509：业务卡片搜索/筛选/分页（只读纯函数，外部安全字段）。

    每条字段与 T-1463 business_card_detail 同一安全集：
    id/series/title/state_label/business_outcome/demo_ref/demo_status/updated_at；
    state 按外部状态文案（state_label，大小写不敏感）过滤；
    q 匹配业务口径 title 与 business_outcome（大小写不敏感）；
    排序：updated_at 倒序、id 倒序，再 offset/limit 分页。
    """
    name = str(series or "").strip()
    if not isinstance(status_map, dict):
        status_map = load_status_map(status_map)
    state_filter = str(state or "").strip().lower()
    keyword = str(q or "").strip().lower()
    items = []
    for c in cards or []:
        if not isinstance(c, dict):
            continue
        if str(c.get("series") or "").strip() != name:
            continue
        detail = business_card_detail([c], name, str(c.get("id") or ""), status_map)
        if detail is None:
            continue
        if not str(detail.get("business_outcome") or "").strip():
            # T-1509：无业务结果时不回落到工程标题，避免泄露内部工程字段
            detail["title"] = ""
        if state_filter and str(detail.get("state_label") or "").strip().lower() != state_filter:
            continue
        if keyword:
            hay = (str(detail.get("title") or "") + "\n" +
                   str(detail.get("business_outcome") or "")).lower()
            if keyword not in hay:
                continue
        items.append(detail)
    items.sort(key=lambda d: (str(d.get("updated_at") or ""), str(d.get("id") or "")),
               reverse=True)
    total = len(items)
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = 20
    try:
        off = int(offset)
    except (TypeError, ValueError):
        off = 0
    page = items[off:off + lim] if lim > 0 and off >= 0 else []
    return {
        "schema": BUSINESS_CARDS_SCHEMA,
        "series": name,
        "total": total,
        "limit": lim,
        "offset": off,
        "cards": page,
    }


CARDS_CSV_FIELDS = ("id", "series", "title", "state_label", "business_outcome",
                    "demo_ref", "demo_status", "updated_at")


def cards_to_csv(items) -> str:
    """T-1565：把外部安全字段卡片列表转 CSV（逗号/换行/UTF-8 正确转义）。"""
    import csv
    import io
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CARDS_CSV_FIELDS)
    for item in items or []:
        if not isinstance(item, dict):
            continue
        writer.writerow([str(item.get(k) or "") for k in CARDS_CSV_FIELDS])
    return buf.getvalue()


def _external_blocked_item(item: dict) -> dict:
    return {
        "id": _safe(item.get("id")),
        # 外部分享优先给业务标题，避免工程任务标题外泄
        "title": _safe(item.get("biz_title") or item.get("title")),
        "business_reason": _safe(item.get("business_reason")),
        "reason_text": _safe(item.get("reason_text")),
        "needs_you": bool(item.get("needs_you")),
        "needs_you_label": _safe(item.get("needs_you_label")),
    }


def external_projection(payload: dict) -> dict:
    """T-1397：把 build_business_view 的输出裁剪成外部可见投影（纯函数）。

    只保留业务语言字段：去掉 ready / pending_demo 的 state、card_title、owner 等
    工程字段，去掉 blocked 的 state、blocked_reason 原文，以及 discovery.ref 等
    内部路径；其余已脱敏的业务结构（validating / out_of_scope / changes /
    groups / pending_demo 等）保留，并标记 share.mode=external。
    """
    if not isinstance(payload, dict):
        return {}
    disc = payload.get("discovery") if isinstance(payload.get("discovery"), dict) else {}
    external_disc = {
        "present": bool(disc.get("present")),
        "status": disc.get("status") or "",
        "status_raw": _safe(disc.get("status_raw")),
        "status_label": disc.get("status_label"),
        "owner_sign": disc.get("owner_sign"),
    }

    out = {
        "generated_at": payload.get("generated_at"),
        "series": payload.get("series"),
        "group": payload.get("group"),
        "groups": payload.get("groups") or [],
        "task_count": payload.get("task_count"),
        "discovery": external_disc,
        "validating": payload.get("validating") or {},
        "ready": [_external_ready_item(x) for x in (payload.get("ready") or [])
                  if isinstance(x, dict)],
        "pending_demo": [_external_ready_item(x) for x in (payload.get("pending_demo") or [])
                         if isinstance(x, dict)],
        "blocked": [_external_blocked_item(x) for x in (payload.get("blocked") or [])
                    if isinstance(x, dict)],
        "out_of_scope": list(payload.get("out_of_scope") or []),
        "out_of_scope_label": payload.get("out_of_scope_label"),
        "changes": payload.get("changes") or [],
        "changes_label": payload.get("changes_label"),
        "what_validating": payload.get("what_validating"),
        "what_ready": payload.get("what_ready") or [],
        "what_blocked": payload.get("what_blocked") or [],
        "missing_documents": [],  # 内部文档路径不外泄
        "empty": bool(payload.get("empty")),
    }
    # 后续卡新增的业务友好字段（有则透传）
    for key in ("freshness", "glossary", "stakeholders", "compliance_redlines",
                "data_quirks", "memory_ignored"):
        if key in payload:
            out[key] = payload.get(key)
    meta_in = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    out["meta"] = {"data_generated_at": meta_in.get("data_generated_at")}
    out["share"] = {"mode": "external", "series": out.get("series") or out.get("group") or ""}
    return out


# --------------------------------------------------------------------------- #
# T-1400：业务周报 Markdown（与 docs/业务视图.md §7 手工模板同口径）
# --------------------------------------------------------------------------- #
def render_report_markdown(view, today=None) -> str:
    """把 build_business_view 的结果渲染成业务周报 Markdown（纯函数、已脱敏数据）。"""
    view = view if isinstance(view, dict) else {}
    group = _safe(view.get("group") or view.get("series")) or "未命名组"
    day = str(today or time.strftime("%Y-%m-%d"))
    lines = [f"【{group} 业务进展 · {day}】", ""]

    v = view.get("validating") if isinstance(view.get("validating"), dict) else {}
    lines.append("一、正在验证什么")
    lines.append("- 假设：" + (_safe(v.get("hypothesis")) or "暂无"))
    lines.append("- 实验：" + (_safe(v.get("experiment")) or "暂无") +
                 "（阶段：" + (_safe(v.get("stage")) or "暂无") + "）")
    lines.append("")

    lines.append("二、已经能用什么")
    ready = view.get("ready") or []
    if ready:
        for r in ready:
            if not isinstance(r, dict):
                continue
            title = _safe(r.get("title") or r.get("business_title")) or "暂无"
            demo = _safe(r.get("demo_ref")) or "暂无"
            acc = _safe(r.get("acceptor")) or "暂无"
            lines.append(f"- {title}（demo: {demo}，验收人：{acc}）")
    else:
        lines.append("- 暂无")
    lines.append("")

    lines.append("三、卡在等谁")
    blocked = [b for b in (view.get("blocked") or []) if isinstance(b, dict)]
    # needs_you 置顶（稳定排序保持原有相对顺序）
    blocked.sort(key=lambda b: 0 if b.get("needs_you") else 1)
    if blocked:
        for b in blocked:
            reason = _safe(b.get("business_reason") or b.get("reason_text")) or "状态待确认"
            if b.get("needs_you"):
                label = _safe(b.get("needs_you_label")) or "需要您确认"
                lines.append(f"- {reason} —— {label}")
            else:
                lines.append(f"- {reason}")
    else:
        lines.append("- 暂无")
    lines.append("")

    lines.append("四、本阶段明确不做")
    scope = [_safe(x) for x in (view.get("out_of_scope") or []) if _safe(x)]
    if scope:
        for item in scope:
            lines.append(f"- {item}")
    else:
        lines.append("- 暂无")
    lines.append("")

    lines.append("五、最近调整")
    changes = [c for c in (view.get("changes") or []) if isinstance(c, dict)]
    if changes:
        for c in changes:
            date = _safe(c.get("日期") or c.get("date")) or "暂无"
            change = _safe(c.get("变化") or c.get("change")) or "暂无"
            reason = _safe(c.get("原因") or c.get("reason")) or "暂无"
            impact = _safe(c.get("影响") or c.get("impact")) or "暂无"
            lines.append(f"- {date}：{change}（原因：{reason}；影响：{impact}）")
    else:
        lines.append("- 暂无")
    return "\n".join(lines) + "\n"


__all__ = [
    "DEFAULT_STATUS_MAP_PATH",
    "load_status_map",
    "normalize_discovery_status",
    "parse_discovery_doc",
    "parse_plan_doc",
    "split_list_items",
    "map_discovery_label",
    "map_card_state_label",
    "map_blocked_reason",
    "aggregate_groups",
    "build_business_view",
    "build_overview",
    "build_freshness",
    "external_projection",
    "render_report_markdown",
    "classify_demo_ref",
    "DEFAULT_TENANTS_PATH",
    "load_tenants",
    "TENANTS_VIEW_SCHEMA",
    "tenants_view",
    "find_tenant",
    "tenant_for_series",
    "filter_by_tenant",
    "tenant_series",
    "resolve_tenant_scope",
    "DEFAULT_REPORTS_DIR",
    "REPORTS_DIR_ENV",
    "HISTORY_SCHEMA",
    "resolve_reports_dir",
    "write_report_archive",
    "list_report_weeks",
    "read_report_week",
    "HEALTH_SCHEMA",
    "SNAPSHOT_LEDGER_ENV",
    "resolve_snapshot_ledger_path",
    "check_business_health",
    "BUSINESS_CARD_SCHEMA",
    "business_card_detail",
    "DEFAULT_AUDIT_PATH",
    "read_audit",
    "query_audit",
    "AUDIT_EXPORT_SCHEMA",
    "parse_audit_time",
    "parse_audit_time_range",
    "export_audit",
    "audit_to_csv",
    "SHARE_STATS_SCHEMA",
    "share_stats_series",
    "METRICS_SCHEMA",
    "load_signed_at",
    "compute_metrics",
]