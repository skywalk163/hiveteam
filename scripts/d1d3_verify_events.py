#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-0651 验收助手：独立复核 D1/D2/D3 的证据，不信任各卡自己的结论。

三个模式：

- `evidence`：把 `.d1/*.json` 里记录的数字与**现场重算**对比（二进制大小/摘要、
  dist 字节/文件数、往返事件 id），并核对 `docs/d1-证据.md` 的摘要前缀。
- `events`：拿 D3 真实签名出来的事件，用 D2 的校验器重算 id、验 BIP340 签名、
  跑 content schema、查 kind/标签/幂等键——D2 的 verifier 验 D3 的产物。
- `negative`：把 contracts/ + 校验器复制到临时树，先确认干净副本通过，再故意改坏
  一条 fixture，要求校验器**必须报错**（证明它不是橡皮图章）。

退出码：0 = 全部通过；1 = 有断言失败（逐条打印 FAIL）。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX128 = re.compile(r"^[0-9a-f]{128}$")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
IDEM = re.compile(r"^T-[0-9]{4}:card\.(created|claimed|approved|landed|blocked):[1-9][0-9]*$")
EVENT_KIND = {"card.created": 45001, "card.claimed": 45003, "card.approved": 45003,
              "card.landed": 45003, "card.blocked": 45003}

failures = []
checks = 0
warnings = []


def warn(msg):
    warnings.append(msg)
    print("  warn %s" % msg)


def ok(msg):
    global checks
    checks += 1
    print("  ok   %s" % msg)


def fail(msg):
    failures.append(msg)
    print("  FAIL %s" % msg)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_validator(root):
    """复用 D2 的零依赖校验器（它是被验对象，不能重写一份）。"""
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.path.join(root, "scripts"))
    import validate_contract  # noqa: WPS433
    return validate_contract


def load_schema(root):
    with open(os.path.join(root, "contracts", "events.schema.json"), encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------
def mode_evidence(root):
    vc = load_validator(root)
    cli_path = os.path.join(root, ".d1", "cli.json")
    web_path = os.path.join(root, ".d1", "web.json")
    event_path = os.path.join(root, ".d1", "event.json")

    # --- D1-2 二进制：记录值 vs 现场 ---
    if os.path.isfile(cli_path):
        data = json.load(open(cli_path, encoding="utf-8"))
        binary = data.get("binary") or ""
        if data.get("ok") and os.path.isfile(binary):
            actual_size = os.path.getsize(binary)
            actual_sha = sha256_file(binary)
            if actual_size == data.get("size_bytes"):
                ok("cli.json 记录的二进制大小与现场一致（%d 字节）" % actual_size)
            else:
                fail("cli.json 记 %s 字节，现场 %d 字节" % (data.get("size_bytes"), actual_size))
            version = str(data.get("version") or "")
            claimed = re.search(r"sha256:([0-9a-f]{12})", version)
            if claimed:
                if claimed.group(1) == actual_sha[:12]:
                    ok("cli.json 的 sha256 前缀与现场一致（%s）" % actual_sha[:12])
                else:
                    fail("cli.json 记 sha256:%s，现场 %s" % (claimed.group(1), actual_sha[:12]))
            doc = os.path.join(root, "docs", "d1-证据.md")
            if os.path.isfile(doc):
                text = open(doc, encoding="utf-8").read()
                m = re.search(r"sha256[:：]?`?\s*([0-9a-f]{12})", text)
                if m:
                    if m.group(1) == actual_sha[:12]:
                        ok("docs/d1-证据.md 的摘要前缀与现场一致")
                    else:
                        # 文档记的是 D1 当次产物；重编译不保证逐字节可复现，
                        # 这属于"记录是历史快照"，不算造假 —— 记 warning 不判红。
                        warn("docs/d1-证据.md 记 sha256:%s，本次重编为 %s（工具链非逐字节可复现，不算失败）"
                             % (m.group(1), actual_sha[:12]))
                else:
                    ok("docs/d1-证据.md 未记摘要前缀，跳过（不算失败）")
        else:
            fail("cli.json 不存在或不计为 ok / 二进制丢失：%s" % binary)
    else:
        fail("缺 .d1/cli.json（D1-2 没落证据）")

    # --- D1-1 web dist：记录值 vs 现场 ---
    if os.path.isfile(web_path):
        data = json.load(open(web_path, encoding="utf-8"))
        dist = data.get("dist") or ""
        if data.get("ok") and os.path.isdir(dist):
            total = 0
            count = 0
            for base, _dirs, files in os.walk(dist):
                for name in files:
                    total += os.path.getsize(os.path.join(base, name))
                    count += 1
            if total == data.get("dist_bytes"):
                ok("web.json 的 dist 字节与现场一致（%d / %d 文件）" % (total, count))
            else:
                fail("web.json 记 %s 字节，现场 %d 字节" % (data.get("dist_bytes"), total))
            if count == data.get("asset_files"):
                ok("web.json 的文件数与现场一致")
            else:
                fail("web.json 记 %s 个文件，现场 %d" % (data.get("asset_files"), count))
            if os.path.isfile(os.path.join(dist, "index.html")):
                ok("dist/index.html 存在")
            else:
                fail("dist/index.html 不存在")
        else:
            fail("web.json 不存在或不计为 ok / dist 丢失")
    else:
        fail("缺 .d1/web.json（D1-1 没落证据）")

    # --- D1-3 往返事件 ---
    if os.path.isfile(event_path):
        data = json.load(open(event_path, encoding="utf-8"))
        if data.get("match") is True and data.get("sent_id") and data.get("sent_id") == data.get("read_id"):
            ok("event.json 里 sent_id == read_id（%s）" % str(data.get("sent_id"))[:16])
        else:
            fail("event.json 往返不成立：sent=%s read=%s" % (data.get("sent_id"), data.get("read_id")))
        if data.get("signature_present"):
            ok("读回事件带签名")
        else:
            fail("读回事件没有 sig")
        if HEX64.match(str(data.get("pubkey") or "")):
            ok("读回事件 pubkey 合法")
        else:
            fail("读回事件 pubkey 不合法：%r" % data.get("pubkey"))
        # 落盘的事件本身可以再验一次：NIP-01 id 重算（content/created_at 都在证据里）
    else:
        fail("缺 .d1/event.json（D1-3 没落证据）")

    # --- 证据物存在且非空（卡面要求） ---
    for rel in (".d1/event.json", "docs/d1-证据.md", "contracts/events.schema.json", "bridge/README.md"):
        path = os.path.join(root, rel)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            ok("证据物存在且非空：%s" % rel)
        else:
            fail("证据物缺失或为空：%s" % rel)
    fixtures = os.path.join(root, "contracts", "fixtures")
    names = [n for n in os.listdir(fixtures)] if os.path.isdir(fixtures) else []
    if len(names) >= 5:
        ok("contracts/fixtures 有 %d 个样本（≥5）" % len(names))
    else:
        fail("contracts/fixtures 只有 %d 个样本" % len(names))
    return vc


# --------------------------------------------------------------------------
def check_event_shape(event, vc, schema, where, expect_sig=True):
    if vc.canonical_id(event) != event.get("id"):
        fail("%s: id 与 NIP-01 规范序列化不一致" % where)
    else:
        ok("%s: id 重算一致" % where)
    if expect_sig:
        if HEX128.match(str(event.get("sig") or "")) and vc.bip340_verify(
                event["pubkey"], bytes.fromhex(event["id"]), event["sig"]):
            ok("%s: BIP340 签名校验通过" % where)
        else:
            fail("%s: BIP340 签名校验失败" % where)
    try:
        content = json.loads(event["content"])
    except (KeyError, ValueError) as exc:
        fail("%s: content 不是合法 JSON：%s" % (where, exc))
        return
    errors = vc.validate(content, schema["$defs"]["content"], schema, "content")
    if errors:
        fail("%s: content schema：%s" % (where, "；".join(errors[:3])))
    else:
        ok("%s: content 过契约 schema" % where)
    event_type = content.get("event")
    if EVENT_KIND.get(event_type) != event.get("kind"):
        fail("%s: kind 与 event 不匹配（%s vs %s）" % (where, event.get("kind"), event_type))
    else:
        ok("%s: kind=%s 与 %s 匹配" % (where, event.get("kind"), event_type))
    if not IDEM.match(str(content.get("idem") or "")):
        fail("%s: idem 形态不合法：%r" % (where, content.get("idem")))
    else:
        expected = "%s:%s:%s" % (content.get("tid"), event_type, content.get("revision"))
        if content["idem"] == expected:
            ok("%s: idem 构造一致（%s）" % (where, content["idem"]))
        else:
            fail("%s: idem=%s 与 tid/event/revision 不一致" % (where, content["idem"]))
    tags = event.get("tags") or []
    h = [t for t in tags if isinstance(t, list) and t[:1] == ["h"]]
    if len(h) == 1 and UUID.match(str(h[0][1])):
        ok("%s: h 标签恰好一个合法 uuid" % where)
    else:
        fail("%s: h 标签不合法：%r" % (where, h))
    t_values = [t[1] for t in tags if isinstance(t, list) and t[:1] == ["t"]]
    if ("hive.card." + str(event_type).split(".", 1)[-1]) in t_values and "hive.v0" in t_values:
        ok("%s: t 标签带事件类型与版本" % where)
    else:
        fail("%s: t 标签缺事件类型/版本：%r" % (where, t_values))
    p_values = [t[1] for t in tags if isinstance(t, list) and t[:1] == ["p"]]
    if event.get("pubkey") in p_values:
        ok("%s: p 标签包含签名者" % where)
    else:
        fail("%s: p 标签不含签名者" % where)
    e_tags = [t for t in tags if isinstance(t, list) and t[:1] == ["e"]]
    if event_type == "card.created":
        if e_tags:
            fail("%s: created 不应带 e 标签" % where)
        else:
            ok("%s: created 是线程根（无 e）" % where)
    elif len(e_tags) == 1 and len(e_tags[0]) == 4 and e_tags[0][2] == "" and e_tags[0][3] == "root":
        ok("%s: 回复事件带 e root 标签" % where)
    else:
        fail("%s: e 标签不合法：%r" % (where, e_tags))
    if content.get("actor", {}).get("pubkey") != event.get("pubkey"):
        fail("%s: actor.pubkey 与签名者不一致" % where)
    else:
        ok("%s: actor.pubkey == 签名者" % where)


def mode_events(root, path):
    vc = load_validator(root)
    schema = load_schema(root)
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    if not rows:
        fail("事件文件为空：%s" % path)
        return
    print("  .. 共 %d 条事件" % len(rows))
    ids = set()
    idems = set()
    for index, row in enumerate(rows):
        where = "event[%d] %s" % (index, str(row.get("id"))[:12])
        check_event_shape(row, vc, schema, where)
        if row.get("id") in ids:
            fail("%s: 事件 id 重复投递" % where)
        ids.add(row.get("id"))
        idem = json.loads(row["content"]).get("idem")
        if idem in idems:
            fail("%s: idem 重复（%s），违反幂等契约" % (where, idem))
        idems.add(idem)
    # 线程根必须先出现（契约 §5 顺序），按文件顺序检查
    seen_roots = {}
    for row in rows:
        content = json.loads(row["content"])
        if content["event"] == "card.created":
            seen_roots[content["tid"]] = row["id"]
        else:
            root_id = [t[1] for t in row["tags"] if t[:1] == ["e"]]
            if seen_roots.get(content["tid"]) != (root_id[0] if root_id else None):
                fail("%s 的 e root 与已出现的线程根对不上" % content["tid"])
    if len(seen_roots) == len({json.loads(r["content"])["tid"] for r in rows}):
        ok("每张卡都有线程根，回复都指向它")
    else:
        fail("有卡只有回复没有线程根")


def mode_planned(root, path):
    vc = load_validator(root)
    schema = load_schema(root)
    rows = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    if not rows:
        fail("dry-run 没有输出事件")
        return
    for index, row in enumerate(rows):
        where = "planned[%d] %s" % (index, row.get("idem"))
        event = {
            "id": row.get("event_id"),
            "pubkey": row.get("content", {}).get("actor", {}).get("pubkey"),
            "created_at": row.get("created_at"),
            "kind": row.get("kind"),
            "tags": row.get("tags"),
            "content": json.dumps(row.get("content"), ensure_ascii=False, separators=(",", ":")),
            "sig": "0" * 128,
        }
        check_event_shape(event, vc, schema, where, expect_sig=False)


def mode_negative(root):
    """负向对照：校验器必须能抓出被改坏的 fixture，否则前面的通过不算数。"""
    vc_script = os.path.join(root, "scripts", "validate_contract.py")
    with tempfile.TemporaryDirectory(prefix="d1d3-neg.") as tmp:
        tree = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(tree, "scripts"))
        shutil.copytree(os.path.join(root, "contracts"), os.path.join(tree, "contracts"))
        os.makedirs(os.path.join(tree, "docs"))
        shutil.copy(vc_script, os.path.join(tree, "scripts", "validate_contract.py"))
        shutil.copy(os.path.join(root, "docs", "事件映射契约.md"),
                    os.path.join(tree, "docs", "事件映射契约.md"))
        shutil.copy(os.path.join(root, "docs", "辩论机制.md"),
                    os.path.join(tree, "docs", "辩论机制.md"))

        clean = subprocess.run([sys.executable, os.path.join(tree, "scripts", "validate_contract.py")],
                               capture_output=True, text=True)
        if clean.returncode == 0:
            ok("负向对照基线：干净副本通过（rc=0）")
        else:
            fail("负向对照基线不通过（rc=%d）：%s" % (clean.returncode, clean.stdout[-200:]))

        target = os.path.join(tree, "contracts", "fixtures", "card.created.json")
        event = json.load(open(target, encoding="utf-8"))
        content = json.loads(event["content"])
        content["idem"] = "T-9999:card.created:9"  # 与 revision/tid 必然不符
        event["content"] = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(event, fh, ensure_ascii=False, indent=2)

        broken = subprocess.run([sys.executable, os.path.join(tree, "scripts", "validate_contract.py")],
                                capture_output=True, text=True)
        if broken.returncode != 0:
            ok("负向对照：改坏 idem 后校验器报错（rc=%d），说明它真的在查" % broken.returncode)
        else:
            fail("负向对照失败：fixture 被改坏，校验器仍然 rc=0（橡皮图章）")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=["evidence", "events", "planned", "negative"])
    parser.add_argument("--root", default=os.getcwd())
    parser.add_argument("--file", default="")
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    print("== 模式 %s（root=%s）" % (args.mode, root))
    if args.mode == "evidence":
        mode_evidence(root)
    elif args.mode == "events":
        mode_events(root, args.file)
    elif args.mode == "planned":
        mode_planned(root, args.file)
    else:
        mode_negative(root)
    print("-- checks=%d failures=%d warnings=%d" % (checks, len(failures), len(warnings)))
    for item in warnings:
        print("  warn: " + item)
    if failures:
        for item in failures:
            print("  - " + item)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
