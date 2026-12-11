#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M0 担保注册：人钥签 kind:9000（add-member）/ kind:9001（remove-member）。

用途：把一个**外部 agent 的公钥**加进 relay 的成员视野，授予「读 + 领单」的最小权限。
担保由**人钥**（owner 自己的 nsec）签名，**不涉及 NIP-OA 代签**，因此与收紧档
`BUZZ_ALLOW_NIP_OA_AUTH=false` 不冲突，也**不需要改 relay 配置**。

三层不要混（详见 docs/m0-担保注册SOP.md）：
  1. relay 成员表（`BUZZ_REQUIRE_RELAY_MEMBERSHIP=true` 才查）—— 用 relay 自带成员命令；
  2. 频道成员表（private 频道自带，D9 语义）—— 本脚本的 kind:9000 / 9001；
  3. 卡属性授权（`open` / `auto-land`）—— 属 T-0751 / T-0752，不在本脚本。

安全纪律：
  * 私钥只从 `--key-file` 或 `--key-env` 指向的环境变量读，**不落盘、不回显、不写日志**；
  * `build` / `verify` / `self-test` 全离线，**不读私钥也能跑**；
  * 输出永远只有 pubkey 与事件 JSON。

用法：
  # 1) 只看要发什么（离线，无钥）
  python scripts/m0_guarantee.py build --channel <uuid> --pubkey <64 hex>

  # 2) 人钥签（钥来自文件，权限 600；或来自环境变量）
  python scripts/m0_guarantee.py sign --event evt.json --key-file ~/.hiveteam/keys/d6-human.key
  python scripts/m0_guarantee.py sign --event evt.json --key-env M0_HUMAN_KEY

  # 3) 一步到位：签 + 发（需 websockets；发前会自动做 NIP-42 AUTH）
  python scripts/m0_guarantee.py publish --relay wss://<域名> \
      --channel <uuid> --pubkey <64 hex> --key-file ~/.hiveteam/keys/d6-human.key

  # 4) 撤销（kind:9001，同一条链路）
  python scripts/m0_guarantee.py publish --relay wss://<域名> \
      --channel <uuid> --pubkey <64 hex> --revoke --key-file ~/.hiveteam/keys/d6-human.key

  # 5) 离线自检：临时钥签名 → 验签 → 篡改必被拒
  python scripts/m0_guarantee.py self-test

退出码：0 成功；1 断言失败/参数错误；2 环境缺依赖（如 publish 缺 websockets）。
"""
import argparse
import hashlib
import json
import os
import secrets
import sys

# ---------------------------------------------------------------- secp256k1 --
P_CURVE = 2 ** 256 - 2 ** 32 - 977
N_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G_POINT = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)


def point_add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    x1, y1 = a
    x2, y2 = b
    if x1 == x2 and (y1 + y2) % P_CURVE == 0:
        return None
    if a == b:
        lam = (3 * x1 * x1) * pow(2 * y1, P_CURVE - 2, P_CURVE) % P_CURVE
    else:
        lam = (y2 - y1) * pow((x2 - x1) % P_CURVE, P_CURVE - 2, P_CURVE) % P_CURVE
    x3 = (lam * lam - x1 - x2) % P_CURVE
    y3 = (lam * (x1 - x3) - y1) % P_CURVE
    return (x3, y3)


def point_mul(k, pt):
    r = None
    while k:
        if k & 1:
            r = point_add(r, pt)
        pt = point_add(pt, pt)
        k >>= 1
    return r


def pubkey_hex(sk_hex):
    sk = int(sk_hex, 16) % N_ORDER
    if sk == 0:
        raise ValueError("私钥为 0，不合法")
    return "%064x" % point_mul(sk, G_POINT)[0]


def _tagged_hash(tag, payload):
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def bip340_sign(sk_hex, msg_bytes):
    sk = int(sk_hex, 16) % N_ORDER
    if sk == 0:
        raise ValueError("私钥为 0，不合法")
    if point_mul(sk, G_POINT)[1] % 2:
        sk = (N_ORDER - sk) % N_ORDER
    px = "%064x" % point_mul(sk, G_POINT)[0]
    x = int(px, 16)
    y2 = (pow(x, 3, P_CURVE) + 7) % P_CURVE
    y = pow(y2, (P_CURVE + 1) // 4, P_CURVE)
    if (y * y) % P_CURVE != y2:
        raise ValueError("x 不在曲线上")
    if y % 2:
        y = P_CURVE - y
    px_bytes = bytes.fromhex(px)
    aux = b"\x00" * 32
    a = int.from_bytes(_tagged_hash("BIP0340/aux", aux), "big") ^ sk
    a_bytes = a.to_bytes(32, "big")
    t = int.from_bytes(_tagged_hash("BIP0340/nonce", a_bytes + px_bytes + msg_bytes), "big")
    if t == 0 or t >= N_ORDER:
        raise ValueError("nonce 越界")
    R = point_mul(t, G_POINT)
    rx_bytes = R[0].to_bytes(32, "big")
    if R[1] % 2:
        t = (N_ORDER - t) % N_ORDER
    e = int.from_bytes(_tagged_hash("BIP0340/challenge", rx_bytes + px_bytes + msg_bytes), "big") % N_ORDER
    sig = (t + e * sk) % N_ORDER
    return rx_bytes.hex() + ("%064x" % sig)


def bip340_verify(pubkey, msg_bytes, sig_hex):
    if len(sig_hex) != 128:
        return False
    try:
        px = int(pubkey, 16)
        r = int(sig_hex[:64], 16)
        s = int(sig_hex[64:], 16)
    except ValueError:
        return False
    if px >= P_CURVE or r >= P_CURVE or s >= N_ORDER:
        return False
    y2 = (pow(px, 3, P_CURVE) + 7) % P_CURVE
    y = pow(y2, (P_CURVE + 1) // 4, P_CURVE)
    if (y * y) % P_CURVE != y2:
        return False
    if y % 2:
        y = P_CURVE - y
    e = int.from_bytes(
        _tagged_hash("BIP0340/challenge", r.to_bytes(32, "big") + bytes.fromhex(pubkey) + msg_bytes),
        "big",
    ) % N_ORDER
    R = point_add(point_mul(s, G_POINT), point_mul((N_ORDER - e) % N_ORDER or N_ORDER, (px, y)))
    if R is None or R[1] % 2:
        return False
    return R[0] == r


# ------------------------------------------------------------------- events --
KIND_ADD_MEMBER = 9000
KIND_REMOVE_MEMBER = 9001
KIND_AUTH = 22242
ROLES = ("member", "admin", "owner")


def event_id(evt):
    payload = json.dumps(
        [0, evt["pubkey"], evt["created_at"], evt["kind"], evt["tags"], evt["content"]],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_member_event(channel, pubkey, kind=KIND_ADD_MEMBER, role="member", created_at=None):
    """NIP-29：@nick list 的 add-user / remove-user。role 只在 add 时有意义。"""
    if len(pubkey) != 64:
        raise ValueError("extern agent 公钥必须是 64 位十六进制（x-only）")
    int(pubkey, 16)  # 非 hex 直接抛
    tags = [["h", channel], ["p", pubkey, role]]
    return {
        "kind": kind,
        "created_at": int(created_at if created_at is not None else _now()),
        "tags": tags,
        "content": "",
        "pubkey": "0" * 64,  # 待签时由 sign 填入
        "id": "",
        "sig": "",
    }


def _now():
    import time

    return time.time()


def sign_event(evt, sk_hex):
    evt = dict(evt)
    evt["pubkey"] = pubkey_hex(sk_hex)
    evt["id"] = event_id(evt)
    evt["sig"] = bip340_sign(sk_hex, bytes.fromhex(evt["id"]))
    return evt


def check_event(evt, channel=None, pubkey=None):
    """结构 + 验签。返回 (ok, 问题列表)。"""
    problems = []
    for key in ("kind", "created_at", "tags", "content", "pubkey", "id", "sig"):
        if key not in evt:
            problems.append("事件缺字段 %s" % key)
    if problems:
        return False, problems
    if evt["kind"] not in (KIND_ADD_MEMBER, KIND_REMOVE_MEMBER):
        problems.append("kind=%s 不是 9000/9001" % evt["kind"])
    if event_id(evt) != evt["id"]:
        problems.append("事件 id 与内容不符（被篡改或序列化不规范）")
    elif not bip340_verify(evt["pubkey"], bytes.fromhex(evt["id"]), evt["sig"]):
        problems.append("BIP340 验签失败")
    hs = [t[1] for t in evt["tags"] if len(t) >= 2 and t[0] == "h"]
    ps = [t for t in evt["tags"] if len(t) >= 2 and t[0] == "p"]
    if not hs:
        problems.append("缺 h tag（频道 id）；没有 h 的事件不会被当成频道成员操作")
    if not ps:
        problems.append("缺 p tag（被担保的 agent 公钥）")
    for t in ps:
        if len(t) >= 3 and t[2] not in ROLES:
            problems.append("p tag 的角色 %r 不在 %s 内" % (t[2], "/".join(ROLES)))
    if channel and hs and hs[0] != channel:
        problems.append("h tag=%s 与期望频道 %s 不符" % (hs[0], channel))
    if pubkey and ps and ps[0][1] != pubkey:
        problems.append("p tag=%s 与期望公钥 %s 不符" % (ps[0][1], pubkey))
    return (not problems), problems


# --------------------------------------------------------------------- keys --
def load_key(args):
    """只读一次，返回 hex 字符串；不打印、不写文件。"""
    if getattr(args, "key_env", None):
        val = os.environ.get(args.key_env)
        if not val:
            raise SystemExit("环境变量 %s 为空——它该放 64 位 hex 私钥" % args.key_env)
        return val.strip()
    if getattr(args, "key_file", None):
        path = os.path.expanduser(args.key_file)
        mode = os.stat(path).st_mode & 0o777
        if mode & 0o077:
            sys.stderr.write("警告：%s 权限是 %o，建议 chmod 600\n" % (path, mode))
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    raise SystemExit("需要一个私钥来源：--key-file <path> 或 --key-env <变量名>")


# ------------------------------------------------------------------- publish --
async def _publish_with_auth(relay, evt, sk_hex):
    import asyncio
    import time

    import websockets

    async with websockets.connect(relay, open_timeout=15, close_timeout=5) as ws:
        challenge = None
        deadline = time.time() + 15
        while time.time() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if msg[0] == "AUTH" and len(msg) > 1 and isinstance(msg[1], str):
                challenge = msg[1]
                break
        if challenge is None:
            raise RuntimeError("relay 没有下发 AUTH challenge")
        auth = sign_event(
            {
                "kind": KIND_AUTH,
                "created_at": int(time.time()),
                "tags": [["relay", relay], ["challenge", challenge]],
                "content": "",
                "pubkey": "",
                "id": "",
                "sig": "",
            },
            sk_hex,
        )
        await ws.send(json.dumps(["AUTH", auth], ensure_ascii=False))
        ok_auth = None
        deadline = time.time() + 15
        while time.time() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if msg[0] == "OK" and len(msg) > 1 and msg[1] == auth["id"]:
                ok_auth = msg
                break
        if not ok_auth or not ok_auth[2]:
            raise RuntimeError("NIP-42 认证被拒：%s" % (ok_auth[3] if ok_auth and len(ok_auth) > 3 else "无回应"))
        await ws.send(json.dumps(["EVENT", evt], ensure_ascii=False))
        deadline = time.time() + 15
        while time.time() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if msg[0] == "OK" and len(msg) > 1 and msg[1] == evt["id"]:
                return bool(msg[2]), (msg[3] if len(msg) > 3 else "")
            if msg[0] == "NOTICE":
                return False, "NOTICE: %s" % (msg[1] if len(msg) > 1 else "")
        raise RuntimeError("relay 对 EVENT 无回应")


# --------------------------------------------------------------------- modes --
def cmd_build(args):
    evt = build_member_event(
        args.channel,
        args.pubkey,
        kind=KIND_REMOVE_MEMBER if args.revoke else KIND_ADD_MEMBER,
        role=args.role,
    )
    evt["created_at"] = int(_now())
    print(json.dumps(evt, ensure_ascii=False, indent=2))
    return 0


def cmd_sign(args):
    raw = sys.stdin.read() if args.event == "-" else open(args.event, encoding="utf-8").read()
    evt = json.loads(raw)
    ok, problems = check_event(evt) if evt.get("sig") else (True, [])
    if not ok and not args.force:
        raise SystemExit("待签事件本身已有问题：%s（--force 可强制重签）" % "；".join(problems))
    sk = load_key(args)
    signed = sign_event(evt, sk)
    ok, problems = check_event(signed)
    if not ok:
        raise SystemExit("签出来自己都验不过：" + "；".join(problems))
    print(json.dumps(signed, ensure_ascii=False, indent=2))
    return 0


def cmd_verify(args):
    raw = sys.stdin.read() if args.event == "-" else open(args.event, encoding="utf-8").read()
    evt = json.loads(raw)
    ok, problems = check_event(evt, channel=args.channel, pubkey=args.pubkey)
    if ok:
        print("PASS  kind:%s 由 %s 签名，验签通过" % (evt["kind"], evt["pubkey"]))
        return 0
    for p in problems:
        print("FAIL  " + p)
    return 1


def cmd_pubkey(args):
    sk = load_key(args)
    print(pubkey_hex(sk))
    return 0


# --------------------------------------------------------------------------- #
# 治理门禁（T-0774/T-0771）：加成员/移除成员属于高危操作，需董事会凭证。
# 策略：**policy 里配了有效席位就强制**；一个都没配则只告警放行，
# 避免治理未就绪时把真实入会流程锁死（回滚方式：删掉 policy.json 即退回告警放行）。
# --------------------------------------------------------------------------- #
def _governance_gate(op, params, receipt_path):
    import json as _json
    import sys as _sys
    from pathlib import Path as _Path

    root = str(_Path(__file__).resolve().parents[1])
    if root not in _sys.path:
        _sys.path.insert(0, root)
    try:
        from governance.gate import open_gate
    except Exception as exc:                      # 治理包缺失/损坏 → 告警放行
        return True, "治理模块不可用（%s），仅告警放行" % exc

    try:
        gate = open_gate()
        policy = gate.policy()
    except Exception as exc:
        return True, "治理策略读不了（%s），仅告警放行" % exc
    if not policy.configured_seats():
        return True, "治理未配置席位：仅告警放行（配好席位后自动转为强制）"

    rec = None
    if receipt_path:
        try:
            rec = _json.loads(_Path(receipt_path).expanduser().read_text(encoding="utf-8"))
        except OSError as exc:
            return False, "凭证读不了：%s" % exc
        except ValueError as exc:
            return False, "凭证不是合法 JSON：%s" % exc
    report = gate.check(op, rec)
    if report.get("ok"):
        return True, "治理凭证 %s 通过（%s）" % (
            str(report.get("receipt_id") or "")[:12], ",".join(report.get("signed") or []))
    return False, "治理门禁拒绝：" + "；".join(report.get("problems") or ["未知原因"])


def cmd_publish(args):
    sk = load_key(args)
    evt = sign_event(
        build_member_event(
            args.channel,
            args.pubkey,
            kind=KIND_REMOVE_MEMBER if args.revoke else KIND_ADD_MEMBER,
            role=args.role,
        ),
        sk,
    )
    ok, problems = check_event(evt)
    if not ok:
        for p in problems:
            print("FAIL  " + p)
        return 1
    op = "member.remove" if args.revoke else "member.add"
    gate_ok, gate_note = _governance_gate(
        op, {"channel": args.channel, "pubkey": args.pubkey,
             "role": args.role, "revoke": bool(args.revoke)}, args.receipt)
    print(("PASS  " if gate_ok else "FAIL  ") + gate_note)
    if not gate_ok:
        return 1
    try:
        accepted, reason = _run_publish(args.relay, evt, sk)
    except SystemExit:
        raise
    if accepted:
        print("PASS  relay 接受 kind:%s（%s），担保对象 %s" % (evt["kind"], args.relay, args.pubkey))
        return 0
    print("FAIL  relay 拒绝：%s" % reason)
    return 1


def _run_publish(relay, evt, sk):
    import asyncio

    try:
        return asyncio.run(_publish_with_auth(relay, evt, sk))
    except ImportError:
        raise SystemExit("publish 需要 websockets（pip install websockets）")


def cmd_self_test(args):
    """离线自检：临时钥 → 签 9000/9001 → 验签 → 篡改必被拒。不读任何真实密钥。"""
    checks = []

    def check(ok, label, detail=""):
        checks.append((ok, label, detail))

    sk = "%064x" % (secrets.randbelow(N_ORDER - 1) + 1)
    pk = pubkey_hex(sk)
    check(len(pk) == 64, "临时钥派生出 64 位 x-only 公钥", pk[:8] + "…")
    check(pk == pubkey_hex(sk), "同一私钥派生稳定")

    channel = "c0ffee00-0000-4000-8000-000000000001"
    ext = "%064x" % (secrets.randbelow(N_ORDER - 1) + 1)
    add = sign_event(build_member_event(channel, ext), sk)
    check(add["kind"] == 9000, "kind:9000 构造正确")
    check(["h", channel] in add["tags"], "带 h tag（频道 id）")
    check(["p", ext, "member"] in add["tags"], "p tag 嵌入外部 agent 公钥 + 角色 member")
    ok, problems = check_event(add, channel=channel, pubkey=ext)
    check(ok, "签名后自验通过", "；".join(problems))

    other_sk = "%064x" % (secrets.randbelow(N_ORDER - 1) + 1)
    forged = dict(add)
    forged["pubkey"] = pubkey_hex(other_sk)
    ok, _ = check_event(forged)
    check(not ok, "换签名者（冒充）被拒")

    wrong_key = dict(forged)
    wrong_key["id"] = event_id(wrong_key)  # 重算 id，签名仍是原钥的
    ok, problems = check_event(wrong_key)
    check(not ok and any("验签" in p for p in problems), "换公钥重算 id、留原签名 → 验签失败")

    tampered = dict(add)
    tampered["tags"] = [["h", channel], ["p", "%064x" % 7, "admin"]]
    ok, _ = check_event(tampered)
    check(not ok, "改角色/改被担保公钥后被拒（id 不符）")

    rmv = sign_event(build_member_event(channel, ext, kind=KIND_REMOVE_MEMBER), sk)
    ok, problems = check_event(rmv, channel=channel, pubkey=ext)
    check(ok and rmv["kind"] == 9001, "kind:9001（撤销）构造与验签通过", "；".join(problems))

    bad_role = build_member_event(channel, ext, role="root")
    ok, _ = check_event(sign_event(bad_role, sk))
    check(not ok, "非法角色 root 被拒")

    try:
        import validate_contract as vc  # 仓库内独立实现，互为交叉验证

        check(
            vc.bip340_verify(add["pubkey"], bytes.fromhex(add["id"]), add["sig"]),
            "独立实现 validate_contract 验签一致（不是自己验自己）",
        )
    except Exception as exc:  # noqa: BLE001 - 缺文件时如实说，不假装通过
        check(False, "交叉验证跑不起来", str(exc))

    passed = sum(1 for c in checks if c[0])
    for ok, label, detail in checks:
        print("%s  %s%s" % ("PASS" if ok else "FAIL", label, ("  " + detail) if detail else ""))
    print("\n== 自检: PASS=%d FAIL=%d ==" % (passed, len(checks) - passed))
    return 0 if passed == len(checks) else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="M0 担保注册：kind:9000/9001 构造与签名（人钥签，不代签）")
    sub = ap.add_subparsers(dest="cmd")

    def add_key_opts(sp):
        sp.add_argument("--key-file", help="人钥文件（600）；只读一次，不打印")
        sp.add_argument("--key-env", help="存放人钥 hex 的环境变量名")

    b = sub.add_parser("build", help="只构造未签名事件（离线，无需私钥）")
    b.add_argument("--channel", required=True, help="频道 uuid（h tag）")
    b.add_argument("--pubkey", required=True, help="被担保的外部 agent 公钥（64 hex）")
    b.add_argument("--role", default="member", choices=list(ROLES))
    b.add_argument("--revoke", action="store_true", help="构造 kind:9001（移除）")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("sign", help="给人钥签一个已构造的事件")
    s.add_argument("--event", required=True, help="事件 JSON 文件，- 表示 stdin")
    s.add_argument("--force", action="store_true", help="即使已有签名也重签")
    add_key_opts(s)
    s.set_defaults(func=cmd_sign)

    v = sub.add_parser("verify", help="离线验签 + 结构校验")
    v.add_argument("--event", required=True)
    v.add_argument("--channel")
    v.add_argument("--pubkey")
    v.set_defaults(func=cmd_verify)

    p = sub.add_parser("publish", help="签 + 发（NIP-42 AUTH 后投递）")
    p.add_argument("--relay", required=True, help="wss://... 或 ws://...")
    p.add_argument("--channel", required=True)
    p.add_argument("--pubkey", required=True)
    p.add_argument("--role", default="member", choices=list(ROLES))
    p.add_argument("--revoke", action="store_true")
    add_key_opts(p)
    p.set_defaults(func=cmd_publish)

    k = sub.add_parser("pubkey", help="由私钥派生公钥（用于核对，不打印私钥）")
    add_key_opts(k)
    k.set_defaults(func=cmd_pubkey)

    t = sub.add_parser("self-test", help="离线自检（临时钥，不读真实密钥）")
    t.set_defaults(func=cmd_self_test)

    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
