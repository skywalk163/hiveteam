#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按业务组（series）只读分享令牌（T-1396）。

给「客户只读链接」用：按业务组签发只看这一组的只读凭证，可设有效期、可撤销、可审计。
与 `scripts/guest_token.py`（单卡令牌 `hk_`）互不影响。

契约（跨卡唯一口径，不许改）
- 令牌格式：`bs_<b64url(payload_json)>.<b64url(hmac_sha256)>`
- payload：{"kid":"bs1","role":"reader","series":"<组>","iat":<unix>,"exp":<unix>,
  "jti":"<随机 id>","label":"<可选说明>"}
  * role 只能是 reader；series 必须符合 `[a-z0-9][a-z0-9-]{0,31}`
- 密钥优先级：HIVE_BUSINESS_SHARE_SECRET > HIVE_BUSINESS_SHARE_SECRET_FILE 文件内容
  > ~/.hive/business_share_secret；都没有就报错（绝不内置默认密钥）
- TTL：默认 10080 分钟（7 天），上限 43200 分钟（30 天）；≤0 / 非整数拒绝
- 台账：HIVE_BUSINESS_SHARE_LEDGER 或 ~/.hive/business_shares.json
  {"schema":"hiveteam.business-shares/v1","shares":[{"jti","series","label","iat","exp",
   "revoked_at","revoked_by"}]}
- 审计：HIVE_BUSINESS_SHARE_AUDIT 或 ~/.hive/business_share_audit.jsonl，
  每行 {"at","jti","series","ok","reason"}（verify 成功 / 失败都记）

纯标准库；只读不写业务数据。
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import hmac
import math
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

PREFIX = "bs_"
KID = "bs1"
ROLE = "reader"
DEFAULT_MINUTES = 10080
MAX_MINUTES = 43200
SCHEMA = "hiveteam.business-shares/v1"
SERIES_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

SECRET_ENV = "HIVE_BUSINESS_SHARE_SECRET"
SECRET_FILE_ENV = "HIVE_BUSINESS_SHARE_SECRET_FILE"
LEDGER_ENV = "HIVE_BUSINESS_SHARE_LEDGER"
AUDIT_ENV = "HIVE_BUSINESS_SHARE_AUDIT"
REVOKED_ENV = "HIVE_BUSINESS_REVOKED"
RATE_LIMIT_ENV = "HIVE_BUSINESS_SHARE_RATE_LIMIT"
RATE_WINDOW_SECONDS = 60
NOW_ENV = "HIVE_BUSINESS_NOW"
DEFAULT_SECRET_PATH = Path.home() / ".hive" / "business_share_secret"
DEFAULT_LEDGER_PATH = Path.home() / ".hive" / "business_shares.json"
DEFAULT_AUDIT_PATH = Path.home() / ".hive" / "business_share_audit.jsonl"
DEFAULT_REVOKED_PATH = Path.home() / ".hive" / "business_revoked.json"

# 失败原因码（契约规定，不许改）
REASONS = ("bad_format", "bad_signature", "expired", "revoked", "bad_role", "bad_series", "no_secret")


class BusinessShareError(ValueError):
    """令牌 / 配置 / 台账有问题；调用方应据此拒绝，不兜底放行。"""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        msg = f"{reason}: {detail}" if detail else reason
        super().__init__(msg)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _now_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def valid_series(series) -> bool:
    return isinstance(series, str) and bool(SERIES_RE.fullmatch(series))


# --------------------------------------------------------------------------- #
# 密钥
# --------------------------------------------------------------------------- #
def _check_secret_bytes(raw: bytes, source: str) -> bytes:
    raw = raw.strip()
    if len(raw) < 16:
        raise BusinessShareError("no_secret", f"{source} 太短（至少 16 字节），拒绝使用弱密钥")
    return raw


def load_secret(env: dict | None = None, secret=None) -> bytes:
    """取签名密钥：显式 secret > 环境变量 > 文件环境变量 > ~/.hive 默认文件。

    取不到就抛 BusinessShareError("no_secret")，绝不返回默认密钥。
    """
    if secret is not None:
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        return _check_secret_bytes(bytes(secret), "传入的 secret")
    env = os.environ if env is None else env
    raw = (env.get(SECRET_ENV) or "").strip()
    if raw:
        return _check_secret_bytes(raw.encode("utf-8"), SECRET_ENV)
    file_env = (env.get(SECRET_FILE_ENV) or "").strip()
    if file_env:
        p = Path(file_env)
        if not p.is_file():
            raise BusinessShareError("no_secret", f"{SECRET_FILE_ENV} 指向的文件不存在：{p}")
        return _check_secret_bytes(p.read_bytes(), str(p))
    if DEFAULT_SECRET_PATH.is_file():
        return _check_secret_bytes(DEFAULT_SECRET_PATH.read_bytes(), str(DEFAULT_SECRET_PATH))
    raise BusinessShareError(
        "no_secret",
        f"没有业务分享密钥：export {SECRET_ENV}=<随机串>，或设置 {SECRET_FILE_ENV}，"
        f"或运行 `python scripts/business_share.py init-secret` 生成 {DEFAULT_SECRET_PATH}。"
        "没有密钥就不铸令牌，也不会用默认密钥凑一个。",
    )


def init_secret(path: Path | str = DEFAULT_SECRET_PATH) -> Path:
    """生成 32 字节随机密钥（hex），权限 0600；已存在不覆盖。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise BusinessShareError("secret_exists", f"{path} 已存在，不覆盖；要换密钥请先手动删除")
    path.write_bytes(secrets.token_hex(32).encode("ascii"))
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return path


# --------------------------------------------------------------------------- #
# 台账 / 审计
# --------------------------------------------------------------------------- #
def _ledger_path(ledger_path=None) -> Path:
    if ledger_path:
        return Path(ledger_path)
    env = (os.environ.get(LEDGER_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_LEDGER_PATH


def _audit_path(audit_path=None) -> Path:
    if audit_path:
        return Path(audit_path)
    env = (os.environ.get(AUDIT_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_AUDIT_PATH


def _load_ledger(ledger_path=None) -> dict:
    p = _ledger_path(ledger_path)
    empty = {"schema": SCHEMA, "shares": []}
    if not p.is_file():
        return empty
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BusinessShareError("bad_ledger", f"台账读取失败：{p}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("shares"), list):
        raise BusinessShareError("bad_ledger", f"台账结构不对：{p}")
    data.setdefault("schema", SCHEMA)
    return data


def _save_ledger(data: dict, ledger_path=None) -> None:
    p = _ledger_path(ledger_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _canonical_audit_body(rec: dict) -> str:
    """T-1503：入口哈希的规范 JSON（去除 entry_hash/prev_hash，键排序、无空白）。"""
    body = {k: v for k, v in rec.items() if k not in ("entry_hash", "prev_hash")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _last_entry_hash(p: Path) -> str:
    """读审计文件里最后一条带 entry_hash 的条目哈希；没有/坏文件返回空串。"""
    try:
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
    except OSError:
        return ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("entry_hash"), str) and rec.get("entry_hash"):
            return rec["entry_hash"]
    return ""


def current_time(now=None) -> float:
    """T-1505：可注入时间源（unix 秒）：显式参数 > HIVE_BUSINESS_NOW（秒/ISO8601）> 当前时间。"""
    if now is not None:
        return float(now)
    env = (os.environ.get(NOW_ENV) or "").strip()
    if env:
        try:
            return float(env)
        except ValueError:
            iso = env[:-1] + "+00:00" if env.endswith("Z") else env
            try:
                dt = datetime.datetime.fromisoformat(iso)
            except ValueError:
                dt = None
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.astimezone()
                return dt.timestamp()
    return time.time()


def resolve_rate_limit(value=None) -> int:
    """T-1505：解析限流上限（每 jti 每分钟次数）：非法/负数/0 → 0（不限流）。"""
    raw = value if value is not None else os.environ.get(RATE_LIMIT_ENV, "")
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


class ShareRateLimiter:
    """T-1505：单进程内存滑动窗口限流（重启即清零，不做持久化）。

    limit：None 时每次动态读 HIVE_BUSINESS_SHARE_RATE_LIMIT；<=0 表示不限流。
    window：窗口秒数（默认 60）。时间源：显式 now > HIVE_BUSINESS_NOW > time.time()。
    """

    def __init__(self, limit=None, window=RATE_WINDOW_SECONDS):
        self._fixed_limit = limit
        self.window = int(window)
        self._hits = {}

    @property
    def limit(self) -> int:
        return resolve_rate_limit(self._fixed_limit)

    def check(self, jti, now=None):
        """记一次访问并判断是否放行，返回 (allowed, retry_after_seconds)。"""
        limit = self.limit
        if limit <= 0:
            return True, 0
        key = str(jti or "")
        t = current_time(now)
        hits = [x for x in self._hits.get(key, []) if (t - x) < self.window]
        if len(hits) >= limit:
            oldest = min(hits)
            retry = int(math.ceil(self.window - (t - oldest)))
            if retry < 1:
                retry = 1
            self._hits[key] = hits
            return False, retry
        hits.append(t)
        self._hits[key] = hits
        return True, 0


def record_rate_limited(jti, series, now=None, audit_path=None) -> None:
    """T-1505：限流命中记一条审计（ok:false, reason:"rate_limited"）。"""
    cur = current_time(now)
    _append_audit({
        "at": _now_iso(cur),
        "jti": str(jti or ""),
        "series": str(series or ""),
        "ok": False,
        "reason": "rate_limited",
    }, audit_path)


def _revoked_path(revoked_path=None) -> Path:
    """T-1504：吊销清单路径：显式 > HIVE_BUSINESS_REVOKED > ~/.hive/business_revoked.json。"""
    if revoked_path:
        return Path(revoked_path)
    env = (os.environ.get(REVOKED_ENV) or "").strip()
    if env:
        return Path(env)
    return DEFAULT_REVOKED_PATH


def load_revoked(revoked_path=None) -> dict:
    """T-1504：读取吊销清单 {"revoked":[{"jti","revoked_at","reason"}]}；缺文件返回空。"""
    p = _revoked_path(revoked_path)
    empty = {"revoked": []}
    if not p.is_file():
        return empty
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BusinessShareError("bad_revoked", f"吊销清单读取失败：{p}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("revoked"), list):
        raise BusinessShareError("bad_revoked", f"吊销清单结构不对：{p}")
    rows = []
    for row in data.get("revoked") or []:
        if isinstance(row, dict) and row.get("jti"):
            rows.append({
                "jti": str(row.get("jti")),
                "revoked_at": row.get("revoked_at") or "",
                "reason": row.get("reason") or "",
            })
    return {"revoked": rows}


def _save_revoked(data: dict, revoked_path=None) -> None:
    p = _revoked_path(revoked_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def add_revoked(jti, reason="", revoked_path=None, now=None) -> dict:
    """T-1504：把 jti 记入吊销清单（重复吊销幂等，返回已有/新增的条目）。"""
    jti = str(jti or "").strip()
    if not jti:
        raise BusinessShareError("bad_format", "jti 不能为空")
    data = load_revoked(revoked_path)
    for row in data["revoked"]:
        if row.get("jti") == jti:
            return row
    row = {"jti": jti, "revoked_at": _now_iso(now), "reason": str(reason or "")}
    data["revoked"].append(row)
    _save_revoked(data, revoked_path)
    return row


def is_revoked(jti, revoked_path=None) -> bool:
    try:
        data = load_revoked(revoked_path)
    except BusinessShareError:
        return False
    return any(row.get("jti") == str(jti or "") for row in data.get("revoked") or [])


def _parse_expires_at(value) -> int:
    text = str(value or "").strip()
    if not text:
        raise BusinessShareError("bad_ttl", "expires-at 不能为空")
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise BusinessShareError("bad_ttl", f"expires-at 不是合法 ISO8601 时间：{value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return int(dt.timestamp())


def _append_audit(entry: dict, audit_path=None) -> None:
    try:
        p = _audit_path(audit_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = dict(entry or {})
        rec.pop("entry_hash", None)
        rec.pop("prev_hash", None)
        prev_hash = _last_entry_hash(p)
        rec["prev_hash"] = prev_hash
        raw = prev_hash + _canonical_audit_body(rec)
        rec["entry_hash"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        # 审计写失败不改变校验结论（只读路径，不因日志问题放行）
        pass


# --------------------------------------------------------------------------- #
# 令牌
# --------------------------------------------------------------------------- #
def _sign(secret: bytes, body: str) -> str:
    return _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())


def _validate_minutes(minutes) -> int:
    if minutes is None:
        return DEFAULT_MINUTES
    if isinstance(minutes, bool) or not isinstance(minutes, int):
        raise BusinessShareError("bad_ttl", "minutes 必须是整数")
    if minutes <= 0:
        raise BusinessShareError("bad_ttl", f"minutes 必须大于 0（当前 {minutes}）")
    if minutes > MAX_MINUTES:
        raise BusinessShareError("bad_ttl", f"minutes 不能超过 {MAX_MINUTES}（30 天，当前 {minutes}）")
    return minutes


def mint(series, minutes=None, label="", by="", secret=None, ledger_path=None, now=None,
         ttl=None, expires_at=None) -> dict:
    """为业务组签发一枚只读分享令牌，并记账到台账。返回 {token, jti, series, iat, exp, label}。

    T-1504：可用 ttl（秒）或 expires_at（ISO8601）指定过期时间；都不给则沿用
    minutes（默认 10080 分钟）/ 30 天上限的旧行为。payload 仍带 exp（unix 秒）。
    """
    if not valid_series(series):
        raise BusinessShareError("bad_series", f"组名不合法：{series!r}（应匹配 {SERIES_RE.pattern}）")
    if label is None:
        label = ""
    if not isinstance(label, str):
        raise BusinessShareError("bad_label", "label 必须是字符串")

    key = load_secret(secret=secret)
    issued = int(now if now is not None else time.time())
    max_secs = MAX_MINUTES * 60
    if ttl is not None and expires_at is not None:
        raise BusinessShareError("bad_ttl", "ttl 与 expires-at 只能给一个")
    if ttl is not None:
        if isinstance(ttl, bool) or not isinstance(ttl, int):
            raise BusinessShareError("bad_ttl", "ttl 必须是整数秒")
        if ttl <= 0:
            raise BusinessShareError("bad_ttl", f"ttl 必须大于 0（当前 {ttl}）")
        if ttl > max_secs:
            raise BusinessShareError("bad_ttl", f"ttl 不能超过 {max_secs} 秒（30 天，当前 {ttl}）")
        exp = issued + ttl
    elif expires_at is not None:
        exp = _parse_expires_at(expires_at)
        if exp <= issued:
            raise BusinessShareError("bad_ttl", "expires-at 必须晚于签发时间")
        if exp - issued > max_secs:
            raise BusinessShareError("bad_ttl", f"有效期不能超过 30 天（{max_secs} 秒）")
    else:
        ttl_minutes = _validate_minutes(minutes)
        exp = issued + ttl_minutes * 60
    jti = "bs_" + secrets.token_hex(8)
    payload = {
        "kid": KID,
        "role": ROLE,
        "series": series,
        "iat": issued,
        "exp": exp,
        "jti": jti,
        "label": label,
    }
    body = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    token = PREFIX + body + "." + _sign(key, body)

    ledger = _load_ledger(ledger_path)
    ledger["shares"].append({
        "jti": jti,
        "series": series,
        "label": label,
        "iat": issued,
        "exp": exp,
        "revoked_at": None,
        "revoked_by": None,
    })
    _save_ledger(ledger, ledger_path)
    return {"token": token, "jti": jti, "series": series, "iat": issued, "exp": exp, "label": label}


def verify(token, *, now=None, secret=None, ledger_path=None, audit=True, audit_path=None,
           revoked_path=None) -> dict:
    """校验令牌，通过返回 payload；失败抛 BusinessShareError(reason)。

    verify 成功 / 失败都会写审计（audit=False 可关）。
    """
    payload = None
    try:
        if not isinstance(token, str) or not token.strip():
            raise BusinessShareError("bad_format", "令牌为空")
        token = token.strip()
        if not token.startswith(PREFIX):
            raise BusinessShareError("bad_format", "令牌前缀不是 bs_")
        body_part, dot, sig = token[len(PREFIX):].partition(".")
        if not dot or not body_part or not sig or "." in sig:
            raise BusinessShareError("bad_format", "令牌形状不对（应为 bs_<payload>.<sig>）")

        key = load_secret(secret=secret)
        if not hmac.compare_digest(sig, _sign(key, body_part)):
            raise BusinessShareError("bad_signature", "签名不匹配（令牌被改过，或不是这套密钥签的）")

        try:
            payload = json.loads(_b64d(body_part).decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - 解析失败一律当坏令牌
            raise BusinessShareError("bad_format", f"载荷不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise BusinessShareError("bad_format", "载荷不是对象")
        if payload.get("kid") != KID:
            raise BusinessShareError("bad_format", f"未知 kid：{payload.get('kid')!r}")
        if payload.get("role") != ROLE:
            raise BusinessShareError("bad_role", f"角色只能是 {ROLE}，收到 {payload.get('role')!r}")
        series = payload.get("series")
        if not valid_series(series):
            raise BusinessShareError("bad_series", f"组名不合法：{series!r}")

        iat, exp = payload.get("iat"), payload.get("exp")
        if not isinstance(iat, int) or isinstance(iat, bool):
            raise BusinessShareError("bad_format", "iat 必须是整数秒")
        # T-1504：未带 exp 的历史 token 不做过期校验（行为不变）；带 exp 则按整数秒校验
        if exp is not None:
            if not isinstance(exp, int) or isinstance(exp, bool):
                raise BusinessShareError("bad_format", "exp 必须是整数秒")
            if exp <= iat or exp - iat > MAX_MINUTES * 60:
                raise BusinessShareError("bad_format", f"有效期不合法（iat={iat}, exp={exp}）")
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti:
            raise BusinessShareError("bad_format", "缺少 jti")

        if exp is not None:
            current = int(current_time(now))
            if current > exp:
                raise BusinessShareError("expired", f"令牌已过期（exp={exp}，现在={current}）")

        ledger = _load_ledger(ledger_path)
        for row in ledger.get("shares", []):
            if isinstance(row, dict) and row.get("jti") == jti and row.get("revoked_at"):
                raise BusinessShareError("revoked", f"令牌已撤销（jti={jti}，at={row.get('revoked_at')}）")
        # T-1504：吊销清单（HIVE_BUSINESS_REVOKED / ~/.hive/business_revoked.json）
        try:
            revoked_data = load_revoked(revoked_path)
        except BusinessShareError:
            revoked_data = {"revoked": []}
        for row in revoked_data.get("revoked") or []:
            if row.get("jti") == jti:
                raise BusinessShareError("revoked", f"令牌已吊销（jti={jti}，at={row.get('revoked_at')}）")

        if audit:
            _append_audit({
                "at": _now_iso(now),
                "jti": jti,
                "series": series,
                "ok": True,
                "reason": "ok",
            }, audit_path)
        return payload
    except BusinessShareError as exc:
        if audit:
            jti = payload.get("jti") if isinstance(payload, dict) else None
            series = payload.get("series") if isinstance(payload, dict) else None
            _append_audit({
                "at": _now_iso(now),
                "jti": jti,
                "series": series,
                "ok": False,
                "reason": exc.reason,
            }, audit_path)
        raise


def revoke(jti, by="", ledger_path=None) -> dict:
    """撤销一枚令牌（按 jti 在台账里标记 revoked_at/revoked_by）；找不到 jti 抛错。"""
    if not isinstance(jti, str) or not jti.strip():
        raise BusinessShareError("bad_format", "jti 不能为空")
    jti = jti.strip()
    ledger = _load_ledger(ledger_path)
    for row in ledger.get("shares", []):
        if isinstance(row, dict) and row.get("jti") == jti:
            if not row.get("revoked_at"):
                row["revoked_at"] = _now_iso()
                row["revoked_by"] = by or None
                _save_ledger(ledger, ledger_path)
            return row
    raise BusinessShareError("not_found", f"台账里找不到 jti={jti}")


def list_shares(ledger_path=None) -> list:
    """列出全部分享记录（按台账原顺序）。"""
    ledger = _load_ledger(ledger_path)
    return [row for row in ledger.get("shares", []) if isinstance(row, dict)]


TOKEN_STATUS_SCHEMA = "hiveteam.business-share-tokens/v1"


def mask_jti(jti) -> str:
    """脱敏 jti：仅保留前 6 后 4 位，中间以 **** 替代。"""
    text = str(jti or "")
    if len(text) <= 8:
        return "****"
    return text[:6] + "****" + text[-4:]


def _iso_from_ts(value) -> str:
    if value in (None, ""):
        return ""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return ""
    try:
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return ""


def list_token_status(series, ledger_path=None, revoked_path=None, now=None) -> dict:
    """T-1562：只读分享令牌状态总览（jti 脱敏；不含 token/secret/label）。"""
    name = str(series or "").strip()
    now_ts = float(now if now is not None else current_time())
    try:
        shares = list_shares(ledger_path)
        revoked = load_revoked(revoked_path)
    except BusinessShareError:
        shares, revoked = [], {}
    tokens = []
    for row in shares:
        if str(row.get("series") or "") != name:
            continue
        jti = str(row.get("jti") or "")
        revoked_hit = (bool(revoked.get(jti)) if isinstance(revoked, dict) else False) \
            or row.get("revoked_at") not in (None, "")
        exp = row.get("exp")
        try:
            expired = exp is not None and float(exp) <= now_ts
        except (TypeError, ValueError):
            expired = False
        status = "revoked" if revoked_hit else ("expired" if expired else "active")
        tokens.append({
            "jti_masked": mask_jti(jti),
            "status": status,
            "expires_at": _iso_from_ts(exp),
            "created_at": _iso_from_ts(row.get("iat")),
        })
    return {"schema": TOKEN_STATUS_SCHEMA, "series": name, "tokens": tokens}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按业务组（series）只读分享令牌（bs_ / 可撤销 / 可审计）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-secret", help="生成随机密钥（0600），已存在不覆盖")
    p_init.add_argument("--path", default=str(DEFAULT_SECRET_PATH))

    p_mint = sub.add_parser("mint", help="为业务组签发只读分享令牌")
    p_mint.add_argument("--series", required=True)
    p_mint.add_argument("--minutes", type=int, default=None,
                        help=f"有效期分钟数（缺省 {DEFAULT_MINUTES}，上限 {MAX_MINUTES}）")
    p_mint.add_argument("--ttl", type=int, default=None,
                        help="有效期秒数（与 --minutes / --expires-at 互斥，上限 30 天）")
    p_mint.add_argument("--expires-at", default="",
                        help="到期时间 ISO8601（如 2026-12-31T00:00:00+08:00）")
    p_mint.add_argument("--label", default="")
    p_mint.add_argument("--by", default="")
    p_mint.add_argument("--json", action="store_true", dest="as_json")

    p_verify = sub.add_parser("verify", help="校验一枚令牌")
    p_verify.add_argument("token")
    p_verify.add_argument("--json", action="store_true", dest="as_json")

    p_revoke = sub.add_parser("revoke", help="按 jti 撤销/吊销令牌")
    p_revoke.add_argument("jti", nargs="?", default="", help="jti（位置参数，兼容旧写法）")
    p_revoke.add_argument("--jti", dest="jti_opt", default="", help="要吊销的 jti")
    p_revoke.add_argument("--reason", default="", help="吊销原因（写入吊销清单）")
    p_revoke.add_argument("--revoked", default="", help="吊销清单路径（默认环境变量/家目录）")
    p_revoke.add_argument("--by", default="")
    p_revoke.add_argument("--json", action="store_true", dest="as_json")

    p_list = sub.add_parser("list", help="列出分享记录")
    p_list.add_argument("--json", action="store_true", dest="as_json")

    args = parser.parse_args(argv)

    try:
        if args.cmd == "init-secret":
            path = init_secret(args.path)
            print(f"已生成密钥：{path}（权限 0600，别提交进仓库）")
            return 0
        if args.cmd == "mint":
            exp_arg = (args.expires_at or "").strip() or None
            if args.minutes is not None and (args.ttl is not None or exp_arg is not None):
                raise BusinessShareError("bad_ttl", "--minutes 与 --ttl/--expires-at 只能给一个")
            res = mint(args.series, minutes=args.minutes, label=args.label, by=args.by,
                       ttl=args.ttl, expires_at=exp_arg)
            if args.as_json:
                _print_json(res)
            else:
                left = max(0, res["exp"] - int(time.time()))
                print(res["token"])
                print(f"\n组：{res['series']} · jti：{res['jti']} · 有效期 {left // 60} 分 {left % 60} 秒"
                      f"（到 {_now_iso(res['exp'])}）")
            return 0
        if args.cmd == "verify":
            payload = verify(args.token)
            if args.as_json:
                _print_json({"ok": True, "payload": payload})
            else:
                left = max(0, int(payload["exp"]) - int(time.time()))
                print(f"通过：只读 · 组 {payload['series']} · jti {payload['jti']} · 剩余 {left // 60} 分 {left % 60} 秒")
            return 0
        if args.cmd == "revoke":
            target = (getattr(args, "jti_opt", "") or args.jti or "").strip()
            if not target:
                raise BusinessShareError("bad_format", "需要 jti（--jti 或位置参数）")
            row = revoke(target, args.by)
            revoked_row = add_revoked(target, getattr(args, "reason", ""),
                                      revoked_path=(getattr(args, "revoked", "") or None))
            if getattr(args, "as_json", False):
                _print_json({"ok": True, "jti": row["jti"], "series": row.get("series"),
                             "revoked_at": row["revoked_at"], "reason": revoked_row.get("reason", "")})
            else:
                print(f"已吊销：jti={row['jti']} series={row['series']} "
                      f"revoked_at={row['revoked_at']} reason={revoked_row.get('reason') or '-'}")
            return 0
        rows = list_shares()
        revoked_rows = load_revoked().get("revoked", [])
        if args.as_json:
            _print_json({"schema": SCHEMA, "shares": rows, "revoked": revoked_rows})
        else:
            if not rows:
                print("（暂无分享记录）")
            else:
                for row in rows:
                    state = f"已撤销@{row.get('revoked_at')}" if row.get("revoked_at") else "有效"
                    print(f"{row.get('jti')}  series={row.get('series')}  {state}  exp={_now_iso(row.get('exp'))}"
                          f"  label={row.get('label') or ''}")
            if revoked_rows:
                print("吊销清单：")
                for row in revoked_rows:
                    print(f"  {row.get('jti')}  revoked_at={row.get('revoked_at')}  reason={row.get('reason') or '-'}")
        return 0
    except BusinessShareError as exc:
        if getattr(args, "as_json", False):
            _print_json({"ok": False, "reason": exc.reason, "error": str(exc)})
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())