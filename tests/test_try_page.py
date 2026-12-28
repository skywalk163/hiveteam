# -*- coding: utf-8 -*-
"""T-0895 验收：/try.html 沙盒闭环的页面判据。

判据盯着三件容易糊弄的事：
1. 「这是演示」必须先说清楚，再谈动效；
2. 编号 + 回放链接必须真能还原（fragment 承载载荷），哈希不可用时要明说；
3. 不许引外部资源，不许假装有 agent 领取。

跑法：python -m pytest -q tests/test_try_page.py
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TRY = ROOT / "web" / "try.html"
DASH = ROOT / "web" / "dashboard.html"


def check_try(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 演示声明
    if "这是演示" not in text:
        issues.append("缺「这是演示」声明")
    if "不会真的派活" not in text:
        issues.append("缺「不会真的派活」的边界说明")

    # 2) 三张预置卡（页面用 JS 渲染，判据看数据源里的三个演示编号 + 渲染模板）
    tids = re.findall(r'tid:\s*"(DEMO-\d{2})"', text)
    if len(tids) != 3 or len(set(tids)) != 3:
        issues.append(f"预置任务演示编号不是 3 个（找到 {len(set(tids))} 个不同编号）")
    if re.search(r"T-\d{4}", text):
        issues.append("页面出现真实卡号格式 T-xxxx（演示编号不得占用真实卡号）")
    if "演示编号" not in text or "不对应真实卡" not in text:
        issues.append("缺「演示编号，不对应真实卡」的诚实标注")
    if "data-pick=" not in text:
        issues.append("任务卡没有接活按钮")

    # 3) 凭证：编号 / 时间 / 任务 / 哈希
    for token in ('"try-" + randHex(4)', "claimed_at", "canonical(", "SHA-256"):
        if token not in text:
            issues.append(f"凭证缺要素：{token}")
    if "哈希不可用" not in text:
        issues.append("缺哈希不可用时的降级文案")
    if "crypto.subtle" not in text:
        issues.append("缺 WebCrypto 调用")

    # 4) 回放：fragment 承载 + 自解析
    if "#p=" not in text:
        issues.append("回放链接没有把载荷放进 fragment")
    if "location.hash" not in text:
        issues.append("页面不会解析回放链接")
    if "b64url" not in text:
        issues.append("缺载荷编码函数")

    # 5) 三步字段与落点
    for name in ("claim", "submit", "done"):
        if f'class="name">{name}' not in text:
            issues.append(f"缺步骤 {name}")
    for where in ("leases/", "results/", "state: done"):
        if where not in text:
            issues.append(f"缺真链落点说明：{where}")
    if "待真实验收" not in text:
        issues.append("演示页没有把「未验收」说清楚，容易被当成真交付")

    # 6) 24 小时过期
    if "24" not in text or "localStorage" not in text:
        issues.append("缺 localStorage + 24 小时过期")
    if "已过期" not in text:
        issues.append("缺过期提示文案")

    # 7) 移动端与可点面积
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")
    if "min-height:44px" not in text:
        issues.append("触控目标不足 44px")
    if "@media" not in text:
        issues.append("缺响应式布局")

    # 8) 不许外部资源 / 追踪
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址（不许引 CDN/字体/追踪）")

    # 9) 署名
    if "G6 · hiveteam" not in text:
        issues.append("页脚缺「G6 · hiveteam」署名")

    # 10) T-0921：服务端签发 + 本地离线降级，两种状态必须如实标注
    for token in ("/api/sandbox/claim", "服务端已签发", "本地演示（离线）", "issued_by",
                  "verifyServerClaim"):
        if token not in text:
            issues.append(f"缺服务端签发或离线降级要素：{token}")
    if "不得" in text and "冒充" not in text:
        issues.append("离线降级没有写明不冒充服务端签发")

    # 11) T-1373：公开体验任务池（/api/tasks.json 的 demo_tasks）+ 诚实空态 + 离线回退
    for token in ("/api/tasks.json", "demo_tasks", "total_ready",
                  "当前没有真实可领任务", "演示体验池", "本地演示（离线回退", "mapDemoTasks",
                  'id="poolNote"'):
        if token not in text:
            issues.append(f"缺公开体验池/空态要素：{token}")
    if 'fetch("/api/tasks.json"' not in text:
        issues.append("页面没有 fetch /api/tasks.json 读取演示体验池")

    # 12) T-1374：沙箱交付证据提交 + ?proof=<编号> 公开证据查看（诚实边界）
    for token in ("/api/sandbox/submit", "/api/sandbox/proof/", "proofIdFromUrl",
                  "proof=", 'id="deliverPanel"', 'id="evEvidence"', 'id="evSummary"',
                  'id="submitEvidence"', "本地演示不产生服务端证据", "不是真实卡验收",
                  "不写 hive 账本", "loadProof", "renderProof", "showDelivery"):
        if token not in text:
            issues.append(f"缺沙箱交付/公开证据要素：{token}")
    if 'fetch("/api/sandbox/submit"' not in text:
        issues.append("页面没有调用 POST /api/sandbox/submit 提交交付证据")
    if 'fetch("/api/sandbox/proof/"' not in text:
        issues.append("页面没有调用 GET /api/sandbox/proof/<编号> 读取公开证据")

    return issues


@pytest.fixture(scope="module")
def try_text() -> str:
    assert TRY.exists(), f"页面不存在：{TRY}"
    return TRY.read_text(encoding="utf-8")


def test_try_page_is_clean(try_text):
    assert check_try(try_text) == []


def test_page_is_self_contained(try_text):
    low = try_text.lower()
    assert "http://" not in low and "https://" not in low
    assert "<script src" not in low and "<link rel=\"stylesheet\"" not in low


def test_three_cards_are_distinct_real_shapes(try_text):
    tids = re.findall(r'tid:\s*"(DEMO-\d{2})"', try_text)
    assert len(tids) == 3 and len(set(tids)) == 3
    assert set(tids) == {"DEMO-01", "DEMO-02", "DEMO-03"}
    # T-1372：预置演示编号不再占用真实卡号格式，且有诚实标注
    assert not re.search(r"T-\d{4}", try_text)
    assert "演示编号" in try_text and "不对应真实卡" in try_text


def test_disclaimer_comes_before_the_action(try_text):
    assert try_text.index("这是演示") < try_text.index("我接这个活")


def test_hash_fallback_is_honest(try_text):
    assert "isSecureContext" in try_text
    assert "哈希不可用" in try_text
    # 回放时要么说一致，要么说不一致，不许沉默
    assert "哈希一致" in try_text and "哈希不一致" in try_text


def test_dashboard_has_entry_but_layout_untouched():
    text = DASH.read_text(encoding="utf-8")
    assert 'href="/try.html"' in text
    assert "5 分钟试一次" in text
    # 入口只加一条，不复制整块
    assert text.count('id="tryEntry"') == 1


# ---------------- 反例：证明判据会红 ----------------


def test_missing_demo_notice_is_red(try_text):
    issues = check_try(try_text.replace("这是演示", "这是一次真实领取"))
    assert any("演示" in i for i in issues)


def test_fake_agent_claim_is_red(try_text):
    issues = check_try(try_text.replace("待真实验收", "已由 doubao-win 验收通过"))
    assert any("未验收" in i or "待真实验收" in i for i in issues)


def test_external_cdn_is_red(try_text):
    issues = check_try(try_text.replace("</head>", '<script src="https://cdn.example.com/x.js"></script></head>'))
    assert any("外部" in i for i in issues)


def test_dropping_one_card_is_red(try_text):
    broken = try_text.replace('tid: "DEMO-03"', 'tid: "DEMO-01"')
    issues = check_try(broken)
    assert any("3 个" in i or "编号" in i for i in issues)


def test_real_card_id_in_sandbox_is_red(try_text):
    """T-1372 反例：把演示编号改回真实卡号格式 T-0941 → 判据必须变红。"""
    broken = try_text.replace('tid: "DEMO-01"', 'tid: "T-0941"')
    issues = check_try(broken)
    assert any("真实卡号" in i for i in issues), issues


def test_missing_demo_id_honesty_note_is_red(try_text):
    issues = check_try(try_text.replace("演示编号", "编号").replace("不对应真实卡", "示例"))
    assert any("演示编号" in i or "不对应真实卡" in i for i in issues), issues


# ---------------- T-0921：服务端签发 + 离线降级 ----------------


def test_try_page_has_server_issue_and_offline_fallback(try_text):
    assert 'fetch("/api/sandbox/claim"' in try_text
    assert "服务端已签发" in try_text and "本地演示（离线）" in try_text
    assert "verifyServerClaim" in try_text and "服务端验签通过" in try_text
    # 在线优先，失败才退回本地（函数会提升，所以比较的是调用点：本地回退只在 catch 里、且位于在线请求之后）
    online = try_text.index('fetch("/api/sandbox/claim", {')
    fallback = try_text.rindex("localPick(t, who)")
    assert online < fallback
    assert "catch(function(){" in try_text[online:fallback]


def test_missing_offline_label_is_red(try_text):
    issues = check_try(try_text.replace("本地演示（离线）", "本地演示"))
    assert any("离线" in i for i in issues)


# ---------------- T-1373：公开体验任务池 demo_tasks + 诚实空态 + 离线回退 ----------------


def test_try_page_uses_demo_tasks_pool(try_text):
    assert 'fetch("/api/tasks.json"' in try_text
    assert "demo_tasks" in try_text and "total_ready" in try_text
    assert "当前没有真实可领任务，以下为演示体验池（不会真的派活）" in try_text
    assert "本地演示（离线回退" in try_text
    assert "POOL_SOURCE" in try_text
    assert 'cache: "no-store"' in try_text


def test_removing_demo_pool_fetch_is_red(try_text):
    issues = check_try(try_text.replace("/api/tasks.json", "/api/other"))
    assert any("/api/tasks.json" in i for i in issues), issues


def test_removing_empty_state_copy_is_red(try_text):
    issues = check_try(try_text.replace("当前没有真实可领任务", "有任务"))
    assert any("当前没有真实可领任务" in i for i in issues), issues


def test_removing_demo_pool_offline_fallback_is_red(try_text):
    issues = check_try(try_text.replace("本地演示（离线回退", "本地演示（"))
    assert any("离线回退" in i for i in issues), issues


def test_removing_pool_note_element_is_red(try_text):
    issues = check_try(try_text.replace('id="poolNote"', 'id="otherNote"'))
    assert any("poolNote" in i for i in issues), issues


def _js_function(script: str, name: str) -> str:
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


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_map_demo_tasks_shape_validation(try_text, tmp_path):
    """mapDemoTasks 纯函数：合法 demo_tasks → 映射为 TASKS；真实卡号/缺字段/非数组 → null（走离线回退）。"""
    script = re.search(r"<script>(.*?)</script>", try_text, re.S).group(1)
    fn = _js_function(script, "mapDemoTasks")
    good = [
        {"id": "DEMO-01", "title": "修复一个测试缺口", "why": "w1",
         "submit_shape": "s1", "demo": True, "claim_endpoint": "/api/sandbox/claim"},
        {"id": "DEMO-02", "title": "补一份文档漂移", "why": "w2",
         "submit_shape": "s2", "demo": True, "claim_endpoint": "/api/sandbox/claim"},
        {"id": "DEMO-03", "title": "给看板加一条空态提示", "why": "w3",
         "submit_shape": "s3", "demo": True, "claim_endpoint": "/api/sandbox/claim"},
    ]
    real_id = [{"id": "T-0941", "title": "真实卡", "why": "w", "submit_shape": "s"}]
    no_title = [{"id": "DEMO-01", "why": "w", "submit_shape": "s"}]
    cases = [good, real_id, no_title, [], None, "bad"]
    harness = (
        fn + "\n"
        + "var cases = " + json.dumps(cases, ensure_ascii=False) + ";\n"
        + "console.log(JSON.stringify(cases.map(mapDemoTasks)));\n"
    )
    p = tmp_path / "try_pool.js"
    p.write_text(harness, encoding="utf-8")
    proc = subprocess.run(["node", str(p)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert [t["tid"] for t in got[0]] == ["DEMO-01", "DEMO-02", "DEMO-03"]
    assert got[0][0]["submit"] == "s1" and got[0][0]["why"] == "w1"
    assert got[1] is None  # 真实卡号不进演示体验池
    assert got[2] is None  # 缺 title 判形状不对 → 回退本地
    assert got[3] is None and got[4] is None and got[5] is None

# ---------------- T-1374：交付证据提交 + ?proof=<编号> 公开证据 ----------------

def test_try_page_has_submit_form_and_proof_view(try_text):
    assert 'fetch("/api/sandbox/submit"' in try_text
    assert 'fetch("/api/sandbox/proof/"' in try_text
    assert "本地演示不产生服务端证据" in try_text and "不伪造提交成功" in try_text
    assert "不是真实卡验收" in try_text and "不写 hive 账本" in try_text
    assert "proofIdFromUrl" in try_text and 'id="proofView"' in try_text
    assert "状态：已过期" in try_text and "状态：不存在" in try_text and "篡改" in try_text
    # 公开证据模式不引外部地址（沿用整页判据）
    low = try_text.lower()
    assert "http://" not in low and "https://" not in low
    # 公开证据视图用的 fetch 必须 no-store（现取，不吃缓存旧值）
    assert 'cache: "no-store"' in try_text


def test_removing_submit_endpoint_is_red(try_text):
    issues = check_try(try_text.replace("/api/sandbox/submit", "/api/sandbox/other"))
    assert any("/api/sandbox/submit" in i for i in issues), issues


def test_removing_local_no_submit_honesty_is_red(try_text):
    issues = check_try(try_text.replace("本地演示不产生服务端证据", "本地演示也可提交"))
    assert any("本地演示不产生服务端证据" in i for i in issues), issues


def test_removing_proof_mode_is_red(try_text):
    issues = check_try(try_text.replace("/api/sandbox/proof/", "/api/sandbox/nope/"))
    assert any("proof" in i for i in issues), issues


def test_removing_proof_scope_honesty_is_red(try_text):
    broken = try_text.replace("不是真实卡验收", "已验收").replace("不写 hive 账本", "已写账本")
    issues = check_try(broken)
    assert any("不是真实卡验收" in i or "不写 hive 账本" in i for i in issues), issues


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 JS 行为检查")
def test_proof_id_from_url_parsing(try_text, tmp_path):
    script = re.search(r"<script>(.*?)</script>", try_text, re.S).group(1)
    fn = _js_function(script, "proofIdFromUrl")
    cases = [
        "?proof=try-0123456789abcdef",
        "?x=1&proof=try-aaaabbbb",
        "?proof=try-abc%2Fdef",
        "?proof=",
        "",
        "?nop=1",
    ]
    harness = (
        "var out = [];\n"
        + "[" + ",".join(json.dumps(c) for c in cases) + "].forEach(function(s){\n"
        + "  var location = { search: s };\n"
        + "  out.push(" + fn + "(location));\n"
        + "});\n"
        + "console.log(JSON.stringify(out));\n"
    )
    p = tmp_path / "try_proof_url.js"
    p.write_text(harness, encoding="utf-8")
    proc = subprocess.run(["node", str(p)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got == ["try-0123456789abcdef", "try-aaaabbbb", "try-abc/def", "", "", ""]
