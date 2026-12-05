#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D2 契约校验器：hive 卡片 ↔ Buzz 签名事件（契约 v0）。

纯标准库，不联网。做五件事：

1. 用 contracts/events.schema.json 校验 contracts/fixtures/*.json 的
   事件外壳，以及 content 解析后的 JSON（$defs.content 的 oneOf 分型）；
2. 按 NIP-01 规范序列化重算事件 id，并独立验签（BIP340 / secp256k1）；
3. 检查标签语义：h / e(root) / t(hive.card.<event>) / t(hive.v0) / p 与签名者一致；
4. 检查幂等：idem = "<tid>:<event>:<revision>"，同一 idem 的重复投递必须是同一个 id；
5. 检查文档：docs/事件映射契约.md 存在，且每个 kind 都能指到
   ARCHITECTURE.md / NOSTR.md 的具体章节（§0 引用的章节名必须出现）。

退出码：0 = 全部通过；1 = 有检查失败（逐条打印）。
"""

import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA_PATH = os.path.join(ROOT, "contracts", "events.schema.json")
FIXTURE_DIR = os.path.join(ROOT, "contracts", "fixtures")
DOC_PATH = os.path.join(ROOT, "docs", "事件映射契约.md")

EVENT_TO_KIND = {
    "card.created": 45001,
    "card.claimed": 45003,
    "card.approved": 45003,
    "card.landed": 45003,
    "card.blocked": 45003,
}
EVENT_TO_STATE = {
    "card.created": "ready",
    "card.claimed": "claimed",
    "card.approved": "approved",
    "card.landed": "landed",
    "card.blocked": "blocked",
}
# relay 白名单（crates/buzz-relay/src/handlers/ingest.rs::required_scope_for_kind）里
# 契约实际使用的 kind；job 系列 43001-43006 不在其中，见文档 §9。
ALLOWED_KINDS = {45001, 45003}

HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX128 = re.compile(r"^[0-9a-f]{128}$")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

failures = []
checks = 0


def fail(where, msg):
    failures.append("%s: %s" % (where, msg))


def ok(where, msg):
    global checks
    checks += 1


# --------------------------------------------------------------------------
# JSON Schema 子集（够用即可，零依赖）
# --------------------------------------------------------------------------
class SchemaError(Exception):
    pass


def resolve_ref(root, ref):
    if not ref.startswith("#/"):
        raise SchemaError("只支持本地 $ref：%s" % ref)
    node = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if part not in node:
            raise SchemaError("$ref 解析失败：%s" % ref)
        node = node[part]
    return node


def type_of(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


def validate(value, schema, root, path="$"):
    """极简 JSON Schema 校验；返回错误列表。"""
    errors = []

    if "$ref" in schema:
        return validate(value, resolve_ref(root, schema["$ref"]), root, path)

    if "allOf" in schema:
        for sub in schema["allOf"]:
            errors.extend(validate(value, sub, root, path))
        schema = {k: v for k, v in schema.items() if k != "allOf"}

    if "oneOf" in schema:
        branches = schema["oneOf"]
        matched = 0
        branch_errs = []
        for sub in branches:
            errs = validate(value, sub, root, path)
            if not errs:
                matched += 1
            else:
                branch_errs.append(errs)
        if matched != 1:
            errors.append("%s: oneOf 命中 %d 个分支（要求恰好 1 个）" % (path, matched))
        return errors

    if "const" in schema and value != schema["const"]:
        errors.append("%s: 期望常量 %r，实际 %r" % (path, schema["const"], value))

    if "enum" in schema and value not in schema["enum"]:
        errors.append("%s: %r 不在枚举 %r 内" % (path, value, schema["enum"]))

    expected = schema.get("type")
    if expected:
        actual = type_of(value)
        if expected == "number" and actual == "integer":
            pass
        elif actual != expected:
            errors.append("%s: 类型应为 %s，实际 %s" % (path, expected, actual))
            return errors

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append("%s: 长度 %d < minLength %d" % (path, len(value), schema["minLength"]))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append("%s: 长度 %d > maxLength %d" % (path, len(value), schema["maxLength"]))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append("%s: %r 不匹配 %s" % (path, value, schema["pattern"]))

    if isinstance(value, int) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append("%s: %r < minimum %r" % (path, value, schema["minimum"]))
        if "maximum" in schema and value > schema["maximum"]:
            errors.append("%s: %r > maximum %r" % (path, value, schema["maximum"]))

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append("%s: 元素数 %d < minItems %d" % (path, len(value), schema["minItems"]))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append("%s: 元素数 %d > maxItems %d" % (path, len(value), schema["maxItems"]))
        item_schema = schema.get("items")
        if item_schema:
            for i, item in enumerate(value):
                errors.extend(validate(item, item_schema, root, "%s[%d]" % (path, i)))

    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append("%s: 缺必填字段 %s" % (path, key))
        props = schema.get("properties", {})
        for key, sub in props.items():
            if key in value:
                errors.extend(validate(value[key], sub, root, "%s.%s" % (path, key)))
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                errors.append("%s: 出现未声明字段 %s" % (path, ", ".join(extra)))

    return errors


# --------------------------------------------------------------------------
# secp256k1 / BIP340（独立验签）
# --------------------------------------------------------------------------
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
    if a[0] == b[0] and (a[1] + b[1]) % P_CURVE == 0:
        return None
    if a == b:
        lam = (3 * a[0] * a[0]) * pow(2 * a[1], P_CURVE - 2, P_CURVE) % P_CURVE
    else:
        lam = (b[1] - a[1]) * pow(b[0] - a[0], P_CURVE - 2, P_CURVE) % P_CURVE
    x = (lam * lam - a[0] - b[0]) % P_CURVE
    return (x, (lam * (a[0] - x) - a[1]) % P_CURVE)


def point_mul(k, pt):
    result = None
    while k:
        if k & 1:
            result = point_add(result, pt)
        pt = point_add(pt, pt)
        k >>= 1
    return result


def lift_x(x_hex):
    x = int(x_hex, 16)
    if x >= P_CURVE:
        return None
    y2 = (pow(x, 3, P_CURVE) + 7) % P_CURVE
    y = pow(y2, (P_CURVE + 1) // 4, P_CURVE)
    if pow(y, 2, P_CURVE) != y2:
        return None
    return (x, y if y % 2 == 0 else P_CURVE - y)


def tagged_hash(tag, payload):
    t = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(t + t + payload).digest()


def bip340_verify(pubkey_hex, msg, sig_hex):
    if not HEX64.match(pubkey_hex) or not HEX128.match(sig_hex):
        return False
    pub = lift_x(pubkey_hex)
    if pub is None:
        return False
    r = int(sig_hex[:64], 16)
    s = int(sig_hex[64:], 16)
    if r >= P_CURVE or s >= N_ORDER:
        return False
    e = int.from_bytes(tagged_hash("BIP0340/challenge", bytes.fromhex(sig_hex[:64]) + bytes.fromhex(pubkey_hex) + msg), "big") % N_ORDER
    # R = s*G - e*P
    r_point = point_add(point_mul(s, G_POINT), point_mul((N_ORDER - e) % N_ORDER, pub))
    if r_point is None or r_point[1] % 2 != 0:
        return False
    return r_point[0] == r


# --------------------------------------------------------------------------
# 事件级检查
# --------------------------------------------------------------------------
def canonical_id(event):
    payload = [0, event["pubkey"], event["created_at"], event["kind"], event["tags"], event["content"]]
    ser = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(ser.encode()).hexdigest()


def tag_values(tags, name):
    out = []
    for tag in tags:
        if isinstance(tag, list) and tag and tag[0] == name:
            out.append(tag)
    return out


def check_event(where, event, schema):
    errs = validate(event, schema, schema)
    for e in errs:
        fail(where, "schema: " + e)
    if errs:
        return None

    # id 与签名
    if canonical_id(event) != event["id"]:
        fail(where, "id 与 NIP-01 规范序列化不一致（%s != %s）" % (canonical_id(event), event["id"]))
    else:
        ok(where, "id 重算一致")
    if not bip340_verify(event["pubkey"], bytes.fromhex(event["id"]), event["sig"]):
        fail(where, "BIP340 签名校验失败")
    else:
        ok(where, "签名校验通过")

    if event["kind"] not in ALLOWED_KINDS:
        fail(where, "kind %d 不在 relay 白名单 %s 内" % (event["kind"], sorted(ALLOWED_KINDS)))

    try:
        content = json.loads(event["content"])
    except ValueError as exc:
        fail(where, "content 不是合法 JSON：%s" % exc)
        return None

    content_errs = validate(content, schema["$defs"]["content"], schema, "content")
    for e in content_errs:
        fail(where, "content schema: " + e)
    if content_errs:
        return content

    event_type = content["event"]
    if EVENT_TO_KIND[event_type] != event["kind"]:
        fail(where, "%s 应为 kind %d，实际 %d" % (event_type, EVENT_TO_KIND[event_type], event["kind"]))
    if EVENT_TO_STATE[event_type] != content["state"]:
        fail(where, "%s 的 state 应为 %s，实际 %s" % (event_type, EVENT_TO_STATE[event_type], content["state"]))
    if content["idem"] != "%s:%s:%d" % (content["tid"], event_type, content["revision"]):
        fail(where, "idem 构造不符：%s" % content["idem"])
    if content["channel"] != "task-" + content["tid"]:
        fail(where, "channel 应为 task-%s，实际 %s" % (content["tid"], content["channel"]))
    if content["actor"]["pubkey"] != event["pubkey"]:
        fail(where, "actor.pubkey %s != 签名者 %s" % (content["actor"]["pubkey"], event["pubkey"]))

    # 标签
    h_tags = tag_values(event["tags"], "h")
    if len(h_tags) != 1 or not UUID.match(h_tags[0][1]):
        fail(where, "必须恰好一个合法 uuid 的 h 标签，实际 %r" % (h_tags,))
    t_tags = [t[1] for t in tag_values(event["tags"], "t")]
    if "hive.card." + event_type.split(".", 1)[1] not in t_tags:
        fail(where, "缺 t=hive.%s 标签，实际 %r" % (event_type, t_tags))
    if "hive.v0" not in t_tags:
        fail(where, "缺 t=hive.v0 版本标签，实际 %r" % (t_tags,))
    p_tags = [t[1] for t in tag_values(event["tags"], "p")]
    if content["actor"]["pubkey"] not in p_tags:
        fail(where, "p 标签应包含签名者 pubkey，实际 %r" % (p_tags,))

    e_tags = tag_values(event["tags"], "e")
    if event_type == "card.created":
        if e_tags:
            fail(where, "card.created 不允许带 e 标签（它是线程根）")
    else:
        if len(e_tags) != 1:
            fail(where, "%s 必须恰好一个 e 标签，实际 %r" % (event_type, e_tags))
        else:
            tag = e_tags[0]
            if len(tag) != 4 or tag[2] != "" or tag[3] != "root":
                fail(where, "e 标签必须是 [<root>, \"\", \"root\"]，实际 %r" % (tag,))
            elif not HEX64.match(tag[1]):
                fail(where, "e 标签根事件 id 不合法：%r" % (tag[1],))

    # 作者身份规则（§4.2）
    if event_type in ("card.created", "card.approved") and content["actor"]["kind"] != "human":
        fail(where, "%s 必须由人签名，实际 actor.kind=%s" % (event_type, content["actor"]["kind"]))
    if event_type in ("card.claimed",) and content["actor"]["kind"] != "agent":
        fail(where, "%s 应由 agent 签名，实际 %s" % (event_type, content["actor"]["kind"]))
    if event_type == "card.landed" and content["actor"]["kind"] not in ("agent", "bridge"):
        fail(where, "card.landed 应由 agent/bridge 签名，实际 %s" % content["actor"]["kind"])
    if event_type == "card.blocked" and content["actor"]["kind"] not in ("agent", "bridge"):
        fail(where, "card.blocked 应由 agent/bridge 签名，实际 %s" % content["actor"]["kind"])

    return content


# --------------------------------------------------------------------------
# 文档检查
# --------------------------------------------------------------------------
def check_docs(schema):
    if not os.path.isfile(DOC_PATH):
        fail("docs", "缺 docs/事件映射契约.md")
        return
    with open(DOC_PATH, encoding="utf-8") as fh:
        doc = fh.read()
    ok("docs", "文档存在")

    required = [
        ("ARCHITECTURE.md", "§0 依据：ARCHITECTURE.md"),
        ("NOSTR.md", "§0 依据：NOSTR.md"),
        ("Kind Ranges", "ARCHITECTURE.md 的 Kind Ranges 章节名"),
        ("Buzz Custom Kinds", "ARCHITECTURE.md 的 Buzz Custom Kinds 章节名"),
        ("NIP-29 Direct", "NOSTR.md 的 NIP-29 Direct 章节名"),
        ("required_scope_for_kind", "relay 白名单函数名（ingest.rs）"),
        ("duplicate:", "重复投递语义原文"),
    ]
    for needle, label in required:
        if needle not in doc:
            fail("docs", "缺 %s（找不到 %r）" % (label, needle))

    kinds = set(str(k) for k in schema["properties"]["kind"]["enum"])
    for kind in sorted(kinds):
        if kind not in doc:
            fail("docs", "schema 用了 kind %s，但文档没有解释" % kind)
        else:
            ok("docs", "kind %s 在文档中有出处" % kind)

    for section in ("## 1. 映射表", "## 3. content schema", "## 4. 频道与授权",
                    "## 5. 幂等", "## 6. 失败与重试", "## 7. 版本与兼容",
                    "## 8. 字段来源归属", "## 9. 待定项"):
        if section not in doc:
            fail("docs", "缺章节 %r" % section)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main():
    if not os.path.isfile(SCHEMA_PATH):
        print("FAIL: 缺 contracts/events.schema.json")
        return 1
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        schema = json.load(fh)
    ok("schema", "加载 events.schema.json")

    if not os.path.isdir(FIXTURE_DIR):
        print("FAIL: 缺 contracts/fixtures/")
        return 1
    names = sorted(n for n in os.listdir(FIXTURE_DIR) if n.endswith(".json"))
    if not names:
        print("FAIL: fixtures 为空")
        return 1

    by_idem = {}
    seen_types = set()
    for name in names:
        where = "fixtures/" + name
        with open(os.path.join(FIXTURE_DIR, name), encoding="utf-8") as fh:
            event = json.load(fh)
        content = check_event(where, event, schema)
        if not content:
            continue
        seen_types.add(content["event"])
        by_idem.setdefault(content["idem"], []).append((name, event["id"], event["created_at"]))

    for expected in EVENT_TO_KIND:
        if expected not in seen_types:
            fail("fixtures", "缺 %s 的样本" % expected)
        else:
            ok("fixtures", "%s 有样本" % expected)

    for idem, items in by_idem.items():
        ids = {i for _, i, _ in items}
        stamps = {c for _, _, c in items}
        if len(items) > 1 and (len(ids) != 1 or len(stamps) != 1):
            fail("fixtures", "idem %s 的重复投递 id/created_at 不一致：%r" % (idem, items))
        elif len(items) > 1:
            ok("fixtures", "idem %s 重复投递同 id（幂等键成立）" % idem)

    check_docs(schema)

    print("-" * 64)
    print("checks passed: %d" % checks)
    if failures:
        print("FAILURES: %d" % len(failures))
        for item in failures:
            print("  - " + item)
        return 1
    print("contract v0 OK：%d 个 fixture，%d 项检查全部通过" % (len(names), checks))
    return 0


if __name__ == "__main__":
    sys.exit(main())
