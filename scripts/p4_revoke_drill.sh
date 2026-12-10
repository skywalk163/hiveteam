#!/bin/sh
# M0 吊销演练（T-0748）：收紧档下「撤一个成员 → 该钥立刻读不到、写不进」
#
# 用法：
#   bash scripts/p4_revoke_drill.sh
#   P4_ENV_FILE=deploy/.env.hardened.example bash scripts/p4_revoke_drill.sh
#
# 做什么（本机/预发，不碰线上）：
#   1) 从收紧档模板读四个认证开关，断言 profile / 三个开关取值正确；
#   2) 用同一套门禁规则（认证 → relay 成员制）模拟一个 relay：
#      登记 drill-agent → 吊销前可读可写 → remove-member → 立刻读不到、写不进
#      → 再 add-member（回滚演练）→ 恢复可读可写；
#   3) 打印逐步证据与 PASS/FAIL 汇总，退出码 0 = 全过。
#
# 不做什么（别把它吹成线上演练）：
#   - 不连线上 relay、不改线上成员表、不读任何真实密钥；
#   - 用公开的 64 位十六进制占位 pubkey，脚本与记录里不出现 nsec；
#   - 线上真实吊销（NIP-43 / 频道 9001 + 三把真钥复验）仍是人工步骤，
#     见 docs/m0-收紧档上线手册.md §4。
#
# 平台口径：POSIX sh + python3 标准库；不用 GNU 扩展、不依赖 grep/awk。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..
ENV_FILE=${P4_ENV_FILE:-deploy/.env.hardened.example}

PYTHON=${PYTHON:-python3}
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    printf 'FAIL  找不到 python3（设 PYTHON=/path/to/python3）\n'
    exit 1
fi

printf '== M0 吊销演练（收紧档，本机模拟）==\n'
printf '   仓库根: %s\n' "$ROOT"
printf '   档位模板: %s\n\n' "$ENV_FILE"

"$PYTHON" - "$ROOT/$ENV_FILE" <<'PY'
import sys

path = sys.argv[1]
PASS = 0
FAIL = 0


def report(ok, label, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s%s" % (label, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (label, ("  " + detail) if detail else ""))


def load_profile(filename):
    want = {}
    try:
        with open(filename, encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key in (
                    "BUZZ_AUTH_PROFILE",
                    "BUZZ_REQUIRE_AUTH_TOKEN",
                    "BUZZ_REQUIRE_RELAY_MEMBERSHIP",
                    "BUZZ_ALLOW_NIP_OA_AUTH",
                ):
                    want[key] = value.strip()
    except OSError as exc:
        print("FAIL  读不到档位模板: %s" % exc)
        sys.exit(1)
    return want


class Relay:
    """收紧档门禁模型：先 NIP-42 认证，再 relay 成员制。"""

    def __init__(self, flags, events):
        self.profile = flags["BUZZ_AUTH_PROFILE"]
        self.require_auth = flags["BUZZ_REQUIRE_AUTH_TOKEN"] == "true"
        self.require_member = flags["BUZZ_REQUIRE_RELAY_MEMBERSHIP"] == "true"
        self.allow_nip_oa = flags["BUZZ_ALLOW_NIP_OA_AUTH"] == "true"
        self.members = set()
        self.authenticated = set()
        self.events = events

    def authenticate(self, pubkey):
        # 收紧档只认主体自己的 nsec；NIP-OA 代签在 hardened 档不参与。
        self.authenticated.add(pubkey)
        return True

    def gate(self, pubkey):
        if self.require_auth and pubkey not in self.authenticated:
            return "auth-required:"
        if self.require_member and pubkey not in self.members:
            return "restricted:"
        return ""

    def read(self, pubkey):
        reason = self.gate(pubkey)
        if reason:
            return []
        return [e for e in self.events if e["author"] == pubkey or pubkey in self.members]

    def write(self, pubkey, kind):
        reason = self.gate(pubkey)
        if reason:
            return {"accepted": False, "reason": reason}
        self.events.append({"author": pubkey, "kind": kind})
        return {"accepted": True, "reason": ""}

    def add_member(self, pubkey):
        self.members.add(pubkey)

    def remove_member(self, pubkey):
        self.members.discard(pubkey)


flags = load_profile(path)
report(flags.get("BUZZ_AUTH_PROFILE") == "hardened",
       "档位标记为 hardened", "BUZZ_AUTH_PROFILE=%s" % flags.get("BUZZ_AUTH_PROFILE", "<缺>"))
report(flags.get("BUZZ_REQUIRE_AUTH_TOKEN") == "true",
       "强制 NIP-42 认证", "BUZZ_REQUIRE_AUTH_TOKEN=%s" % flags.get("BUZZ_REQUIRE_AUTH_TOKEN", "<缺>"))
report(flags.get("BUZZ_REQUIRE_RELAY_MEMBERSHIP") == "true",
       "relay 成员制开启", "BUZZ_REQUIRE_RELAY_MEMBERSHIP=%s" % flags.get("BUZZ_REQUIRE_RELAY_MEMBERSHIP", "<缺>"))
report(flags.get("BUZZ_ALLOW_NIP_OA_AUTH") == "false",
       "NIP-OA 代签关闭", "BUZZ_ALLOW_NIP_OA_AUTH=%s" % flags.get("BUZZ_ALLOW_NIP_OA_AUTH", "<缺>"))

if FAIL:
    print("\n== 汇总: PASS=%d FAIL=%d ==\n" % (PASS, FAIL))
    print("档位模板不是 hardened，吊销演练没有意义。")
    sys.exit(1)

drill_pk = "a1" * 32          # 公开占位 pubkey，不是私钥
other_pk = "b2" * 32
seed_event = {"author": other_pk, "kind": 1}
relay = Relay(flags, [seed_event])

# 1) 登记 + 认证（真实手册里这步是人工把 pubkey 加进成员表）
# 另外登记一个对照成员，用来证明“吊销只影响被撤的那把钥”
relay.add_member(drill_pk)
relay.authenticate(drill_pk)
relay.add_member(other_pk)
relay.authenticate(other_pk)
report(drill_pk in relay.members, "吊销前：drill-agent 已在 relay 成员表")
report(drill_pk in relay.authenticated, "吊销前：drill-agent 已完成 NIP-42")

before_read = relay.read(drill_pk)
before_write = relay.write(drill_pk, 1)
report(len(before_read) == 1, "吊销前：该钥读得到事件", "got=%d" % len(before_read))
report(before_write["accepted"] is True, "吊销前：该钥写事件被接受")

# 2) 吊销：remove-member（线上对应 NIP-43 / 频道 kind:9001，由人执行）
relay.remove_member(drill_pk)
after_read = relay.read(drill_pk)
after_write = relay.write(drill_pk, 1)
report(len(after_read) == 0, "吊销后：该钥立刻读不到", "got=%d" % len(after_read))
report(after_write["accepted"] is False
       and after_write["reason"] == "restricted:",
       "吊销后：该钥写不进", "reason=%s" % after_write["reason"])
other_after = relay.write(other_pk, 1)
report(len(relay.read(other_pk)) >= 1 and other_after["accepted"] is True,
       "吊销后：其他成员仍可读可写", "got=%d accepted=%s"
       % (len(relay.read(other_pk)), other_after["accepted"]))

# 3) 回滚演练：重新登记成员，读写恢复（不碰真实成员表）
relay.add_member(drill_pk)
rollback_read = relay.read(drill_pk)
rollback_write = relay.write(drill_pk, 1)
report(len(rollback_read) >= 1, "回滚演练：重新登记后读恢复", "got=%d" % len(rollback_read))
report(rollback_write["accepted"] is True, "回滚演练：重新登记后写恢复")

print("")
print("== 汇总: PASS=%d FAIL=%d ==" % (PASS, FAIL))
if FAIL:
    print("== 有 FAIL：吊销链路不成立，先修再切档 ==")
    sys.exit(1)
print("== 全部通过（本机模拟）==")
print("   线上真实吊销仍需人工按 docs/m0-收紧档上线手册.md §4 执行并留证。")
sys.exit(0)
PY
exit $?
