# -*- coding: utf-8 -*-
"""T-0897 验收：战报卡 /report.html 的判据。

战报卡最容易变成「好看的假数字」。判据盯四件事：
1. 数字必须来自 /api/summary 的 counts，不许写死；
2. 取不到就显示「--」并说明，不许估；
3. 3:4 画布是 1080×1440，导出是本地 canvas，不引外部库；
4. 一句人话里要带数字，不能只有口号。

跑法：python -m pytest -q tests/test_report_page.py
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "web" / "report.html"
SCHEMA = ROOT / "contracts" / "report-export.schema.json"


def check_report(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()

    # 1) 数据来源
    if "/api/summary" not in text:
        issues.append("没有调 /api/summary")
    if 'cache: "no-store"' not in text:
        issues.append("请求没有禁用缓存")
    for key in ("counts", "c.done", "c.total", "today_done"):
        if key not in text:
            issues.append(f"没有读 {key}")

    # 2) 取不到时的降级
    if '"--"' not in text:
        issues.append("缺「--」占位")
    if "不拿假数字顶" not in text:
        issues.append("缺「不拿假数字顶」的说明")
    if "不估算" not in text:
        issues.append("缺「不估算」的声明")

    # 3) 3:4 + 1080×1440
    if "aspect-ratio:3/4" not in text and "aspect-ratio: 3/4" not in text:
        issues.append("卡片不是 3:4")
    if "W = 1080" not in text or "H = 1440" not in text:
        issues.append("导出画布不是 1080×1440")
    if "canvas.width = W" not in text:
        issues.append("导出没有按 1080 宽建画布")

    # 4) 本地导出
    if "toDataURL" not in text or "a.download" not in text:
        issues.append("缺本地 PNG 导出")
    if "createElement(\"canvas\")" not in text:
        issues.append("导出不是用 canvas 画的")

    # 5) 一句人话带数字
    if "件是今天收的" not in text:
        issues.append("缺「一句人话」模板")
    if 'String(s.done)' not in text:
        issues.append("一句人话里没带数字")

    # 6) 不引外部资源
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址")

    # 7) 移动端
    if 'name="viewport"' not in text:
        issues.append("缺 viewport meta")
    if "clamp(" not in text:
        issues.append("字号没有随屏幕缩放")

    return issues


@pytest.fixture(scope="module")
def report_text() -> str:
    assert REPORT.exists(), f"页面不存在：{REPORT}"
    return REPORT.read_text(encoding="utf-8")


def test_report_page_is_clean(report_text):
    assert check_report(report_text) == []


def test_no_hardcoded_business_numbers(report_text):
    """页面里不许出现写死的业务数字（336 / 356 这类），数字只能来自接口。"""
    assert "336" not in report_text
    assert "356" not in report_text


def test_export_size_matches_aspect(report_text):
    assert "1080 / 1440" in report_text or ("W = 1080" in report_text and "H = 1440" in report_text)
    assert "aspect-ratio:3/4" in report_text


# ---------------- 反例 ----------------


def test_missing_dash_placeholder_is_red(report_text):
    issues = check_report(report_text.replace('"--"', '"0"'))
    assert any("--" in i for i in issues)


def test_no_store_removed_is_red(report_text):
    issues = check_report(report_text.replace('cache: "no-store"', 'cache: "force-cache"'))
    assert any("缓存" in i for i in issues)


def test_external_lib_is_red(report_text):
    issues = check_report(report_text.replace("</head>", '<script src="https://cdn.example.com/html2canvas.js"></script></head>'))
    assert any("外部" in i for i in issues)


def test_wrong_aspect_is_red(report_text):
    issues = check_report(report_text.replace("aspect-ratio:3/4", "aspect-ratio:16/9"))
    assert any("3:4" in i for i in issues)


# ---------------- T-1364：结构化数据导出（hiveteam.report-export/v1） ----------------


def check_report_export(text: str) -> list[str]:
    issues: list[str] = []
    low = text.lower()
    for kw in (
        'id="exportJson"', "导出结构化数据（JSON）", "hiveteam.report-export/v1",
        "contracts/report-export.schema.json", "hiveteam-report-",
        "Blob", "createObjectURL", ".download", "JSON.stringify",
        "buildReportExport", "savedTimeExport", "无数据不导出",
        "saved_time", "counts.done", "today_done", "counts.total",
        "counts.shelved", "counts.blocked", "data_generated_at",
        "data_time_source", "empty_reason", "coverage", "basis", "note",
        "saved_minutes_total", "cards_with_estimate", "cards_done",
        "no-store", "stats", "meta",
    ):
        if kw not in text:
            issues.append(f"缺 JSON 导出判据：{kw}")
    m = re.search(r'<button[^>]*id="exportJson"[^>]*>', text)
    if not m or "disabled" not in m.group(0):
        issues.append("JSON 导出按钮没有默认 disabled（取不到数据必须禁用）")
    if "if (!stats) {" not in text:
        issues.append("exportReportJson 缺 stats 为空守卫")
    if "http://" in low or "https://" in low:
        issues.append("页面引用了外部地址")
    if re.search(r"<script[^>]+src=", low):
        issues.append("页面引了外部脚本")
    return issues


def test_report_json_export_clean(report_text):
    assert check_report_export(report_text) == []


def test_report_json_export_schema_shape():
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert schema["additionalProperties"] is False
    assert schema["properties"]["schema"]["const"] == "hiveteam.report-export/v1"
    for key in ("schema", "generated_at", "source", "counts", "saved_time", "display"):
        assert key in schema["required"] and key in schema["properties"]
    for key in ("done", "today", "total", "shelved", "blocked"):
        assert key in schema["properties"]["counts"]["required"]
    ci = schema["$defs"]["count_item"]
    assert set(ci["required"]) == {"value", "source"}
    assert ci["additionalProperties"] is False
    st = schema["properties"]["saved_time"]
    for key in ("available", "saved_minutes_total", "saved_hours_total", "cards_with_estimate",
                "cards_done", "coverage", "basis", "note", "empty_reason"):
        assert key in st["required"]
    src = schema["properties"]["source"]
    for key in ("endpoint", "fetched_at", "generated_at", "data_generated_at",
                "data_time_source", "stale"):
        assert key in src["required"]
    assert src["properties"]["endpoint"]["const"] == "/api/summary"
    # 反例：把顶层 additionalProperties 放开或 schema 常量改坏 → 契约判据变红
    def contract_ok(s: dict) -> bool:
        return (s.get("additionalProperties") is False
                and s["properties"]["schema"].get("const") == "hiveteam.report-export/v1")
    assert contract_ok(schema) is True
    loosened = json.loads(json.dumps(schema))
    loosened["additionalProperties"] = True
    assert contract_ok(loosened) is False


def test_report_json_export_fields_align_with_contract(report_text):
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    assert schema["properties"]["schema"]["const"] in report_text
    for field in schema["required"]:
        assert field in report_text, f"页面缺顶层字段：{field}"
    for field in schema["properties"]["source"]["required"]:
        assert field in report_text, f"source 缺字段：{field}"
    for field in schema["properties"]["saved_time"]["required"]:
        assert field in report_text, f"saved_time 缺字段：{field}"
    for field in schema["properties"]["display"]["required"]:
        assert field in report_text, f"display 缺字段：{field}"
    for field in ("done", "total", "shelved", "blocked"):
        assert ("counts." + field) in report_text
    assert "today_done" in report_text  # counts.today 的来源字段之一


def test_report_json_export_uses_same_stats_object(report_text):
    m = re.search(r"function buildReportExport\([^)]*\)\{(.*?)\n  \}", report_text, re.S)
    assert m, "找不到 buildReportExport"
    body = m.group(1)
    for ref in ("s.done", "s.today", "s.total", "s.shelved", "s.blocked",
                "s.meta", "s.fetched_at", "s.generated_at", "savedTimeExport(s)"):
        assert ref in body, f"buildReportExport 未从同一个 stats 对象读 {ref}"
    assert "s.saved_time_raw" in report_text  # saved_time 原对象在 savedTimeExport 里读
    assert not re.search(r"(done|today|total|shelved|blocked|pending)\s*:\s*\d", body), "发现写死的数字"
    assert "document." not in body and "fetch(" not in body
    # PNG 与 DOM 共用 sentenceOf / stats
    assert "sentenceOf(s)" in report_text
    assert 'setNumbers(stats)' in report_text
    assert 'jb.disabled = !s' in report_text


def test_report_json_export_filename_has_yyyymmdd(report_text):
    assert 'var name = "hiveteam-report-" + todayStr().replace(/-/g, "") + ".json"' in report_text
    assert "hiveteam-report-YYYYMMDD.json" in report_text


def test_report_json_export_no_data_guard(report_text):
    assert "if (!stats) {" in report_text
    assert "无数据不导出" in report_text
    assert "不写 0 冒充" in report_text
    assert "buildReportExport(null)" not in report_text  # 不是靠 null 参数绕过，而是 guard


def test_removing_json_export_is_red(report_text):
    for kw in ("hiveteam.report-export/v1", "导出结构化数据（JSON）", "buildReportExport",
               "createObjectURL", "无数据不导出", "empty_reason", "Blob"):
        mutated = report_text.replace(kw, "x")
        assert check_report_export(mutated), f"删掉 {kw!r} 后判据没红"


def test_removing_disabled_is_red(report_text):
    mutated = report_text.replace('id="exportJson" disabled', 'id="exportJson"')
    issues = check_report_export(mutated)
    assert any("disabled" in i for i in issues), issues


def test_removing_no_data_guard_is_red(report_text):
    mutated = report_text.replace("if (!stats) {", "if (false) {")
    issues = check_report_export(mutated)
    assert any("守卫" in i for i in issues), issues


def test_json_export_external_lib_is_red(report_text):
    mutated = report_text.replace("</head>", '<script src="https://cdn.example.com/jszip.js"></script></head>')
    issues = check_report_export(mutated)
    assert any("外部" in i for i in issues), issues


def _js_function(script: str, name: str) -> str:
    """按花括号配对截出一个 function 定义，供 node 单独跑。"""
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
def test_report_json_export_behaviour_with_node(report_text, tmp_path):
    """buildReportExport 纯函数行为：同源 stats/meta、saved_time 原样带出或空态、无数据返回 null。"""
    script = re.search(r"<script>(.*?)</script>", report_text, re.S).group(1)
    fns = "\n".join(_js_function(script, n) for n in (
        "pad2", "todayStr", "pendingOf", "tailOf", "sentenceOf",
        "numOrNull", "intOrNull", "savedTimeExport", "buildReportExport"))
    stats_full = {
        "done": 531, "total": 555, "today": 1, "today_source": "today_done.length",
        "shelved": 7, "blocked": 1,
        "saved_minutes_total": 120, "cards_with_estimate": 2, "cards_done": 531,
        "fetched_ms": 42, "fetched_at": "2026-12-28T08:00:00.000Z",
        "generated_at": "2026-12-28T16:00:00+08:00",
        "meta": {"data_generated_at": "2026-12-28T15:59:00+08:00", "data_time_source": "status-json",
                 "stale": False, "from_cache": False, "data_level": "ok",
                 "age_s": 1.5, "data_age_s": 60.0},
        "saved_time_raw": {"saved_minutes_total": 120, "saved_hours_total": 2.0,
                           "cards_with_estimate": 2, "cards_done": 531, "coverage": 0.0038,
                           "basis": "card_est_saved_minutes", "note": "估算口径说明"},
    }
    stats_nosaved = dict(stats_full)
    stats_nosaved["saved_time_raw"] = None
    stats_nosaved["meta"] = {}
    stats_nosaved["generated_at"] = None
    harness = (
        fns + "\n"
        + "var full = " + json.dumps(stats_full, ensure_ascii=False) + ";\n"
        + "var nosaved = " + json.dumps(stats_nosaved, ensure_ascii=False) + ";\n"
        + "console.log(JSON.stringify({full: buildReportExport(full),"
        + " nosaved: buildReportExport(nosaved), empty: buildReportExport(null)}));\n"
    )
    p = tmp_path / "report_export.js"
    p.write_text(harness, encoding="utf-8")
    proc = subprocess.run(["node", str(p)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    assert proc.returncode == 0, proc.stderr
    got = json.loads(proc.stdout)
    assert got["empty"] is None  # 无数据不导出

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    full = got["full"]
    assert set(full.keys()) == set(schema["properties"].keys())
    assert set(full["source"].keys()) == set(schema["properties"]["source"]["properties"].keys())
    assert set(full["saved_time"].keys()) == set(schema["properties"]["saved_time"]["properties"].keys())
    assert set(full["display"].keys()) == set(schema["properties"]["display"]["properties"].keys())
    assert set(full["counts"].keys()) == set(schema["properties"]["counts"]["required"])

    assert full["schema"] == "hiveteam.report-export/v1"
    assert full["counts"]["done"] == {"value": 531, "source": "counts.done"}
    assert full["counts"]["today"] == {"value": 1, "source": "today_done.length"}
    assert full["counts"]["total"] == {"value": 555, "source": "counts.total"}
    assert full["counts"]["shelved"] == {"value": 7, "source": "counts.shelved"}
    assert full["counts"]["blocked"] == {"value": 1, "source": "counts.blocked"}
    # display 与 DOM/PNG 同值、与 counts 一致
    assert full["display"]["done"] == full["counts"]["done"]["value"] == 531
    assert full["display"]["today"] == full["counts"]["today"]["value"] == 1
    assert full["display"]["total"] == full["counts"]["total"]["value"] == 555
    assert full["display"]["pending"] == 24
    assert full["display"]["shelved"] == 7 and full["display"]["blocked"] == 1
    assert full["display"]["sentence"] == (
        "其中 1 件是今天收的；剩下 24 件未完成（含搁置 7、受阻 1），卡号都在看板上，点开就能验。")
    assert full["display"]["snapshot_id"] == "snap-42"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", full["display"]["card_date"])
    assert len(full["generated_at"]) >= 10
    # source 来自同一份 meta / 响应字段
    assert full["source"]["endpoint"] == "/api/summary"
    assert full["source"]["fetched_at"] == "2026-12-28T08:00:00.000Z"
    assert full["source"]["generated_at"] == "2026-12-28T16:00:00+08:00"
    assert full["source"]["data_generated_at"] == "2026-12-28T15:59:00+08:00"
    assert full["source"]["data_time_source"] == "status-json"
    assert full["source"]["stale"] is False and full["source"]["from_cache"] is False
    assert full["source"]["data_level"] == "ok"
    assert full["source"]["age_s"] == 1.5 and full["source"]["data_age_s"] == 60.0
    # saved_time 原样带出（含 coverage/basis/note），不重算
    assert full["saved_time"] == {
        "available": True, "saved_minutes_total": 120, "saved_hours_total": 2.0,
        "cards_with_estimate": 2, "cards_done": 531, "coverage": 0.0038,
        "basis": "card_est_saved_minutes", "note": "估算口径说明", "empty_reason": "",
    }

    # 无 saved_time / 无 meta：不编数、不写 0 冒充
    ns = got["nosaved"]
    assert ns["saved_time"] == {
        "available": False, "saved_minutes_total": None, "saved_hours_total": None,
        "cards_with_estimate": None, "cards_done": None, "coverage": None,
        "basis": None, "note": None,
        "empty_reason": "接口未提供 saved_time：无数据、不编数（不写 0 冒充）",
    }
    assert ns["source"]["generated_at"] is None
    assert ns["source"]["data_generated_at"] is None
    assert ns["source"]["data_time_source"] == "unknown"
    assert ns["source"]["stale"] is None and ns["source"]["from_cache"] is None
    assert ns["source"]["data_level"] is None
    assert ns["source"]["age_s"] is None and ns["source"]["data_age_s"] is None
    # 无 saved_time 时 counts/display 仍与同一 stats 一致（不因缺 saved_time 丢数字）
    assert ns["counts"]["done"]["value"] == 531 and ns["display"]["pending"] == 24