#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性只读访客令牌（T-0898）。

给「十分钟接入」用：外部 agent 不用拿仓库权限、不用拿 agent 身份，只要一枚
24 小时（可缩到 1 分钟）、只能看一张卡、只读的令牌。

设计上的四条硬线
1. **只读**：payload 的 role 只能是 `reader`，越权角色一律拒；本模块不写任何业务数据。
2. **单卡**：scope 只能有一个卡号，且必须与 `tid` 一致；想看第二张卡就得重新铸。
3. **短命**：默认 1440 分钟，上限 1440 分钟；过期即拒，不给宽限。
4. **无默认密钥**：密钥只从 HIVE_GUEST_SECRET 或 ~/.hive/guest_secret 读；都没有就报错退出，
   绝不退化成"内置默认密钥"——那等于把签名当装饰。

令牌格式：`hk_<b64url(payload_json)>.<b64url(hmac_sha256)>`
payload：{"kid":"hk1","role":"reader","tid":"T-0888","scope":["T-0888"],"iat":...,"exp":...,"nonce":"..."}

CLI
    python scripts/guest_token.py mint --tid T-0888 [--minutes 60]
    python scripts/guest_token.py verify <token>
    python scripts/guest_token.py init-secret
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
import time
from pathlib import Path

PREFIX = "hk_"
KID = "hk1"
ROLE = "reader"
MAX_MINUTES = 1440
SECRET_ENV = "HIVE_GUEST_SECRET"
SECRET_PATH = Path.home() / ".hive" / "guest_secret"


class GuestTokenError(ValueError):
    """令牌或配置有问题；调用方应当据此拒绝，而不是兜底放行。"""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def load_secret(env: dict | None = None) -> bytes:
    """取签名密钥；取不到就抛错，不返回默认值。"""
    env = os.environ if env is None else env
    raw = (env.get(SECRET_ENV) or "").strip()
    if raw:
        if len(raw) < 16:
            raise GuestTokenError(f"{SECRET_ENV} 太短（至少 16 字符），拒绝使用弱密钥")
        return raw.encode("utf-8")
    if SECRET_PATH.exists():
        data = SECRET_PATH.read_bytes().strip()
        if len(data) < 16:
            raise GuestTokenError(f"{SECRET_PATH} 内容太短（至少 16 字节），拒绝使用弱密钥")
        return data
    raise GuestTokenError(
        f"没有访客密钥：先 export {SECRET_ENV}=<随机串>，或运行 "
        f"`python scripts/guest_token.py init-secret` 生成 {SECRET_PATH}。"
        "没有密钥就不能铸令牌，也不会用默认密钥凑一个。"
    )


def init_secret(path: Path = SECRET_PATH) -> Path:
    """生成 32 字节随机密钥，权限 0600；已存在则不覆盖。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise GuestTokenError(f"{path} 已存在，不覆盖；要换密钥请先手动删除")
    path.write_bytes(secrets.token_hex(32).encode("ascii"))
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return path


def _sign(secret: bytes, body: str) -> str:
    return _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())


def _valid_tid(tid: str) -> bool:
    if not isinstance(tid, str) or not tid.startswith("T-"):
        return False
    tail = tid[2:]
    return tail.isdigit() and 3 <= len(tail) <= 5


def mint(tid: str, minutes: int = MAX_MINUTES, *, secret: bytes | None = None,
         now: float | None = None) -> str:
    """铸一枚单卡只读令牌。参数不合法就抛错，不做"纠正"。"""
    if not _valid_tid(tid):
        raise GuestTokenError(f"卡号格式不对：{tid!r}（应形如 T-0888）")
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        raise GuestTokenError("minutes 必须是整数")
    if minutes < 1 or minutes > MAX_MINUTES:
        raise GuestTokenError(f"minutes 必须在 1..{MAX_MINUTES} 之间（当前 {minutes}）")

    key = secret if secret is not None else load_secret()
    issued = int(now if now is not None else time.time())
    payload = {
        "kid": KID,
        "role": ROLE,
        "tid": tid,
        "scope": [tid],
        "iat": issued,
        "exp": issued + minutes * 60,
        "nonce": secrets.token_hex(6),
    }
    body = _b64e(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return PREFIX + body + "." + _sign(key, body)


def verify(token: str, *, secret: bytes | None = None, now: float | None = None) -> dict:
    """校验令牌；不通过就抛 GuestTokenError，通过返回 payload。只读，不改任何状态。"""
    if not isinstance(token, str) or not token.strip():
        raise GuestTokenError("令牌为空")
    token = token.strip()
    if not token.startswith(PREFIX):
        raise GuestTokenError("令牌前缀不是 hk_")
    body_part, dot, sig = token[len(PREFIX):].partition(".")
    if not dot or not body_part or not sig:
        raise GuestTokenError("令牌形状不对（应为 hk_<payload>.<sig>）")

    key = secret if secret is not None else load_secret()
    if not hmac.compare_digest(sig, _sign(key, body_part)):
        raise GuestTokenError("签名不匹配（令牌被改过，或不是这套密钥签的）")

    try:
        payload = json.loads(_b64d(body_part).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 解析失败一律当坏令牌
        raise GuestTokenError(f"载荷不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise GuestTokenError("载荷不是对象")

    if payload.get("kid") != KID:
        raise GuestTokenError(f"未知 kid：{payload.get('kid')!r}")
    if payload.get("role") != ROLE:
        raise GuestTokenError(f"角色只能是 {ROLE}，收到 {payload.get('role')!r}")

    tid = payload.get("tid")
    scope = payload.get("scope")
    if not _valid_tid(tid):
        raise GuestTokenError(f"tid 不合法：{tid!r}")
    if not isinstance(scope, list) or len(scope) != 1 or scope[0] != tid:
        raise GuestTokenError(f"scope 必须是 [{tid}] 单卡，收到 {scope!r}")

    iat, exp = payload.get("iat"), payload.get("exp")
    if not isinstance(iat, int) or not isinstance(exp, int):
        raise GuestTokenError("iat/exp 必须是整数秒")
    current = int(now if now is not None else time.time())
    if current > exp:
        raise GuestTokenError(f"令牌已过期（exp={exp}，现在={current}）")
    if iat > current + 60:
        raise GuestTokenError("iat 在未来（时钟不对或伪造）")
    if exp - iat > MAX_MINUTES * 60:
        raise GuestTokenError("有效期超过 24 小时上限")
    return payload


def describe(payload: dict) -> str:
    left = max(0, int(payload["exp"]) - int(time.time()))
    return f"通过：只读 · 单卡 {payload['tid']} · 剩余 {left // 60} 分 {left % 60} 秒"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="一次性只读访客令牌（单卡 / 24h 上限 / 无默认密钥）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mint = sub.add_parser("mint", help="铸一枚令牌并打印接入链接")
    p_mint.add_argument("--tid", required=True)
    p_mint.add_argument("--minutes", type=int, default=MAX_MINUTES)
    p_mint.add_argument("--base", default="/proof.html", help="接入页路径（默认 /proof.html）")

    p_verify = sub.add_parser("verify", help="校验一枚令牌")
    p_verify.add_argument("token")

    sub.add_parser("init-secret", help="生成 ~/.hive/guest_secret（0600），已存在不覆盖")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "init-secret":
            path = init_secret()
            print(f"已生成密钥：{path}（权限 0600，别提交进仓库）")
            return 0
        if args.cmd == "mint":
            token = mint(args.tid, args.minutes)
            link = f"{args.base}?tid={args.tid}&hk={token}"
            print(token)
            print(f"\n接入链接（{args.minutes} 分钟内有效）：\n{link}")
            return 0
        payload = verify(args.token)
        print(describe(payload))
        return 0
    except GuestTokenError as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())