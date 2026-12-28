# -*- coding: utf-8 -*-
"""T-0896 验收：/proof.html 验卡页的页面判据。

这一页最容易犯的错是「为了让页面好看而补数据」。
所以判据盯着：缺段要写缺段、哈希不可用要写未计算、404 与断网要分开报、不许外链。

跑法：python -m pytest -q tests/test_proof_page.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROOF = ROOT / "web" / "proof.html"
DASH = ROOT / "web" / "dashboard.html"


def check_proof(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 取数：只读、现取、不缓存
    if "/api/card/" not in text:
        issues.append("没有调 /api/card/<tid>")
    if 'cache: "no-store"' not in text:
        issues.append("请求没有禁用缓存")
    if "现取" not in text:
        issues.append("页脚缺「现取」声明")

    # 2) 卡号解析
    if "tid=" not in text or "decodeURIComponent" not in text:
        issues.append("缺 ?tid= 解析")

    # 3) 三态兜底各说各话
    for phrase in ("没给卡号", "卡号不存在", "取不到数据"):
        if phrase not in text:
            issues.append(f"缺兜底文案：{phrase}")
    if "HTTP " not in text:
        issues.append("网络失败时没有带上 HTTP 状态")

    # 4) 缺段如实写
    if "该卡无此段记录" not in text:
        issues.append("缺「该卡无此段记录」")
    if "接口未给领取时刻" not in text:
        issues.append("领取时刻缺失时没有如实说明")

    # 5) 哈希口径与降级
    if "canonical(" not in text or "SHA-256" not in text:
        issues.append("缺规范化 + SHA-256")
    if "未计算" not in text:
        issues.append("缺哈希不可用时的「未计算」")
    if "不证明链上事件本身" not in text:
        issues.append("没有写清哈希的边界，容易被读成链上可信")

    # 6) 只读声明与不写库
    if "不缓存、不改数据" not in text:
        issues.append("页脚缺「不缓存、不改数据」")

    # 7) 不引外部资源
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址")

    # 7.5) T-0919：数据边界必须明说（快照没含 created/claimed 时不许装作有）
    if "数据边界" not in text:
        issues.append("缺「数据边界」说明")
    if "不补零、不估时" not in text:
        issues.append("缺「不补零、不估时」口径")
    if "timeline_scope" not in text:
        issues.append("页面没有读取接口的 timeline_scope 边界字段")
    if "公开快照未含创建时间" not in text or "公开快照未含认领段" not in text:
        issues.append("缺 created / claimed 缺段的具体边界文案")

    # 8) 不泄露绝对路径 / 内网地址
    for pat in (r"[A-Za-z]:\\", r"/home/", r"/Users/", r"\b192\.168\.\d+\.\d+\b"):
        if re.search(pat, text):
            issues.append(f"页面里出现敏感路径/地址：{pat}")

    # 9) 状态徽标既给颜色也给文字
    if 'data-state="done"' not in text or "已完成" not in text:
        issues.append("状态徽标没有「颜色 + 文字」两套表达")

    # 10) 移动端
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")

    return issues


@pytest.fixture(scope="module")
def proof_text() -> str:
    assert PROOF.exists(), f"页面不存在：{PROOF}"
    return PROOF.read_text(encoding="utf-8")


def test_proof_page_is_clean(proof_text):
    assert check_proof(proof_text) == []


def test_verify_checks_render_exit_code(proof_text):
    assert "exit " in proof_text
    assert "verify" in proof_text
    # 线上接口的 verify 可能是单条对象，也可能是数组；两种都得认
    assert "Array.isArray(v)" in proof_text and "verifyList" in proof_text


def test_dashboard_has_proof_entry_once():
    text = DASH.read_text(encoding="utf-8")
    assert text.count('id="detailProof"') == 1
    assert "/proof.html?tid=" in text
    assert 'target="_blank"' in text and 'rel="noopener"' in text
    # 只加一行，不复制详情弹层
    assert text.count('id="detailDialog"') == 1


# ---------------- 反例：证明判据会红 ----------------


def test_missing_404_branch_is_red(proof_text):
    issues = check_proof(proof_text.replace("卡号不存在", "出错了"))
    assert any("卡号不存在" in i for i in issues)


def test_faking_claim_time_is_red(proof_text):
    issues = check_proof(proof_text.replace("接口未给领取时刻", "约 2 分钟前"))
    assert any("领取时刻" in i for i in issues)


def test_claiming_chain_trust_is_red(proof_text):
    issues = check_proof(proof_text.replace("不证明链上事件本身", "等于链上可信"))
    assert any("边界" in i for i in issues)


def test_external_cdn_is_red(proof_text):
    issues = check_proof(proof_text.replace("</head>", '<script src="https://cdn.example.com/p.js"></script></head>'))
    assert any("外部" in i for i in issues)


def test_absolute_path_leak_is_red(proof_text):
    issues = check_proof(proof_text.replace("</footer>", "<!-- G:\\dswork\\secret --></footer>"))
    assert any("敏感" in i for i in issues)


def test_missing_boundary_note_is_red(proof_text):
    issues = check_proof(proof_text.replace("数据边界", "其他说明"))
    assert any("数据边界" in i for i in issues)


def test_claiming_chain_no_longer_oversells(proof_text):
    assert "一张卡的公开快照" in proof_text
    assert "一张卡的证据链" not in proof_text


# ---------------- T-0919：接口边界字段（不补造时间） ----------------


def _load_dashboard_api():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "dashboard_api_proof", ROOT / "scripts" / "dashboard_api.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_timeline_scope_helper_marks_missing_segments():
    api = _load_dashboard_api()
    scope = api.card_timeline_scope({"id": "T-0915", "claim_agent": "", "result_agent": "agent-1"})
    assert scope["created"] == "not_in_snapshot"
    assert scope["claimed"] == "not_in_snapshot"
    assert scope["source"] == "hive-status+result"
    assert "不补零、不估时" in scope["note"]
    # result_agent 不能被当成认领时刻/认领人
    assert "claim_agent" not in scope


def test_timeline_scope_helper_keeps_provided_values():
    api = _load_dashboard_api()
    full = api.card_timeline_scope({
        "created": "2026-12-16T09:00:00+08:00",
        "claim_agent": "agent-abc",
        "claimed_at": "2026-12-16T09:01:00+08:00",
    })
    assert full["created"] == "included" and full["claimed"] == "included"
    partial = api.card_timeline_scope({"claim_agent": "agent-abc"})
    assert partial["claimed"] == "agent_without_time"
    assert partial["created"] == "not_in_snapshot"


# ---------------- T-1367：独立可读 + 证据包 JSON 下载 ----------------


def _script_of(text: str) -> str:
    m = re.search(r"<script>(.*?)</script>", text, re.S)
    assert m, "页面里没有内联 <script>"
    return m.group(1)


def _js_function(script: str, name: str) -> str:
    """按花括号配对截出一个 function 定义，供 node 单独跑（同 test_dashboard_html 的口径）。"""
    m = re.search(r"function\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", script)
    assert m, f"页面脚本里找不到函数 {name}"
    depth = 0
    for idx in range(m.end() - 1, len(script)):
        ch = script[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script[m.start():idx + 1]
    raise AssertionError(f"函数 {name} 的花括号不配对")


def check_independent_read(text: str) -> list[str]:
    """T-1367 判据：一张卡自解释 + 证据包下载 + 诚实边界，不引登录/外链。"""
    issues: list[str] = []
    low = text.lower()
    for phrase in ("怎么读这一页", "谁领的", "交了什么", "判据怎么过", "缺段原因",
                   "证明了", "没证明", "不证明链上事件与签名", "无签名事件", "不冒充链上可信"):
        if phrase not in text:
            issues.append(f"缺独立可读/诚实边界文案：{phrase}")
    for kw in ("login", "signin", "authorization", "oauth", "localstorage", "cookie"):
        if kw in low:
            issues.append(f"页面出现登录/凭据相关词：{kw}")
    for kw in ("downloadBundle", "下载证据包", "hiveteam.evidence-bundle/v1",
               "generated_at", "source", "timeline", "verify", "delivery", "hashes",
               "snapshot_sha256", "bundle_sha256", "hiveteam.canonical-json/v1",
               "Blob", "createObjectURL", ".download", "未计算", "仅快照哈希",
               "WebCrypto", "hiveteam-evidence-"):
        if kw not in text:
            issues.append(f"缺证据包下载判据：{kw}")
    if "timeline_scope" not in text:
        issues.append("保留既有 timeline_scope 逻辑：timeline_scope 不见了")
    for phrase in ("该卡无此段记录", "接口未给领取时刻", "公开快照未含创建时间", "公开快照未含认领段"):
        if phrase not in text:
            issues.append(f"既有缺段口径缺失：{phrase}")
    if "<script src" in low:
        issues.append("页面引了外部脚本")
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址")
    return issues


def test_proof_independent_read_and_bundle_clean(proof_text):
    assert check_independent_read(proof_text) == []


@pytest.mark.parametrize("phrase", [
    "不证明链上事件与签名", "无签名事件", "不冒充链上可信", "怎么读这一页",
    "谁领的", "缺段原因", "未计算", "hiveteam.evidence-bundle/v1",
])
def test_removing_honest_or_guided_claims_is_red(proof_text, phrase):
    if phrase not in proof_text:
        pytest.skip(f"页面出现该关键词的方式已变：{phrase}")
    mutated = proof_text.replace(phrase, "已确认")
    issues = check_independent_read(mutated)
    assert issues, f"删掉 {phrase!r} 后判据没有变红"


def test_removing_bundle_download_is_red(proof_text):
    for kw in ("downloadBundle", "snapshot_sha256", "Blob", "createObjectURL", ".download"):
        mutated = proof_text.replace(kw, "x")
        assert check_independent_read(mutated), f"删掉 {kw!r} 判据没红"


def test_login_dependency_is_red(proof_text):
    mutated = proof_text.replace("</body>", '<script>fetch("/login")</script></body>')
    issues = check_independent_read(mutated)
    assert any("登录" in i for i in issues), issues


def test_external_script_on_proof_is_red(proof_text):
    mutated = proof_text.replace("</head>", '<script src="/vendor/x.js"></script></head>')
    issues = check_independent_read(mutated)
    assert any("外部脚本" in i for i in issues), issues


def test_bundle_fields_align_with_contract(proof_text):
    schema = json.loads((ROOT / "contracts" / "evidence-bundle.schema.json").read_text(encoding="utf-8"))
    assert schema["properties"]["schema"]["const"] in proof_text
    for field in schema["required"]:
        assert field in proof_text, f"证据包组装缺顶层字段：{field}"
    for field in schema["properties"]["source"]["required"]:
        assert field in proof_text, f"source 缺字段：{field}"
    for field in schema["properties"]["delivery"]["required"]:
        assert field in proof_text, f"delivery 缺字段：{field}"
    for field in schema["properties"]["hashes"]["required"]:
        assert field in proof_text, f"hashes 缺字段：{field}"
    assert schema["properties"]["hashes"]["properties"]["algorithm"]["const"] in proof_text
    assert schema["properties"]["hashes"]["properties"]["canonicalization"]["const"] in proof_text
    for step in ("created", "claimed", "submitted", "finished"):
        assert f'"{step}"' in proof_text
    # 与 docs/证据包-v1.md 的关系要在页面上可追溯（相对路径，不是外链）
    assert "docs/证据包-v1.md" in proof_text
    assert "contracts/evidence-bundle.schema.json" in proof_text


def test_bundle_derivation_does_not_fabricate_missing(proof_text):
    script = _script_of(proof_text)
    tl = _js_function(script, "timelineData")
    assert "timeline_scope" in tl
    assert "该卡无此段记录" in tl and "接口未给领取时刻" in tl
    assert "公开快照未含创建时间" in tl and "公开快照未含认领段" in tl
    bb = _js_function(script, "buildBundle")
    # card 原样用 raw；不往快照里补 created / claimed_at / timeline_scope
    assert "card: raw" in bb
    assert re.search(r"card\.(created|claimed_at|timeline_scope|finished_at)\s*=", bb) is None
    # 无 WebCrypto 时 hash 如实留空（未计算），不填假哈希
    assert 'snapshot_sha256: snapshotHash || ""' in bb
    assert 'bundle_sha256: ""' in bb
    assert re.search(r'[0-9a-f]{64}', bb) is None, "buildBundle 里不许硬编码 64 位假哈希"
    # 不伪造签名事件
    assert "events:" not in bb


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 语法检查")
def test_proof_script_syntax_with_node(proof_text):
    import tempfile
    script = _script_of(proof_text)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "proof.js"
        path.write_text(script, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(path)],
                              capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_bundle_built_in_browser_passes_python_verify(proof_text, tmp_path):
    """浏览器内 buildBundle 组装的证据包，必须能通过 Python 离线校验器；缺段不补造，降级不填假哈希。"""
    script = _script_of(proof_text)
    fns = "\n".join(_js_function(script, n)
                    for n in ("canonical", "verifyList", "normalizeVerify", "timelineData", "buildBundle"))
    card = {
        "id": "T-0942", "state": "done", "title": "浏览器组装测试卡",
        "owner": "agent-abc123", "claim_agent": "agent-abc123", "result_agent": "agent-abc123",
        "created": "2026-12-28T07:00:00+08:00", "updated_at": "2026-12-28T07:30:00+08:00",
        "commit": "a" * 40, "result": "done", "result_summary": "摘要",
        "finished_at": "2026-12-28T07:30:00+08:00",
        "verify": [{"cmd": "python -m pytest -q tests/x.py", "code": 0}],
        "timeline_scope": {"created": "included", "claimed": "agent_without_time",
                           "source": "hive-status+result", "note": "不补零、不估时"},
    }
    minimal = {"id": "T-0001", "state": "ready"}
    harness = (
        'const crypto = require("crypto");\n'
        'var location = {origin: "http://127.0.0.1:8080", host: "127.0.0.1:8080"};\n'
        'function tidFromUrl(){ return "T-0942"; }\n'
        'var sha = function(s){ return crypto.createHash("sha256").update(s, "utf8").digest("hex"); };\n'
        + fns + "\n"
        + "function make(card){\n"
        + '  var h = sha(canonical(card));\n'
        + '  var b = buildBundle(card, card, "2026-12-28T08:00:00+00:00", h);\n'
        + '  b.hashes.bundle_sha256 = sha(canonical(b));\n'
        + "  return b;\n"
        + "}\n"
        + "console.log(JSON.stringify({full: make(" + json.dumps(card, ensure_ascii=False)
        + "), minimal: make(" + json.dumps(minimal, ensure_ascii=False)
        + '), degraded: buildBundle(' + json.dumps(card, ensure_ascii=False)
        + ', ' + json.dumps(card, ensure_ascii=False) + ', "2026-12-28T08:00:00+00:00", null)}));\n'
    )
    p = tmp_path / "proof_bundle_harness.js"
    p.write_text(harness, encoding="utf-8")
    proc = subprocess.run(["node", str(p)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    full, minimal_b, degraded = got["full"], got["minimal"], got["degraded"]

    spec = importlib.util.spec_from_file_location(
        "evidence_bundle_for_proof", ROOT / "scripts" / "evidence_bundle.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 正例：浏览器组装的证据包过 Python verify（exit 0）
    res = mod.verify_bundle(full)
    assert res["exit_code"] == 0, res
    assert full["schema"] == "hiveteam.evidence-bundle/v1"
    assert full["card"] == card  # 原样快照，不补不改
    assert "events" not in full  # 无签名事件，不伪造
    assert full["hashes"]["snapshot_sha256"] == mod.sha256_hex(mod.canonical_json(card))
    assert full["hashes"]["bundle_sha256"] == mod.compute_bundle_hash(full)
    assert full["source"]["endpoint"] == "/api/card/T-0942"
    assert full["source"]["data_generated_at"] == card["updated_at"]
    assert full["source"]["data_time_source"] == "api-card.updated_at"
    assert [r["step"] for r in full["timeline"]] == ["created", "claimed", "submitted", "finished"]
    assert full["timeline"][1]["note"] == "接口未给领取时刻"
    assert full["delivery"]["commit"] == card["commit"]
    assert full["delivery"]["verify"] == [{"cmd": "python -m pytest -q tests/x.py", "code": 0}]

    # 缺段不补造：只有 id/state 的快照，四段全 missing、无 verify、交付空值如实保留
    assert minimal_b["card"] == {"id": "T-0001", "state": "ready"}
    assert all(r["missing"] for r in minimal_b["timeline"])
    assert all("该卡无此段记录" in r["note"] for r in minimal_b["timeline"])
    assert minimal_b["verify"] == []
    assert minimal_b["delivery"]["commit"] == "" and minimal_b["delivery"]["result_summary"] == ""
    assert mod.verify_bundle(minimal_b)["exit_code"] == 0

    # WebCrypto 不可用：hashes 如实留空 → 不能冒充通过（verify 判契约不合法）
    assert degraded["hashes"]["snapshot_sha256"] == ""
    assert degraded["hashes"]["bundle_sha256"] == ""
    assert mod.verify_bundle(degraded)["exit_code"] == 3


# ---------------- T-1370：跨实例证据包导入与验签指引 ----------------


def check_cross_instance_import(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()
    for kw in ('id="bundleFile"', 'type="file"', "FileReader", "readAsText",
               "导入本地证据包", "导入失败", "未知版本", "哈希不符",
               "仅快照哈希，无签名事件", "不做 BIP340 验签",
               "python scripts/evidence_bundle.py verify --bundle", "--pubkey",
               "不上传", "不冒充链上可信"):
        if kw not in text:
            issues.append(f"缺跨实例导入判据：{kw}")
    if "已验签" in text:
        issues.append("页面出现假验签文案：已验签")
    if "验签通过" in text:
        issues.append("页面出现假验签文案：验签通过")
    for api in ("FormData", "XMLHttpRequest", "sendBeacon"):
        if api in text:
            issues.append(f"导入部分出现上传/网络请求 API（应为纯本地 FileReader）：{api}")
    if "http://" in low or "https://" in low:
        issues.append("页面导入了外部地址")
    return issues


def test_proof_cross_instance_import_clean(proof_text):
    assert check_cross_instance_import(proof_text) == []


def test_import_honest_wording_removed_is_red(proof_text):
    for phrase in ("不做 BIP340 验签", "仅快照哈希，无签名事件", "不冒充链上可信", "不上传"):
        assert phrase in proof_text, f"页面原本就缺关键词：{phrase}"
        mutated = proof_text.replace(phrase, "已验签")
        issues = check_cross_instance_import(mutated)
        assert any("已验签" in i for i in issues), f"把 {phrase!r} 换成假验签文案后判据没红"


def test_import_entry_removed_is_red(proof_text):
    mutated = proof_text.replace('id="bundleFile"', 'id="filePicker"')
    issues = check_cross_instance_import(mutated)
    assert any("bundleFile" in i for i in issues), issues


def test_import_no_fake_verification_claim(proof_text):
    # 页面绝不出现「已验签 / 验签通过」类结论；只给命令行指引
    assert "已验签" not in proof_text
    assert "验签通过" not in proof_text
    assert "python scripts/evidence_bundle.py verify --bundle <file> --pubkey <hex>" in proof_text
    assert "本页不做 BIP340 验签" in proof_text


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_import_inspect_bundle_behaviour(proof_text, tmp_path):
    """inspectBundle 纯函数行为：v1 通过解析、v2 未知版本拒绝、缺字段不补造、非对象/非本协议导入失败。"""
    script = _script_of(proof_text)
    fn = _js_function(script, "inspectBundle")
    m = re.search(r"var\s+IMPORT_REQUIRED\s*=\s*\[[^\]]*\];", script)
    assert m, "缺 IMPORT_REQUIRED 常量"
    sample = json.loads((ROOT / "contracts" / "fixtures" / "evidence-bundle.sample.json").read_text(encoding="utf-8"))
    v2 = copy.deepcopy(sample)
    v2["schema"] = "hiveteam.evidence-bundle/v2"
    missing = copy.deepcopy(sample)
    missing.pop("hashes")
    no_id = copy.deepcopy(sample)
    no_id["card"] = {"state": "done"}
    with_events = copy.deepcopy(sample)
    with_events["events"] = [{"id": "x"}]
    cases = [sample, v2, missing, no_id, None, [], {"schema": "other/v1"}, with_events]
    harness = (
        m.group(0) + "\n" + fn + "\n"
        + "var cases = " + json.dumps(cases, ensure_ascii=False) + ";\n"
        + "console.log(JSON.stringify(cases.map(function(c){ var r = inspectBundle(c);"
        + " return {kind: r.kind, message: r.message, hasEvents: r.hasEvents || false, eventCount: r.eventCount || 0}; })));\n"
    )
    p = tmp_path / "import_inspect.js"
    p.write_text(harness, encoding="utf-8")
    proc = subprocess.run(["node", str(p)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got[0]["kind"] == "ok" and got[0]["hasEvents"] is False
    assert "导入成功" in got[0]["message"]
    assert got[1]["kind"] == "version" and "未知版本" in got[1]["message"]
    assert got[2]["kind"] == "missing" and "hashes" in got[2]["message"] and "不补造" in got[2]["message"]
    assert got[3]["kind"] == "missing" and "card.id" in got[3]["message"]
    assert got[4]["kind"] == "invalid" and "导入失败" in got[4]["message"]
    assert got[5]["kind"] == "invalid"
    assert got[6]["kind"] == "invalid"
    assert got[7]["kind"] == "ok" and got[7]["hasEvents"] is True and got[7]["eventCount"] == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_import_hash_check_behaviour(proof_text, tmp_path):
    """导入后的哈希校验：正确包两哈希匹配；篡改卡后报哈希不符；WebCrypto 缺失时写未计算。"""
    script = _script_of(proof_text)
    fns = "\n".join(_js_function(script, n) for n in ("canonical", "inspectBundle"))
    m = re.search(r"var\s+IMPORT_REQUIRED\s*=\s*\[[^\]]*\];", script)
    sample = json.loads((ROOT / "contracts" / "fixtures" / "evidence-bundle.sample.json").read_text(encoding="utf-8"))
    tampered = copy.deepcopy(sample)
    tampered["card"]["title"] = "被篡改的标题"
    harness = (
        'const nodeCrypto = require("crypto");\n'
        + m.group(0) + "\n" + fns + "\n"
        + 'function check(obj){\n'
        + '  var h = obj.hashes;\n'
        + '  var snap = nodeCrypto.createHash("sha256").update(canonical(obj.card), "utf8").digest("hex");\n'
        + '  var clone = JSON.parse(JSON.stringify(obj)); clone.hashes.bundle_sha256 = "";\n'
        + '  var bh = nodeCrypto.createHash("sha256").update(canonical(clone), "utf8").digest("hex");\n'
        + '  return {snapOk: snap === h.snapshot_sha256, bundleOk: bh === h.bundle_sha256};\n'
        + '}\n'
        + "console.log(JSON.stringify({good: check(" + json.dumps(sample, ensure_ascii=False)
        + "), bad: check(" + json.dumps(tampered, ensure_ascii=False) + ")}));\n"
    )
    p = tmp_path / "import_hash.js"
    p.write_text(harness, encoding="utf-8")
    proc = subprocess.run(["node", str(p)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got["good"] == {"snapOk": True, "bundleOk": True}
    assert got["bad"] == {"snapOk": False, "bundleOk": False}
    # 页面代码里的诚实文案：哈希不符 / 未知版本 / 未计算 / 仅快照哈希，无签名事件
    for phrase in ("哈希不符：证据包内容与记录哈希不一致（可能被篡改，不要采信）",
                   "未知版本：schema ", "哈希校验：未计算（当前上下文没有 WebCrypto，或不是安全上下文），不做哈希判定，不声称通过。",
                   "包内没有签名事件：仅快照哈希，无签名事件（不冒充链上可信）。"):
        assert phrase in proof_text, f"导入诚实文案缺失：{phrase}"