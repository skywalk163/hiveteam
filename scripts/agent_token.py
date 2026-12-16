#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""agent 租约令牌 `hv_`（T-0904）。

访客令牌 `hk_` 是「看一张卡、用一次」；agent 要长期报状态，需要另一种东西：
**可重复用、能吊销、scope 写死**。这个模块只做三件事：签发、验签、吊销判定。
它不碰网络、不碰账本——写不写、写哪里由调用方（T-0905 的写入口）决定。

令牌格式：`hv_<b64url(payload_json)>.<b64url(hmac_sha256)>(.<kid>)`
payload：{"kid":"hv1","role":"reporter","sub":"doubao-win","repos":["hiveteam"],
          "tids":["*"],"iat":...,"exp":...,"jti":"..."}

五条硬线
1. **一令牌一 agent**：`sub` 必填且是合法 slug；配额、审计、吊销都按它走。
2. **scope 写死**：`repos` 必须非空；`tids` 缺省 `["*"]`，写了就只能报那几张卡。
3. **命长有上限**：默认 7 天，最长 30 天，过期即拒，不给宽限。
4. **能吊销**：按 `jti` 记吊销表，验签先查表；表坏了跳过坏行并报数，不静默放行。
5. **密钥与访客令牌分开**：只认 HIVE_AGENT_SECRET 或 ~/.hive/agent_secret，
   没有就报错，不退化成内置默认值。

CLI
    python scripts/agent_token.py mint --agent doubao-win --repo hiveteam [--tid T-0905] [--days 7]
    python scripts/agent_token.py verify <token>
    python scripts/agent_token.py revoke <jti> [--reason "..."]
    python scripts/agent_token.py list
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path

PREFIX = "hv_"
DEFAULT_KID = "hv1"
KNOWN_KIDS = ("hv1", "hv2")          # 轮换期间并存，见 T-0906
ROLE = "reporter"
MAX_DAYS = 30
DEFAULT_DAYS = 7
SECRET_ENV = "HIVE_AGENT_SECRET"
SECRET_PATH = Path.home() / ".hive" / "agent_secret"
REVOKED_PATH = Path.home() / ".hive" / "agent_revoked.jsonl"
# T-0910：容器里 HOME=/root，~/.hive 不在那儿；宿主机 ~/.hive 是只读挂到 /run/secrets 的。
# 吊销表要读挂载目录里那份；compose 里用这个环境变量显式指过去。
REVOKED_ENV = "HIVE_AGENT_REVOKED_FILE"
REVOKED_CONTAINER_PATH = Path("/run/secrets/agent_revoked.jsonl")


def resolve_revoked_path(env: dict | None = None) -> Path:
    """吊销表在哪儿（T-0910）：HIVE_AGENT_REVOKED_FILE → /run/secrets/agent_revoked.jsonl（存在才用）→ ~/.hive/agent_revoked.jsonl。"""
    env = os.environ if env is None else env
    raw = (env.get(REVOKED_ENV) or "").strip()
    if raw:
        return Path(raw)
    if REVOKED_CONTAINER_PATH.exists():
        return REVOKED_CONTAINER_PATH
    return REVOKED_PATH
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
TID_RE = re.compile(r"^T-\d{3,5}$")


class AgentTokenError(ValueError):
    """令牌或配置有问题；调用方据此拒绝，不兜底。"""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def parse_keyring(raw) -> dict[str, bytes]:
    """把密钥内容解析成 kid→key 的表（T-0909）。

    两种格式：
      - 单行裸串（现状，向后兼容）：视作 hv1 的钥匙；
      - 多行 `kid=secret`（如 `hv1=<hex>` 换行 `hv2=<hex>`）：按 kid 分钥，轮换时两把并存。
    空行与 `#` 开头的注释行忽略；坏行 / 不认识的 kid / 短于 16 字节 → 抛错，不猜。
    """
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        raise AgentTokenError("密钥内容为空")
    if len(lines) == 1:
        only = lines[0]
        kid, sep, _rest = only.partition("=")
        # 只有形如 `hv1=` / `hv9=` 才按 kid=secret 解析；裸密钥要原样当 hv1 的钥匙——
        # 线上现用密钥是 44 字符 base64，末尾恰好带一个 `=`，误判成 kid 格式会让写口 503。
        looks_like_kid = bool(sep) and (kid in KNOWN_KIDS or bool(re.fullmatch(r"hv\d+", kid)))
        if not looks_like_kid:
            key = only.encode("utf-8")
            if len(key) < 16:
                raise AgentTokenError("密钥太短（至少 16 字节），拒绝弱密钥")
            return {"hv1": key}
    ring: dict[str, bytes] = {}
    for idx, line in enumerate(lines, 1):
        kid, sep, secret = line.partition("=")
        kid, secret = kid.strip(), secret.strip()
        if not sep or not kid or not secret:
            raise AgentTokenError(f"密钥第 {idx} 行格式不对（应为 kid=secret，或整份只有一个裸串）")
        if kid not in KNOWN_KIDS:
            raise AgentTokenError(f"密钥第 {idx} 行的 kid 不认识：{kid!r}（只认 {'/'.join(KNOWN_KIDS)}）")
        if kid in ring:
            raise AgentTokenError(f"密钥里 kid={kid} 出现了不止一次")
        key = secret.encode("utf-8")
        if len(key) < 16:
            raise AgentTokenError(f"密钥里 {kid} 的钥匙太短（至少 16 字节）")
        ring[kid] = key
    return ring


def load_keyring(env: dict | None = None, path: Path | None = None) -> dict[str, bytes]:
    """取密钥表：HIVE_AGENT_SECRET → 指定路径 → ~/.hive/agent_secret。取不到就报错，不兜底。"""
    env = os.environ if env is None else env
    raw = (env.get(SECRET_ENV) or "").strip()
    if raw:
        return parse_keyring(raw)
    file_path = Path(path or SECRET_PATH)
    if not file_path.exists():
        raise AgentTokenError(
            f"没有 agent 密钥：export {SECRET_ENV}=<随机串>，或运行 "
            f"`python scripts/agent_token.py init-secret` 生成 {file_path}"
        )
    try:
        data = file_path.read_bytes()
    except OSError as exc:
        raise AgentTokenError(f"读不了密钥文件 {file_path}：{exc}") from exc
    return parse_keyring(data)


def load_secret(env: dict | None = None, path: Path | None = None) -> bytes:
    """兼容旧调用方：返回主钥匙（hv1 优先）。新代码用 load_keyring。"""
    ring = load_keyring(env=env, path=path)
    return ring.get("hv1") or next(iter(ring.values()))


def _pick_key(kid: str, *, secret=None, keyring=None) -> bytes:
    """按 kid 选钥匙（T-0909）。

    - keyring（dict）或 secret 传 dict：按 kid 严格取钥，缺 kid 就报错，绝不拿别的 kid 顶；
    - secret 传 bytes：旧单钥语义（测试与旧调用兼容），不按 kid 区分；
    - 都不传：从环境变量 / 密钥文件读密钥表，再按 kid 取。
    """
    if keyring is None and isinstance(secret, dict):
        keyring, secret = secret, None
    if keyring is not None:
        if kid not in keyring:
            raise AgentTokenError(f"密钥表里没有 kid={kid} 的钥匙（轮换期间 hv1/hv2 要并存）")
        return keyring[kid]
    if secret is not None:
        return secret
    ring = load_keyring()
    if kid not in ring:
        raise AgentTokenError(f"密钥表里没有 kid={kid} 的钥匙（轮换期间 hv1/hv2 要并存）")
    return ring[kid]


def init_secret(path: Path | None = None) -> Path:
    target = Path(path or SECRET_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise AgentTokenError(f"{target} 已存在，不覆盖；换密钥请先手动删除")
    target.write_bytes(secrets.token_hex(32).encode("ascii"))
    try:
        target.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return target


def _sign(secret: bytes, body: str) -> str:
    return _b64e(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())


def _norm_repos(repos) -> list[str]:
    if isinstance(repos, str):
        repos = [repos]
    if not repos:
        raise AgentTokenError("repos 不能为空：一枚令牌至少要能报一个仓库")
    out = []
    for repo in repos:
        name = str(repo).strip()
        if not name or "/" in name or " " in name:
            raise AgentTokenError(f"repo 名不合法：{repo!r}")
        if name not in out:
            out.append(name)
    return out


def _norm_tids(tids) -> list[str]:
    if tids is None:
        return ["*"]
    if isinstance(tids, str):
        tids = [tids]
    out = []
    for tid in tids:
        value = str(tid).strip()
        if value != "*" and not TID_RE.match(value):
            raise AgentTokenError(f"tid 不合法：{tid!r}（`*` 或 T-0905）")
        if value not in out:
            out.append(value)
    if not out:
        raise AgentTokenError("tids 不能是空列表；要开放全部卡请写 ['*']")
    return out


def mint(agent: str, repos, tids=None, days: int = DEFAULT_DAYS, *,
         secret=None, keyring: dict | None = None, now: float | None = None,
         kid: str = DEFAULT_KID) -> str:
    sub = str(agent or "").strip()
    if not AGENT_RE.match(sub):
        raise AgentTokenError(f"agent 名不合法：{agent!r}（小写字母数字连字符，≤32 位）")
    if kid not in KNOWN_KIDS:
        raise AgentTokenError(f"未知 kid：{kid!r}（只认 {'/'.join(KNOWN_KIDS)}）")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_DAYS:
        raise AgentTokenError(f"days 必须在 1..{MAX_DAYS} 之间（收到 {days!r}）")
    key = _pick_key(kid, secret=secret, keyring=keyring)
    issued = int(now if now is not None else time.time())
    payload = {
        "kid": kid,
        "role": ROLE,
        "sub": sub,
        "repos": _norm_repos(repos),
        "tids": _norm_tids(tids),
        "iat": issued,
        "exp": issued + days * 86400,
        "jti": secrets.token_hex(8),
    }
    body = _b64e(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":")).encode("utf-8"))
    return PREFIX + body + "." + _sign(key, body)


def load_revoked(path: Path | None = None) -> tuple[set[str], int]:
    """读吊销表；返回 (jti 集合, 坏行数)。坏行跳过但计数，不装作没发生。

    不传 path 时走 resolve_revoked_path()（T-0910：容器里读 /run/secrets 下挂进来那份）。
    """
    file_path = Path(path) if path else resolve_revoked_path()
    revoked: set[str] = set()
    bad = 0
    if not file_path.exists():
        return revoked, 0
    for line in file_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            revoked.add(str(row["jti"]))
        except Exception:  # noqa: BLE001 - 坏行不阻断，计数上报
            bad += 1
    return revoked, bad


def verify(token: str, *, secret=None, keyring: dict | None = None, now: float | None = None,
           revoked: set[str] | None = None, revoked_path: Path | None = None) -> dict:
    """校验令牌；不通过抛 AgentTokenError，通过返回 payload。不产生任何副作用。

    T-0909：先解 payload 看 kid，再按 kid 选钥匙验签——轮换期间 hv1/hv2 两把钥匙并存，
    各签各的；密钥表里缺对应 kid 直接拒绝，不拿另一把凑。
    """
    if not isinstance(token, str) or not token.strip():
        raise AgentTokenError("令牌为空")
    token = token.strip()
    if not token.startswith(PREFIX):
        raise AgentTokenError("令牌前缀不是 hv_")
    body_part, dot, sig = token[len(PREFIX):].partition(".")
    if not dot or not body_part or not sig:
        raise AgentTokenError("令牌形状不对（应为 hv_<payload>.<sig>）")
    if "." in sig:                      # 兼容 `.<kid>` 尾巴
        sig = sig.split(".", 1)[0]

    try:
        payload = json.loads(_b64d(body_part).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise AgentTokenError(f"载荷不是合法 JSON：{exc}") from exc
    if not isinstance(payload, dict):
        raise AgentTokenError("载荷不是对象")

    kid = payload.get("kid")
    if kid not in KNOWN_KIDS:
        raise AgentTokenError(f"未知 kid：{kid!r}")
    key = _pick_key(kid, secret=secret, keyring=keyring)
    if not hmac.compare_digest(sig, _sign(key, body_part)):
        raise AgentTokenError("签名不匹配（令牌被改过，或不是这套密钥签的）")

    if payload.get("role") != ROLE:
        raise AgentTokenError(f"角色只能是 {ROLE}，收到 {payload.get('role')!r}")

    sub = payload.get("sub")
    if not isinstance(sub, str) or not AGENT_RE.match(sub):
        raise AgentTokenError(f"sub 不合法：{sub!r}")

    repos = payload.get("repos")
    if not isinstance(repos, list) or not repos:
        raise AgentTokenError("repos 必须是非空列表")
    for repo in repos:
        if not isinstance(repo, str) or not repo or "/" in repo:
            raise AgentTokenError(f"repos 里有非法项：{repo!r}")
    tids = payload.get("tids")
    if not isinstance(tids, list) or not tids:
        raise AgentTokenError("tids 必须是非空列表（`*` 表示全部）")
    for tid in tids:
        if tid != "*" and not (isinstance(tid, str) and TID_RE.match(tid)):
            raise AgentTokenError(f"tids 里有非法项：{tid!r}")

    iat, exp = payload.get("iat"), payload.get("exp")
    if not isinstance(iat, int) or not isinstance(exp, int):
        raise AgentTokenError("iat/exp 必须是整数秒")
    current = int(now if now is not None else time.time())
    if current > exp:
        raise AgentTokenError(f"令牌已过期（exp={exp}，现在={current}）")
    if iat > current + 60:
        raise AgentTokenError("iat 在未来（时钟不对或伪造）")
    if exp - iat > MAX_DAYS * 86400:
        raise AgentTokenError("有效期超过 30 天上限")

    jti = payload.get("jti")
    if not isinstance(jti, str) or len(jti) < 8:
        raise AgentTokenError(f"jti 不合法：{jti!r}")
    if revoked is None:
        revoked, _bad = load_revoked(revoked_path)
    if jti in revoked:
        raise AgentTokenError(f"令牌已吊销（jti={jti}）")
    return payload


def allows(payload: dict, repo: str, tid: str) -> bool:
    """scope 判定：仓库必须在名单里；卡号要么 `*` 要么明写。写入口与测试共用这一处。"""
    repos = payload.get("repos") or []
    tids = payload.get("tids") or []
    if repo not in repos:
        return False
    return "*" in tids or tid in tids


def revoke(jti: str, reason: str = "", *, path: Path | None = None,
           now: float | None = None) -> Path:
    """把 jti 写进吊销表（追加一行，0600）。重复吊销不报错。"""
    jti = str(jti or "").strip()
    if not re.match(r"^[0-9a-f]{8,64}$", jti):
        raise AgentTokenError(f"jti 不合法：{jti!r}（应是小写十六进制，8~64 位）")
    target = Path(path) if path else resolve_revoked_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    row = {"jti": jti, "reason": reason, "revoked_at": int(now if now is not None else time.time())}
    with target.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    try:
        target.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return target


def describe(payload: dict) -> str:
    left = max(0, int(payload["exp"]) - int(time.time()))
    tids = payload.get("tids") or []
    scope = "全部卡" if "*" in tids else "、".join(tids)
    return (f"通过：agent {payload['sub']} · 仓库 {'、'.join(payload['repos'])} · "
            f"{scope} · 剩余 {left // 86400} 天 {left % 86400 // 3600} 小时")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agent 租约令牌 hv_（可吊销 / scope 写死 / 最长 30 天）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mint = sub.add_parser("mint", help="签一枚租约令牌")
    p_mint.add_argument("--agent", required=True)
    p_mint.add_argument("--repo", action="append", required=True)
    p_mint.add_argument("--tid", action="append")
    p_mint.add_argument("--days", type=int, default=DEFAULT_DAYS)
    p_mint.add_argument("--kid", default=DEFAULT_KID, choices=list(KNOWN_KIDS))

    p_verify = sub.add_parser("verify", help="校验一枚令牌")
    p_verify.add_argument("token")

    p_revoke = sub.add_parser("revoke", help="吊销一枚令牌（按 jti）")
    p_revoke.add_argument("jti")
    p_revoke.add_argument("--reason", default="")

    sub.add_parser("list", help="列吊销表")
    sub.add_parser("init-secret", help="生成 ~/.hive/agent_secret（0600），已存在不覆盖")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "init-secret":
            path = init_secret()
            print(f"已生成密钥：{path}（权限 0600，别提交进仓库）")
            return 0
        if args.cmd == "mint":
            token = mint(args.agent, args.repo, args.tid, args.days, kid=args.kid)
            print(token)                      # 只把令牌放 stdout，方便 $(...) 直接接
            payload = verify(token)
            print(f"\n{describe(payload)}\njti={payload['jti']}（吊销时用这个号）", file=sys.stderr)
            return 0
        if args.cmd == "revoke":
            path = revoke(args.jti, args.reason)
            print(f"已吊销 {args.jti}，记在 {path}")
            return 0
        if args.cmd == "list":
            revoked, bad = load_revoked()
            print(f"吊销表 {resolve_revoked_path()}：{len(revoked)} 条" + (f"，{bad} 行坏了被跳过" if bad else ""))
            for jti in sorted(revoked):
                print(f"  {jti}")
            return 0
        print(describe(verify(args.token)))
        return 0
    except AgentTokenError as exc:
        print(f"拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())