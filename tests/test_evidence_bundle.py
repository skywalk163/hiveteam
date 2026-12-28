# -*- coding: utf-8 -*-
"""T-1362 验收：证据包 Evidence Bundle v1 契约 + 导出/现取/校验工具（全离线）。

判据盯着：
  * 契约文件与脚本必需字段一致（顶层 additionalProperties=false、schema 常量、events 7 字段）；
  * export / fetch / verify 的正例与反例；
  * 退出码约定：0 通过、2 哈希/验签不匹配、3 契约/schema 不合法；
  * 未知 schema / 未知 major 拒绝；缺字段不补造；
  * 签名事件 BIP340 验签正反例（固定测试密钥，仅测试用）；
  * 无敏感路径/内部名/凭据；fetch 只对 127.0.0.1 桩，不联网、不带登录凭据；
  * 反例断言：删掉关键声明/字段时判据会红。

跑法：python -m pytest -q tests/test_evidence_bundle.py
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import re
import subprocess
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "evidence_bundle.py"
SCHEMA = ROOT / "contracts" / "evidence-bundle.schema.json"
SAMPLE = ROOT / "contracts" / "fixtures" / "evidence-bundle.sample.json"
DOC = ROOT / "docs" / "证据包-v1.md"

# 仅测试用的固定密钥（明文标注「仅测试」，不得用于任何真实身份）
TEST_SK_A = "0000000000000000000000000000000000000000000000000000000000000003"
TEST_SK_B = "0000000000000000000000000000000000000000000000000000000000000005"

SENSITIVE_PATTERNS = (
    r"\b[A-Za-z]:\\", r"(?<![\w.-])/(?:home|Users|root)/", r"\bnsec1[0-9a-z]{20,}\b",
    r"\b(?:hv|hk)_[A-Za-z0-9_-]{12,}\b", r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}",
)


def _load_mod():
    spec = importlib.util.spec_from_file_location("evidence_bundle_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def eb():
    assert SCRIPT.exists(), f"脚本不存在：{SCRIPT}"
    return _load_mod()


def _card(**over):
    card = {
        "id": "T-0942",
        "title": "测试卡：证据包 v1 离线样例",
        "state": "done",
        "owner": "agent-abc123",
        "priority": "P2",
        "repo": "hiveteam",
        "series": "opc-trust-layer",
        "updated_at": "2026-12-28T07:30:00+08:00",
        "finished_at": "2026-12-28T07:30:00+08:00",
        "complexity": "medium",
        "needs": ["code", "verify"],
        "paths": ["scripts/example.py"],
        "verify": [{"cmd": "python -m pytest -q tests/test_example.py", "code": 0}],
        "created": "2026-12-28T07:00:00+08:00",
        "claim_agent": "agent-abc123",
        "result_agent": "agent-abc123",
        "commit": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
        "result": "done",
        "result_summary": "测试摘要：离线样例，不对应真实卡。",
        "evidence_summary": {
            "verify": [{"cmd": "python -m pytest -q tests/test_example.py", "code": 0}]
        },
        "timeline_scope": {
            "created": "included",
            "claimed": "agent_without_time",
            "source": "hive-status+result",
            "note": "公开快照没给的历史段写「该卡无此段记录」，不补零、不估时。",
        },
    }
    card.update(over)
    return card


def _event(sk=TEST_SK_A, content="证据包测试事件", kind=45003, created_at=1766900000):
    from comms import events as ce
    ev = {
        "kind": kind,
        "created_at": created_at,
        "tags": [["d", "evidence-bundle-test"], ["t", "hive.card.done"]],
        "content": content,
    }
    return ce.sign_event(sk, ev)


def _events_file(tmp_path: Path, events, name="events.json") -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(events, ensure_ascii=False), encoding="utf-8")
    return p


def _run(argv, *, stdin_text=None, monkeypatch=None):
    """在进程内跑 main()，捕获 stdout/stderr/退出码。"""
    out, err = io.StringIO(), io.StringIO()
    if stdin_text is not None:
        assert monkeypatch is not None
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text))
    with redirect_stdout(out), redirect_stderr(err):
        rc = 0
        try:
            rc = int(_load_mod().main(argv))
        except SystemExit as exc:  # 兼容直接 raise SystemExit
            rc = int(exc.code or 0)
    return rc, out.getvalue(), err.getvalue()


def _run_sub(argv, *, input_bytes=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *argv],
        input=input_bytes, capture_output=True, timeout=120,
    )


def _resign_hashes(eb, bundle: dict) -> dict:
    """重算 hashes（用来构造「哈希本身合法但内容不合契约」的反例）。"""
    b = copy.deepcopy(bundle)
    b["hashes"]["snapshot_sha256"] = eb.sha256_hex(eb.canonical_json(b["card"]))
    b["hashes"]["bundle_sha256"] = eb.compute_bundle_hash(b)
    return b


# --------------------------------------------------------------------------
# 契约文件
# --------------------------------------------------------------------------


def test_schema_contract_shape(eb):
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert schema["properties"]["schema"]["const"] == "hiveteam.evidence-bundle/v1"
    required = schema["required"]
    for key in ("schema", "generated_at", "source", "card", "timeline", "verify",
                "delivery", "hashes"):
        assert key in required, f"schema 顶层 required 缺 {key}"
        assert key in schema["properties"], f"schema properties 缺 {key}"
    assert set(required) == set(eb.REQUIRED_TOP)
    assert schema["properties"]["hashes"]["additionalProperties"] is False
    assert schema["properties"]["source"]["additionalProperties"] is False
    assert schema["properties"]["delivery"]["additionalProperties"] is False
    ev_ref = schema["properties"]["events"]["items"]["$ref"]
    ev_item = schema["$defs"][ev_ref.rsplit("/", 1)[-1]]
    for field in ("id", "pubkey", "created_at", "kind", "tags", "content", "sig"):
        assert field in ev_item["required"], f"events item required 缺 {field}"
    # 事件项不允许多余字段（防止悄悄塞敏感字段）
    assert ev_item["additionalProperties"] is False
    assert schema["$defs"]["timeline_item"]["additionalProperties"] is False
    assert schema["$defs"]["verify_item"]["additionalProperties"] is False


def test_schema_rejects_extra_top_level_property():
    """反例：放开顶层 additionalProperties（或改坏 schema 常量）时判据会红。"""
    def contract_ok(s: dict) -> bool:
        return (s.get("additionalProperties") is False
                and s["properties"]["schema"].get("const") == "hiveteam.evidence-bundle/v1")

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert contract_ok(schema) is True
    loosened = copy.deepcopy(schema)
    loosened["additionalProperties"] = True
    assert contract_ok(loosened) is False
    renamed = copy.deepcopy(schema)
    renamed["properties"]["schema"]["const"] = "hiveteam.evidence-bundle/v2"
    assert contract_ok(renamed) is False


# --------------------------------------------------------------------------
# fixture 与文档
# --------------------------------------------------------------------------


def test_sample_fixture_verifies(eb):
    assert SAMPLE.exists()
    bundle = json.loads(SAMPLE.read_text(encoding="utf-8"))
    res = eb.verify_bundle(bundle, label=str(SAMPLE))
    assert res["exit_code"] == 0, res
    assert res["schema_ok"] and res["required_ok"] and res["forbidden_ok"]
    assert res["snapshot_hash_ok"] and res["bundle_hash_ok"] and res["hash_ok"]
    assert res["events_present"] is False
    assert "仅快照哈希，无签名事件" in res["boundary"]
    text = eb.format_verify_text(res)
    assert "快照哈希" in text and "匹配" in text
    assert "签名事件: 无签名事件——仅快照哈希，无签名事件" in text
    assert "exit 0" in text


def test_sample_has_no_sensitive_content():
    raw = SAMPLE.read_text(encoding="utf-8")
    for pat in SENSITIVE_PATTERNS:
        assert not re.search(pat, raw), f"fixture 出现敏感形状：{pat}"
    for name in ("skywalk", "doubao-win", "scnet-win", "workbuddy"):
        assert not re.search(r"(?<![\w.-])%s(?![\w.-])" % re.escape(name), raw)


def test_docs_cover_required_sections():
    text = DOC.read_text(encoding="utf-8")
    for kw in ("字段表", "规范化哈希", "手工复核", "版本化", "兼容规则", "拒绝未知 major",
               "事件映射契约", "collab-event.schema.json", "public-card.schema.json",
               "信任边界", "自述快照", "签名事件", "外部钉公钥", "已知限制"):
        assert kw in text, f"文档缺关键段落/关键词：{kw}"
    assert "hiveteam.evidence-bundle/v1" in text


# --------------------------------------------------------------------------
# export
# --------------------------------------------------------------------------


def test_export_from_file(eb, tmp_path):
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_card(), ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "bundle.json"
    rc, stdout, stderr = _run([
        "export", "--input", str(src), "--instance", "demo.example",
        "--base-url", "https://demo.example", "--now", "2026-12-28T08:00:00+00:00",
        "--out", str(out),
    ])
    assert rc == 0, stderr
    bundle = json.loads(out.read_text(encoding="utf-8"))
    assert bundle["schema"] == "hiveteam.evidence-bundle/v1"
    assert bundle["generated_at"] == "2026-12-28T08:00:00+00:00"
    src_meta = bundle["source"]
    assert src_meta["instance"] == "demo.example"
    assert src_meta["base_url"] == "https://demo.example"
    assert src_meta["endpoint"] == "/api/card/T-0942"
    assert src_meta["fetched_at"] == "2026-12-28T08:00:00+00:00"
    assert src_meta["data_generated_at"] == "2026-12-28T07:30:00+08:00"
    assert src_meta["data_time_source"] == "api-card.updated_at"
    # card 原样保留（含 timeline_scope），无 events 字段（不给空的假事件数组）
    assert bundle["card"] == _card()
    assert "timeline_scope" in bundle["card"]
    assert "events" not in bundle
    # timeline 四段
    assert [r["step"] for r in bundle["timeline"]] == ["created", "claimed", "submitted", "finished"]
    claimed = bundle["timeline"][1]
    assert claimed["actor"] == "agent-abc123" and claimed["at"] == ""
    assert "接口未给领取时刻" in claimed["note"]
    # delivery
    assert bundle["delivery"]["commit"] == _card()["commit"]
    assert bundle["delivery"]["verify"] == [{"cmd": "python -m pytest -q tests/test_example.py", "code": 0}]
    # 自校验通过
    res = eb.verify_bundle(bundle)
    assert res["exit_code"] == 0
    assert res["events_present"] is False
    # 无敏感内容
    canon = eb.canonical_json(bundle)
    for pat in SENSITIVE_PATTERNS:
        assert not re.search(pat, canon)


def test_export_from_stdin(eb, monkeypatch, tmp_path):
    out = tmp_path / "bundle.json"
    rc, stdout, stderr = _run(
        ["export", "--now", "2026-12-28T08:00:00+00:00", "--out", str(out)],
        stdin_text=json.dumps(_card(), ensure_ascii=False), monkeypatch=monkeypatch,
    )
    assert rc == 0, stderr
    bundle = json.loads(out.read_text(encoding="utf-8"))
    assert bundle["card"]["id"] == "T-0942"
    assert bundle["source"]["instance"] == ""  # 未给 --instance / --base-url：不编造
    assert eb.verify_bundle(bundle)["exit_code"] == 0


def test_export_to_stdout_is_pure_json(monkeypatch, tmp_path):
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_card(), ensure_ascii=False), encoding="utf-8")
    rc, stdout, stderr = _run(["export", "--input", str(src)], monkeypatch=monkeypatch)
    assert rc == 0, stderr
    parsed = json.loads(stdout)  # stdout 只有 JSON，没有多余日志
    assert parsed["schema"] == "hiveteam.evidence-bundle/v1"


def test_export_does_not_fabricate_missing_segments(eb):
    minimal = {"id": "T-0001", "state": "ready"}
    bundle = eb.build_bundle(minimal, now="2026-12-28T08:00:00+00:00")
    # card 原样：没有补出 created / claimed_at / timeline_scope
    assert bundle["card"] == {"id": "T-0001", "state": "ready"}
    for k in ("created", "claimed_at", "timeline_scope", "finished_at", "verify"):
        assert k not in bundle["card"]
    tl = {r["step"]: r for r in bundle["timeline"]}
    assert tl["created"]["missing"] is True and tl["created"]["at"] == ""
    assert tl["claimed"]["missing"] is True and tl["claimed"]["actor"] == ""
    assert tl["submitted"]["missing"] is True
    assert tl["finished"]["missing"] is True
    assert all("该卡无此段记录" in tl[s]["note"] for s in ("created", "claimed", "submitted", "finished"))
    assert bundle["verify"] == []
    assert bundle["delivery"] == {
        "state": "ready", "result": "", "result_summary": "", "commit": "",
        "verify": [], "finished_at": "",
    }
    # 即使数据空，哈希也自洽、verify 仍然通过（通过 = 契约合法 + 哈希匹配；不代表说卡有内容）
    res = eb.verify_bundle(bundle)
    assert res["exit_code"] == 0
    assert res["events_present"] is False


def test_export_keeps_null_verify_code(eb):
    card = _card(verify=[{"cmd": "python -c pass"}])
    bundle = eb.build_bundle(card, now="2026-12-28T08:00:00+00:00")
    assert bundle["verify"] == [{"cmd": "python -c pass", "code": None}]
    assert bundle["delivery"]["verify"] == [{"cmd": "python -c pass", "code": None}]
    assert eb.verify_bundle(bundle)["exit_code"] == 0


def test_export_accepts_single_object_verify(eb):
    card = _card()
    card["verify"] = {"cmd": "pytest -q", "code": 0}  # 线上接口有时是单条对象
    bundle = eb.build_bundle(card, now="2026-12-28T08:00:00+00:00")
    assert bundle["verify"] == [{"cmd": "pytest -q", "code": 0}]
    assert eb.verify_bundle(bundle)["exit_code"] == 0


@pytest.mark.parametrize("field,value", [
    ("result_summary", r"日志在 C:\Users\alice\hiveteam\out.log"),
    ("result_summary", "见 /home/skywalk/secret.txt"),
    ("result_summary", "token=hv_AbCdEfGhIjKlMnOpQrSt"),
    ("result_summary", "Authorization: Bearer abcdefghijklmnopqrst"),
    ("result_summary", "nsec1" + "q" * 58),
    ("result_summary", "owner 是 skywalk 本人"),
    ("title", "doubao-win 机器上的卡"),
])
def test_export_rejects_forbidden_content(eb, tmp_path, field, value):
    card = _card(**{field: value})
    src = tmp_path / "bad.json"
    src.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "bundle.json"
    rc, stdout, stderr = _run(["export", "--input", str(src), "--out", str(out)])
    assert rc == 3, f"应拒绝写入（exit 3），实际 rc={rc} stderr={stderr}"
    assert "禁止" in stderr or "拒绝" in stderr
    assert not out.exists(), "被拒绝时不得写出证据包文件"


def test_export_rejects_wrong_tid_and_missing_id(eb, tmp_path):
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_card(), ensure_ascii=False), encoding="utf-8")
    rc, _out, err = _run(["export", "--input", str(src), "--tid", "T-9999"])
    assert rc == 3 and "不一致" in err
    bad = tmp_path / "noid.json"
    bad.write_text(json.dumps({"state": "done"}), encoding="utf-8")
    rc2, _out2, err2 = _run(["export", "--input", str(bad)])
    assert rc2 == 3 and ("id" in err2 or "缺少" in err2)


def test_export_rejects_bad_events_file(eb, tmp_path):
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_card(), ensure_ascii=False), encoding="utf-8")
    ev = _event()
    broken = dict(ev)
    broken.pop("sig")
    ef = _events_file(tmp_path, [broken])
    rc, _out, err = _run(["export", "--input", str(src), "--events-file", str(ef)])
    assert rc == 3 and "sig" in err


def test_export_with_signed_events_verifies(eb, tmp_path):
    src = tmp_path / "card.json"
    src.write_text(json.dumps(_card(), ensure_ascii=False), encoding="utf-8")
    events = [_event(TEST_SK_A, content="第一条"), _event(TEST_SK_B, content="第二条")]
    ef = _events_file(tmp_path, events)
    out = tmp_path / "bundle.json"
    rc, _out, err = _run(["export", "--input", str(src), "--events-file", str(ef),
                          "--now", "2026-12-28T08:00:00+00:00", "--out", str(out)])
    assert rc == 0, err
    bundle = json.loads(out.read_text(encoding="utf-8"))
    assert len(bundle["events"]) == 2
    res = eb.verify_bundle(bundle)
    assert res["exit_code"] == 0, res
    assert res["events_present"] is True
    assert res["events_total"] == 2 and res["events_verified"] == 2 and res["events_failed"] == 0
    assert "BIP340" in res["boundary"] and "已通过 BIP340 验签" in res["boundary"]
    text = eb.format_verify_text(res)
    assert "已验签 2/2 条通过" in text
    assert "仅快照哈希，无签名事件" not in text  # 有签名事件时不再说「无签名事件」


# --------------------------------------------------------------------------
# verify 正反例
# --------------------------------------------------------------------------


def _valid_events_bundle(eb):
    return eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00",
                           events=[_event(TEST_SK_A)])


def test_verify_tampered_card_fails(eb):
    bundle = _valid_events_bundle(eb)
    res0 = eb.verify_bundle(bundle)
    assert res0["exit_code"] == 0
    tampered = copy.deepcopy(bundle)
    tampered["card"]["title"] = "被改过的标题"
    res = eb.verify_bundle(tampered)
    assert res["exit_code"] == 2
    assert res["snapshot_hash_ok"] is False
    assert res["bundle_hash_ok"] is False
    assert res["hash_ok"] is False
    assert res["ok"] is False
    text = eb.format_verify_text(res)
    assert "快照哈希（snapshot_sha256）: 不匹配" in text
    assert "exit 2" in text


def test_verify_tampered_derivative_field_fails_bundle_hash(eb):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    tampered = copy.deepcopy(bundle)
    tampered["delivery"]["commit"] = "f" * 40
    res = eb.verify_bundle(tampered)
    assert res["exit_code"] == 2
    # 快照本身没动 → snapshot hash 仍匹配；整包哈希不匹配 → 仍判失败
    assert res["snapshot_hash_ok"] is True
    assert res["bundle_hash_ok"] is False


def test_verify_tampered_event_fails(eb):
    bundle = _valid_events_bundle(eb)
    tampered = copy.deepcopy(bundle)
    tampered["events"][0]["content"] = "被篡改的事件内容"
    res = eb.verify_bundle(tampered)
    assert res["exit_code"] == 2
    assert res["snapshot_hash_ok"] is True   # 卡片快照没被改
    assert res["bundle_hash_ok"] is False    # 整包哈希不匹配
    assert res["events_present"] is True
    assert res["events_failed"] == 1 and res["events_verified"] == 0
    assert res["events_detail"][0]["verified"] is False
    assert "id 重算不一致" in res["events_detail"][0]["reason"]


def test_verify_event_bad_signature_fails(eb):
    bundle = _valid_events_bundle(eb)
    tampered = copy.deepcopy(bundle)
    sig = tampered["events"][0]["sig"]
    # 合法形状（128 hex）但改了签名 → id 仍一致、BIP340 验签失败
    bad_sig = sig[:64] + "0" * 63 + ("1" if sig[-1] != "1" else "2")
    tampered["events"][0]["sig"] = bad_sig
    res = eb.verify_bundle(tampered)
    assert res["exit_code"] == 2
    assert res["events_failed"] == 1
    assert res["events_detail"][0]["reason"] == "BIP340 验签失败"


def test_verify_event_wrong_pubkey_is_caught(eb):
    from comms import keys as ck
    bundle = _valid_events_bundle(eb)
    tampered = copy.deepcopy(bundle)
    tampered["events"][0]["pubkey"] = ck.pubkey_from_secret(TEST_SK_B)  # 换成别人的公钥
    res = eb.verify_bundle(tampered)
    assert res["exit_code"] == 2
    assert res["events_failed"] == 1
    assert "id 重算不一致" in res["events_detail"][0]["reason"]


def test_verify_unknown_major_is_rejected(eb):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    for bad_schema, kw in (("hiveteam.evidence-bundle/v2", "未知 major"),
                           ("hiveteam.evidence-bundle/v99", "未知 major"),
                           ("something-else/v1", "未知 schema"),
                           ("", "schema")):
        tampered = copy.deepcopy(bundle)
        tampered["schema"] = bad_schema
        res = eb.verify_bundle(tampered)
        assert res["exit_code"] == 3, f"{bad_schema!r} 应被拒绝（exit 3）"
        assert res["schema_ok"] is False
        assert kw in res["schema_error"]
        # 未知版本不得继续算哈希/验签（不做降级猜测）
        assert res["snapshot_hash_ok"] is False and res["hash_ok"] is False


def test_verify_unknown_major_not_downgraded_by_formatting(eb):
    """v2 包即使把 schema 改成 v1 也不该被当成「未知 major 通过」；反例证明判据敏感。"""
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    v2 = copy.deepcopy(bundle)
    v2["schema"] = "hiveteam.evidence-bundle/v2"
    assert eb.verify_bundle(v2)["exit_code"] == 3
    # 同样内容 v1 → 通过（说明差异只来自 schema major 判据，不是别的）
    assert eb.verify_bundle(bundle)["exit_code"] == 0


@pytest.mark.parametrize("missing", ["generated_at", "source", "card", "timeline",
                                     "verify", "delivery", "hashes"])
def test_verify_missing_required_field_rejected_not_fabricated(eb, missing):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    broken = copy.deepcopy(bundle)
    broken.pop(missing)
    before = copy.deepcopy(broken)
    res = eb.verify_bundle(broken)
    assert res["exit_code"] == 3
    assert res["required_ok"] is False
    assert any(missing in e and "不补造" in e for e in res["errors"]), res["errors"]
    assert missing not in res  # 校验结果不补出该字段
    assert broken == before   # 也不改写输入对象


@pytest.mark.parametrize("sub,key", [("source", "endpoint"), ("delivery", "commit"),
                                     ("hashes", "bundle_sha256")])
def test_verify_missing_subfield_rejected(eb, sub, key):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    broken = copy.deepcopy(bundle)
    broken[sub].pop(key)
    res = eb.verify_bundle(broken)
    assert res["exit_code"] == 3
    assert any(sub in e and key in e for e in res["errors"]), res["errors"]


def test_verify_event_missing_field_is_contract_error(eb):
    bundle = _valid_events_bundle(eb)
    broken = copy.deepcopy(bundle)
    broken["events"][0].pop("sig")
    res = eb.verify_bundle(broken)
    assert res["exit_code"] == 3
    assert any("sig" in e for e in res["errors"])


def test_verify_event_extra_field_is_contract_error(eb):
    bundle = _valid_events_bundle(eb)
    broken = copy.deepcopy(bundle)
    broken["events"][0]["extra"] = "x"
    res = eb.verify_bundle(broken)
    assert res["exit_code"] == 3
    assert any("extra" in e for e in res["errors"])


def test_verify_forbidden_content_rejected_even_with_valid_hashes(eb):
    # 用合法 bundle 做底，把敏感内容塞进 card 并重新把哈希算对 → 仍必须因禁止字段被拒绝
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    bad = copy.deepcopy(bundle)
    bad["card"]["result_summary"] = "凭据 token=hv_AbCdEfGhIjKlMnOpQrSt 泄漏"
    bad = _resign_hashes(eb, bad)
    res = eb.verify_bundle(bad)
    assert res["exit_code"] == 3
    assert res["forbidden_ok"] is False
    assert any("禁止" in e for e in res["errors"])


def test_verify_timeline_must_be_four_ordered_steps(eb):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    broken = copy.deepcopy(bundle)
    broken["timeline"] = broken["timeline"][:3]
    res = eb.verify_bundle(broken)
    assert res["exit_code"] == 3
    assert any("timeline" in e for e in res["errors"])


def test_verify_non_object_bundle_is_contract_error(eb):
    for value in ([], "string", 42, None):
        res = eb.verify_bundle(value)
        assert res["exit_code"] == 3
        assert res["schema_ok"] is False


def test_verify_invalid_json_is_exit_3(tmp_path):
    p = tmp_path / "broken.json"
    p.write_text("{not json", encoding="utf-8")
    proc = _run_sub(["verify", str(p)])
    assert proc.returncode == 3
    assert "合法 JSON" in proc.stdout.decode("utf-8", "replace")


def test_verify_text_has_distinct_hash_and_event_lines(eb):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    text = eb.format_verify_text(eb.verify_bundle(bundle))
    assert "快照哈希（snapshot_sha256）: 匹配" in text
    assert "整包哈希（bundle_sha256）: 匹配" in text
    assert "签名事件: 无签名事件——仅快照哈希，无签名事件" in text
    events_text = eb.format_verify_text(eb.verify_bundle(_valid_events_bundle(eb)))
    assert "签名事件: 已验签 1/1 条通过，失败 0 条" in events_text


def test_honest_wording_removal_is_red(eb):
    """反例：把「仅快照哈希，无签名事件」声明删掉后，诚实口径判据必须变红。"""
    def honest_ok(text: str) -> bool:
        return ("仅快照哈希，无签名事件" in text
                and "快照哈希" in text and "签名事件" in text)

    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    text = eb.format_verify_text(eb.verify_bundle(bundle))
    assert honest_ok(text) is True
    assert honest_ok(text.replace("仅快照哈希，无签名事件", "已上链可信")) is False


# --------------------------------------------------------------------------
# fetch（只对 127.0.0.1 桩，不联网）
# --------------------------------------------------------------------------

_STUB_STATE = {"requests": []}


class _StubHandler(BaseHTTPRequestHandler):
    card = None

    def log_message(self, *args):  # 静音
        return

    def do_GET(self):
        _STUB_STATE["requests"].append({
            "path": self.path,
            "method": "GET",
            "headers": {k.lower(): v for k, v in self.headers.items()},
        })
        if self.path == "/api/card/T-0942":
            body = json.dumps(_StubHandler.card, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/card/T-0500":
            body = b'{"error":"boom"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            body = b'{"error":"card_not_found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


@pytest.fixture()
def stub_server():
    _STUB_STATE["requests"].clear()
    _StubHandler.card = _card()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=5)


def test_fetch_from_local_stub(eb, stub_server, tmp_path):
    base = f"http://127.0.0.1:{stub_server}"
    out = tmp_path / "fetched.json"
    rc, stdout, stderr = _run([
        "fetch", "--base-url", base, "--tid", "T-0942",
        "--instance", "stub-instance", "--now", "2026-12-28T08:00:00+00:00",
        "--out", str(out),
    ])
    assert rc == 0, stderr
    bundle = json.loads(out.read_text(encoding="utf-8"))
    assert bundle["source"]["base_url"] == base
    assert bundle["source"]["instance"] == "stub-instance"
    assert bundle["source"]["endpoint"] == "/api/card/T-0942"
    assert bundle["card"] == _card()
    assert eb.verify_bundle(bundle)["exit_code"] == 0
    # 只发了一次 GET /api/card/T-0942，不带登录/缓存凭据
    reqs = _STUB_STATE["requests"]
    assert len(reqs) == 1
    assert reqs[0]["path"] == "/api/card/T-0942" and reqs[0]["method"] == "GET"
    hdrs = reqs[0]["headers"]
    assert "authorization" not in hdrs
    assert "cookie" not in hdrs
    assert hdrs.get("cache-control") == "no-cache"


def test_fetch_non_200_fails_explicitly(eb, stub_server, tmp_path):
    base = f"http://127.0.0.1:{stub_server}"
    out = tmp_path / "none.json"
    rc, stdout, stderr = _run(["fetch", "--base-url", base, "--tid", "T-4044", "--out", str(out)])
    assert rc == 1
    assert "HTTP 404" in stderr
    assert not out.exists()
    rc2, _o2, err2 = _run(["fetch", "--base-url", base, "--tid", "T-0500", "--out", str(out)])
    assert rc2 == 1
    assert "HTTP 500" in err2
    assert not out.exists()


def test_fetch_instance_defaults_to_hostname(eb, stub_server):
    base = f"http://127.0.0.1:{stub_server}"
    rc, stdout, stderr = _run(
        ["fetch", "--base-url", base, "--tid", "T-0942", "--now", "2026-12-28T08:00:00+00:00"])
    assert rc == 0, stderr
    bundle = json.loads(stdout)
    assert bundle["source"]["instance"] == f"127.0.0.1:{stub_server}"


# --------------------------------------------------------------------------
# 进程级退出码（真实 CLI）
# --------------------------------------------------------------------------


def test_cli_exit_codes_end_to_end(eb, tmp_path):
    # 0：sample fixture
    p0 = _run_sub(["verify", str(SAMPLE)])
    assert p0.returncode == 0
    out0 = p0.stdout.decode("utf-8")
    assert "仅快照哈希，无签名事件" in out0 and "exit 0" in out0

    # 2：篡改卡片
    bundle = json.loads(SAMPLE.read_text(encoding="utf-8"))
    tampered = copy.deepcopy(bundle)
    tampered["card"]["title"] = "tampered"
    p2file = tmp_path / "tampered.json"
    p2file.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    p2 = _run_sub(["verify", str(p2file)])
    assert p2.returncode == 2
    assert "不匹配" in p2.stdout.decode("utf-8")

    # 3：未知 major
    v2 = copy.deepcopy(bundle)
    v2["schema"] = "hiveteam.evidence-bundle/v2"
    p3file = tmp_path / "v2.json"
    p3file.write_text(json.dumps(v2, ensure_ascii=False), encoding="utf-8")
    p3 = _run_sub(["verify", str(p3file)])
    assert p3.returncode == 3
    assert "未知 major" in p3.stdout.decode("utf-8")

    # --json 输出可解析且字段齐全
    pj = _run_sub(["verify", str(SAMPLE), "--json"])
    assert pj.returncode == 0
    data = json.loads(pj.stdout.decode("utf-8"))
    for key in ("schema_ok", "required_ok", "forbidden_ok", "snapshot_hash_ok",
                "bundle_hash_ok", "hash_ok", "events_present", "events_total",
                "events_verified", "events_failed", "boundary", "errors", "exit_code"):
        assert key in data
    assert data["exit_code"] == 0 and data["events_present"] is False


# --------------------------------------------------------------------------
# T-1370：跨实例证据互验最小锚点（--pubkey / --bundle / 两套独立测试密钥）
# --------------------------------------------------------------------------


def _pub(sk: str) -> str:
    from comms import keys as ck
    return ck.pubkey_from_secret(sk)


def test_two_independent_instances_bundles_verify_each_other(eb):
    """两套独立测试密钥 + 两实例卡片 bundle：各自钉自己的公钥互验通过；钉错公钥失败。"""
    pk_a, pk_b = _pub(TEST_SK_A), _pub(TEST_SK_B)
    assert pk_a != pk_b
    card_a = _card(title="A 实例的卡")
    card_b = _card(title="B 实例的卡")  # 同卡号 T-0942、不同实例（跨实例卡号冲突边界）
    bundle_a = eb.build_bundle(card_a, instance="instance-a.example", base_url="http://a.example",
                               now="2026-12-28T08:00:00+00:00", events=[_event(TEST_SK_A, "A 事件")])
    bundle_b = eb.build_bundle(card_b, instance="instance-b.example", base_url="http://b.example",
                               now="2026-12-28T08:00:00+00:00", events=[_event(TEST_SK_B, "B 事件")])
    ra = eb.verify_bundle(bundle_a, pubkey=pk_a)
    rb = eb.verify_bundle(bundle_b, pubkey=pk_b)
    assert ra["exit_code"] == 0 and ra["pubkey_ok"] is True and ra["events_verified"] == 1
    assert rb["exit_code"] == 0 and rb["pubkey_ok"] is True and rb["events_verified"] == 1
    assert ra["pinned_pubkey"] == pk_a and rb["pinned_pubkey"] == pk_b
    text = eb.format_verify_text(ra)
    assert "钉住公钥（--pubkey）" in text and pk_a in text and "匹配" in text
    assert "已通过 BIP340 验签" in ra["boundary"] and "来源可归因" in ra["boundary"]
    assert bundle_a["source"]["instance"] == "instance-a.example"
    assert bundle_b["source"]["instance"] == "instance-b.example"

    # 拿 B 的公钥去验 A 的包：事件本身验签通过，但事件公钥与钉住公钥不符 → exit 2
    wrong = eb.verify_bundle(bundle_a, pubkey=pk_b)
    assert wrong["exit_code"] == 2
    assert wrong["pubkey_ok"] is False
    assert wrong["events_verified"] == 1 and wrong["events_failed"] == 0
    assert wrong["snapshot_hash_ok"] is True and wrong["hash_ok"] is True
    assert any("公钥" in e and "不匹配" in e for e in wrong["errors"])
    assert "不可归因" in wrong["boundary"]


def test_pubkey_pin_without_events_fails_honestly(eb):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    r0 = eb.verify_bundle(bundle)
    assert r0["exit_code"] == 0 and r0["pubkey_ok"] is None and r0["pinned_pubkey"] == ""
    assert "仅快照哈希，无签名事件" in r0["boundary"]
    # 钉了公钥但包内没有签名事件：无法归因来源 → exit 2，仍如实写「仅快照哈希，无签名事件」
    r1 = eb.verify_bundle(bundle, pubkey=_pub(TEST_SK_A))
    assert r1["exit_code"] == 2
    assert r1["pubkey_ok"] is False
    assert r1["snapshot_hash_ok"] is True and r1["hash_ok"] is True
    assert r1["events_present"] is False
    assert "仅快照哈希，无签名事件" in r1["boundary"]
    assert any("没有签名事件" in e for e in r1["errors"])
    text = eb.format_verify_text(r1)
    assert "钉住公钥（--pubkey）" in text and "不匹配" in text
    assert "签名事件: 无签名事件——仅快照哈希，无签名事件" in text


def test_pinned_pubkey_mixed_events_fails(eb):
    events = [_event(TEST_SK_A, "A"), _event(TEST_SK_B, "B")]
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00", events=events)
    res = eb.verify_bundle(bundle, pubkey=_pub(TEST_SK_A))
    assert res["exit_code"] == 2
    assert res["events_verified"] == 2 and res["events_failed"] == 0
    assert res["pubkey_ok"] is False
    assert any("events[1]" in e for e in res["errors"])


@pytest.mark.parametrize("bad", ["not-a-pubkey", "0" * 63, "g" * 64, "npub1abc"])
def test_pinned_pubkey_rejects_invalid_format(eb, bad):
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    res = eb.verify_bundle(bundle, pubkey=bad)
    assert res["exit_code"] == 3
    assert res["schema_ok"] is True
    assert any("--pubkey" in e for e in res["errors"])


def test_pinned_pubkey_case_insensitive(eb):
    pk = _pub(TEST_SK_A)
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00", events=[_event(TEST_SK_A)])
    res = eb.verify_bundle(bundle, pubkey=pk.upper())
    assert res["exit_code"] == 0
    assert res["pinned_pubkey"] == pk and res["pubkey_ok"] is True


def test_pinned_pubkey_still_catches_tampered_event(eb):
    pk = _pub(TEST_SK_A)
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00", events=[_event(TEST_SK_A)])
    tampered = copy.deepcopy(bundle)
    tampered["events"][0]["content"] = "被篡改"
    res = eb.verify_bundle(tampered, pubkey=pk)
    assert res["exit_code"] == 2
    assert res["events_failed"] == 1 and res["pubkey_ok"] is True
    assert res["bundle_hash_ok"] is False and res["snapshot_hash_ok"] is True


def test_verify_cli_bundle_flag_and_pubkey(eb, tmp_path):
    pk = _pub(TEST_SK_A)
    bundle = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00", events=[_event(TEST_SK_A)])
    p = tmp_path / "b.json"
    p.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")
    # 页面指引的命令行形式：verify --bundle <file> --pubkey <hex>
    proc = _run_sub(["verify", "--bundle", str(p), "--pubkey", pk, "--json"])
    assert proc.returncode == 0, proc.stdout.decode("utf-8", "replace")
    data = json.loads(proc.stdout.decode("utf-8"))
    assert data["pubkey_ok"] is True and data["pinned_pubkey"] == pk
    assert data["events_verified"] == 1 and data["events_failed"] == 0
    for key in ("schema_ok", "hash_ok", "events_verified", "events_failed", "pubkey_ok",
                "pinned_pubkey", "boundary", "exit_code"):
        assert key in data
    # 错公钥 → exit 2
    proc2 = _run_sub(["verify", str(p), "--pubkey", _pub(TEST_SK_B)])
    assert proc2.returncode == 2
    assert "不匹配" in proc2.stdout.decode("utf-8")
    # 无事件 + --pubkey → exit 2，且仍写明「仅快照哈希，无签名事件」
    no_ev = eb.build_bundle(_card(), now="2026-12-28T08:00:00+00:00")
    p2 = tmp_path / "noev.json"
    p2.write_text(json.dumps(no_ev, ensure_ascii=False), encoding="utf-8")
    proc3 = _run_sub(["verify", "--bundle", str(p2), "--pubkey", pk])
    assert proc3.returncode == 2
    assert "仅快照哈希，无签名事件" in proc3.stdout.decode("utf-8")
    # 非法 --pubkey → exit 3
    proc4 = _run_sub(["verify", "--bundle", str(p), "--pubkey", "zz"])
    assert proc4.returncode == 3


def test_verify_cli_missing_bundle_arg_is_contract_error(eb):
    rc, out, err = _run(["verify"])
    assert rc == 3
    assert "bundle" in err