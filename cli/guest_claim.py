#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性访客令牌 → 真正「领一张卡」（G6 补充：领卡接线）。

为什么单独一个模块：`cli/join.py` 一进门就要 key 文件、要起 MCP、要连 relay，
而访客手里只有一枚 `hk_...`。所以把「领卡」这条只读路径剥出来，三件事之外什么都不做：

1. **验令牌**：有密钥就完整验签（签名/角色/单卡/过期）；没密钥只做形状与过期检查，
   而且必须显式 `--accept-unverified` 才继续——不允许"悄悄放行"。
2. **防重放**：nonce 记在本机 store，第二次用同一枚令牌直接拒。
3. **出凭证**：写一份 JSON 领卡凭证（含卡号、时间、载荷指纹），打印人话 + 回放链接。

**不做什么**：不写 relay、不写 hive 账本、不改卡状态、不提交结果。凭证只证明
"我领过这张卡的只读权限"，提交仍然要人来做——这条边界写死在输出里。

退出码：0 成功；8 访客令牌/凭证问题；2 用法错误。
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN_MOD = ROOT / "scripts" / "guest_token.py"

PREFIX = "hk_"
KID = "hk1"
ROLE = "reader"
MAX_MINUTES = 1440
DEFAULT_STORE = "~/.hive/guest-claims"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_GUEST = 8


class GuestClaimError(ValueError):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_GUEST):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code

    def to_dict(self) -> dict:
        return {"ok": False, "code": self.code, "message": self.message}


def _load_token_module():
    spec = importlib.util.spec_from_file_location("guest_token_for_claim", TOKEN_MOD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def inspect_shape(token: str, *, now: float | None = None) -> dict:
    """不解签的检查：形状、角色、单卡、过期。伪造者能过这一层，所以它只配叫「形状」。"""
    if not isinstance(token, str) or not token.strip():
        raise GuestClaimError("E_GUEST_EMPTY", "令牌为空")
    token = token.strip()
    if not token.startswith(PREFIX):
        raise GuestClaimError("E_GUEST_PREFIX", "令牌前缀不是 hk_")
    body, dot, sig = token[len(PREFIX):].partition(".")
    if not dot or not body or not sig:
        raise GuestClaimError("E_GUEST_SHAPE", "令牌形状不对（应为 hk_<payload>.<sig>）")
    try:
        payload = json.loads(_b64d(body).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise GuestClaimError("E_GUEST_PAYLOAD", f"载荷不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise GuestClaimError("E_GUEST_PAYLOAD", "载荷不是对象")
    if payload.get("kid") != KID:
        raise GuestClaimError("E_GUEST_KID", f"未知 kid：{payload.get('kid')!r}")
    if payload.get("role") != ROLE:
        raise GuestClaimError("E_GUEST_ROLE", f"角色只能是 {ROLE}，收到 {payload.get('role')!r}")
    tid = payload.get("tid")
    if not isinstance(tid, str) or not re.fullmatch(r"T-\d{3,5}", tid):
        raise GuestClaimError("E_GUEST_TID", f"tid 不合法：{tid!r}")
    scope = payload.get("scope")
    if not isinstance(scope, list) or scope != [tid]:
        raise GuestClaimError("E_GUEST_SCOPE", f"scope 必须正好是 [{tid}]，收到 {scope!r}")
    iat, exp = payload.get("iat"), payload.get("exp")
    if not isinstance(iat, int) or not isinstance(exp, int):
        raise GuestClaimError("E_GUEST_TIME", "iat/exp 必须是整数秒")
    current = int(now if now is not None else time.time())
    if current > exp:
        raise GuestClaimError("E_GUEST_EXPIRED", f"令牌已过期（exp={exp}，现在={current}）")
    if iat > current + 60:
        raise GuestClaimError("E_GUEST_IAT_FUTURE", "iat 在未来（时钟不对或伪造）")
    if exp - iat > MAX_MINUTES * 60:
        raise GuestClaimError("E_GUEST_TTL", "有效期超过 24 小时上限")
    return payload


def _secret_or_none(secret: bytes | None) -> bytes | None:
    if secret is not None:
        return secret
    try:
        return _load_token_module().load_secret()
    except Exception:  # noqa: BLE001 - 没有密钥是常态，不是错误
        return None


def _used_path(store: Path) -> Path:
    return store / "used.jsonl"


def _read_used(store: Path) -> dict:
    path = _used_path(store)
    out = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("nonce"):
            out[row["nonce"]] = row
    return out


def fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _fetch_card(api: str, tid: str, timeout: float = 6.0) -> dict | None:
    url = f"{api.rstrip('/')}/api/card/{tid}"
    req = urllib.request.Request(url, headers={"User-Agent": "hiveteam-guest-claim/1",
                                               "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 只访问显式传入的基址
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return None


def claim(token: str, *, store: str | Path = DEFAULT_STORE, api: str = "https://hiveteam.quye.com",
          offline: bool = False, accept_unverified: bool = False, secret: bytes | None = None,
          now: float | None = None, claimed_by: str = "") -> dict:
    """领一张卡，返回凭证。任何一条硬线不过就抛 GuestClaimError，不产出半份凭证。"""
    payload = inspect_shape(token, now=now)
    key = _secret_or_none(secret)
    verified = False
    if key is not None:
        try:
            _load_token_module().verify(token, secret=key, now=now)
        except Exception as exc:  # noqa: BLE001 - 验签失败一律拒绝
            raise GuestClaimError("E_GUEST_SIGNATURE", f"验签不通过：{exc}") from exc
        verified = True
    elif not accept_unverified:
        raise GuestClaimError(
            "E_GUEST_NO_SECRET",
            "本机没有访客密钥，无法验签。只读用途确认无误后可加 --accept-unverified；"
            "不要把「形状对」当成「签名对」。",
        )

    store_path = Path(store).expanduser()
    store_path.mkdir(parents=True, exist_ok=True)
    nonce = str(payload.get("nonce") or "")
    if not nonce:
        raise GuestClaimError("E_GUEST_NONCE", "载荷里没有 nonce，无法防重放")
    if nonce in _read_used(store_path):
        raise GuestClaimError("E_GUEST_REUSED", f"这枚令牌已经用过（nonce={nonce[:8]}…）；重新铸一枚")

    tid = payload["tid"]
    card = None if offline else _fetch_card(api, tid)
    claimed_at = int(now if now is not None else time.time())
    fp = fingerprint(payload)
    claim_id = "gc-" + fp[:12]

    record = {
        "claim_id": claim_id,
        "tid": tid,
        "claimed_at": claimed_at,
        "expires_at": payload["exp"],
        "verified": verified,
        "readonly": True,
        "scope": payload["scope"],
        "payload_sha256": fp,
        "claimed_by": claimed_by or os.environ.get("HIVETEAM_AGENT", "") or "guest",
        "card": None if card is None else {
            "state": card.get("state"),
            "title": card.get("title"),
            "owner": card.get("owner"),
        },
        "source": {"api": None if offline or card is None else api.rstrip("/") + "/api/card/" + tid},
        "note": "本凭证只证明你领到这张卡的只读权限；提交与验收仍需人工，账本未被改动。",
    }

    (store_path / f"{claim_id}.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with _used_path(store_path).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"nonce": nonce, "claim_id": claim_id, "tid": tid,
                             "ts": claimed_at, "verified": verified}, ensure_ascii=False) + "\n")
    return record


def render(record: dict, *, proof_base: str = "https://hiveteam.quye.com/proof.html") -> str:
    card = record.get("card") or {}
    left = max(0, int(record["expires_at"]) - int(time.time()))
    if record["verified"]:
        trust = "本机已验签：签名、角色、单卡、有效期都过了"
        proves = "这张凭证能证明：你领到的是这张卡的只读权限，且载荷没被改过（指纹 %s）。" % record["payload_sha256"][:16]
    else:
        trust = "本机未验签：只查了形状与有效期，签名没验"
        proves = ("这张凭证只说明「令牌形状对、没过期」（指纹 %s 只代表你手里这串载荷）；"
                  "它不能证明令牌真由我们签发。" % record["payload_sha256"][:16])
    lines = [
        f"已领卡：{record['tid']}  （凭证 {record['claim_id']}）",
        "  状态：" + (card.get("state") or "未取到（离线或接口不可达）")
        + (f" · {card.get('title')}" if card.get("title") else ""),
        "  范围：只读 · 单卡 · 剩余 %d 分 %d 秒；%s" % (left // 60, left % 60, trust),
        f"  回放：{proof_base}?tid={record['tid']}",
        "",
        proves,
        "另：交活与验收要人来做——账本这次一个字都没改。",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="用一次性令牌领一张卡（只读、不写账）")
    ap.add_argument("--token", required=True, help="hk_... 一次性令牌")
    ap.add_argument("--api", default="https://hiveteam.quye.com", help="只读 API 基址（取卡面用）")
    ap.add_argument("--store", default=DEFAULT_STORE, help="凭证目录（默认 ~/.hive/guest-claims）")
    ap.add_argument("--offline", action="store_true", help="不出网，不取卡面")
    ap.add_argument("--accept-unverified", action="store_true", help="本机没有密钥时，接受只做形状检查")
    ap.add_argument("--claimed-by", default="")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        record = claim(args.token, store=args.store, api=args.api, offline=args.offline,
                       accept_unverified=args.accept_unverified, claimed_by=args.claimed_by)
    except GuestClaimError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return exc.exit_code
    if args.json:
        print(json.dumps(record, ensure_ascii=False, sort_keys=True))
    else:
        print(render(record))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())