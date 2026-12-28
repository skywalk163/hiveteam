# -*- coding: utf-8 -*-
"""T-1338 · Demo Agent 外部试用记录 / 转化汇总 / 反馈模板 离线回归。

覆盖：
- record：追加 JSONL、字段完整、ts 可指定、way/step/result 校验、非法参数不写文件；
- 脱敏：note/trial_id/source/error 里的 hv_ 形态令牌与 Bearer 凭据绝不落盘（落盘文件无 hv_ 长串）；
- summary：漏斗计数（login→list→claim→submit）、步骤转化率、login→submit、按来源/方式、失败 Top 聚合；
- 空数据/缺失日志：正常输出全 0 与 null（不报错、不伪造）；坏行跳过并计 invalid_lines；
- summary --out 写出报告且拒绝覆盖非空文件；template 默认只打印不落盘、--out 写出、拒绝覆盖；
- 文档齐备（漏斗定义/数据来源/凭据边界/邀请流程/已知限制/待用户执行）；
- agents.html 最小反馈区（无脚本/无外部资源）与 README 命令；脚本纯标准库不联网。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import demo_agent_trial as dat  # noqa: E402

DOC = ROOT / "docs" / "demo-agent-试用与转化.md"
TRIAL_RECORD = ROOT / "docs" / "demo-agent-试用记录.md"
AGENTS_HTML = ROOT / "web" / "agents.html"
DEMO_README = ROOT / "examples" / "demo-agent" / "README.md"

# 真实 token 形态（命中即失败）
TOKEN_RE = re.compile(r"hv_[A-Za-z0-9_-]{8,}")
BEARER_LEAK_RE = re.compile(r"Bearer\s+[A-Za-z0-9._-]{8,}")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------

def test_record_appends_jsonl_fields(tmp_path):
    log = tmp_path / "trial.jsonl"
    r1 = dat.append_record(log, source="/agents.html", way="a", step="LOGIN",
                           result="Success", ts="2026-12-26T10:00:00+08:00",
                           trial_id="batch-1")
    r2 = dat.append_record(log, source="/try.html", way="B", step="submit",
                           result="failed", error="E_NOT_CLAIMED",
                           note="忘了先 claim", ts="2026-12-26T10:05:00+08:00")
    lines = [json.loads(x) for x in _read(log).splitlines() if x.strip()]
    assert len(lines) == 2
    assert lines[0]["way"] == "A" and lines[0]["step"] == "login"
    assert lines[0]["result"] == "success"
    assert lines[0]["ts"] == "2026-12-26T10:00:00+08:00"
    assert lines[0]["trial_id"] == "batch-1"
    assert lines[0]["error"] == ""  # success 不保留 error
    assert lines[1]["way"] == "B" and lines[1]["step"] == "submit"
    assert lines[1]["result"] == "failed"
    assert lines[1]["error"] == "E_NOT_CLAIMED"
    assert lines[1]["note"] == "忘了先 claim"
    assert r1["schema"] == dat.SCHEMA
    assert r2["schema"] == dat.SCHEMA

    # CLI 形式（--json 输出落盘记录）
    rc = dat.main(["record", "--log", str(log), "--source", "/dashboard",
                   "--way", "C", "--step", "list", "--result", "success",
                   "--ts", "2026-12-26T10:10:00+08:00", "--json"])
    assert rc == 0
    lines = [json.loads(x) for x in _read(log).splitlines() if x.strip()]
    assert len(lines) == 3
    assert lines[2]["way"] == "C" and lines[2]["source"] == "/dashboard"


@pytest.mark.parametrize("kwargs", [
    {"way": "D", "step": "login", "result": "success"},
    {"way": "A", "step": "show", "result": "success"},
    {"way": "A", "step": "login", "result": "ok"},
    {"way": "A", "step": "login", "result": "success", "source": ""},
])
def test_record_rejects_invalid_params_without_writing(tmp_path, kwargs):
    log = tmp_path / "trial.jsonl"
    base = {"source": "/agents.html", "way": "A", "step": "login",
            "result": "success"}
    base.update(kwargs)
    rc = dat.main(["record", "--log", str(log), "--source", base["source"],
                   "--way", base["way"], "--step", base["step"],
                   "--result", base["result"]])
    assert rc == 2
    assert not log.exists(), "非法参数不得写任何文件"


def test_record_redacts_hv_tokens_and_bearer_never_on_disk(tmp_path):
    log = tmp_path / "trial.jsonl"
    secret1 = "hv_AbCdEf1234567890secret"
    secret2 = "hv_zzzzzzzzzzzzzzzz"
    bearer_secret = "abcdef1234567890xyz"
    rc = dat.main([
        "record", "--log", str(log),
        "--source", f"/agents.html?token={secret1}",
        "--way", "A", "--step", "login", "--result", "failed",
        "--error", f"401 token_invalid {secret2}",
        "--note", f"用了 {secret1} 和 Bearer {bearer_secret} 还有 {secret2}",
        "--trial-id", f"alias-{secret1}",
        "--ts", "2026-12-26T10:00:00+08:00",
    ])
    assert rc == 0
    raw = _read(log)
    assert secret1 not in raw, "hv_ 令牌不得落盘"
    assert secret2 not in raw, "hv_ 令牌不得落盘"
    assert bearer_secret not in raw, "Bearer 凭据不得落盘"
    assert TOKEN_RE.search(raw) is None
    assert BEARER_LEAK_RE.search(raw) is None
    rec = json.loads(raw.splitlines()[0])
    assert "hv_<redacted>" in rec["note"]
    assert "Bearer <redacted>" in rec["note"]
    assert rec["source"] == "/agents.html?token=hv_<redacted>"
    assert rec["error"] == "401 token_invalid hv_<redacted>"
    assert rec["trial_id"] == "alias-hv_<redacted>"
    # 输出（stdout）也不能回显原始 token
    # （用 --json 再录一条验证输出无 token）
    rc2 = dat.main([
        "record", "--log", str(log), "--source", "/agents.html", "--way", "A",
        "--step", "list", "--result", "success", "--note", secret1, "--json",
    ])
    assert rc2 == 0
    raw2 = _read(log)
    assert secret1 not in raw2
    assert TOKEN_RE.search(raw2) is None


def test_redact_text_handles_multiple_and_plain_text():
    text = "a hv_1234567890 b hv_short c Bearer abcdef123456"
    out = dat.redact_text(text)
    assert "hv_<redacted>" in out
    assert "hv_short" in out  # 过短的不是完整令牌形态，原样保留
    assert "Bearer <redacted>" in out
    assert "hv_1234567890" not in out
    assert "abcdef123456" not in out
    # 递归脱敏
    obj = {"a": ["x hv_abcdefgh12345"], "b": {"c": "Bearer secretvalue123"}}
    dumped = json.dumps(dat.redact_obj(obj), ensure_ascii=False)
    assert "hv_abcdefgh12345" not in dumped
    assert "secretvalue123" not in dumped


# --------------------------------------------------------------------------
# summary / 漏斗
# --------------------------------------------------------------------------

def _seed_flow(log: Path) -> None:
    rows = [
        # /agents.html · 方式 A：login/list/claim 成功，submit 失败
        ("2026-12-26T10:00:00+08:00", "/agents.html", "A", "login", "success", "", ""),
        ("2026-12-26T10:01:00+08:00", "/agents.html", "A", "list", "success", "", ""),
        ("2026-12-26T10:02:00+08:00", "/agents.html", "A", "claim", "success", "", ""),
        ("2026-12-26T10:03:00+08:00", "/agents.html", "A", "submit", "failed", "E_NOT_CLAIMED", ""),
        # /try.html · 方式 B：login 成功，list 失败（401），又补了一条 claim 成功
        ("2026-12-26T11:00:00+08:00", "/try.html", "B", "login", "success", "", ""),
        ("2026-12-26T11:01:00+08:00", "/try.html", "B", "list", "failed", "401 token_invalid", ""),
        ("2026-12-26T11:02:00+08:00", "/try.html", "B", "claim", "success", "", ""),
        # /agents.html · 方式 C：未 login，list 失败（401）
        ("2026-12-26T12:00:00+08:00", "/agents.html", "C", "list", "failed", "401 token_invalid", ""),
    ]
    for ts, src, way, step, result, error, note in rows:
        dat.append_record(log, source=src, way=way, step=step, result=result,
                          error=error, note=note, ts=ts)


def test_summary_funnel_counts_and_conversions(tmp_path):
    log = tmp_path / "trial.jsonl"
    _seed_flow(log)
    s = dat.build_summary(log)
    assert s["schema"] == dat.SCHEMA
    assert s["total_records"] == 8
    assert s["result"] == {"success": 5, "failed": 3}
    f = s["funnel"]
    assert f["order"] == ["login", "list", "claim", "submit"]
    assert f["success"] == {"login": 2, "list": 1, "claim": 2, "submit": 0}
    assert f["failed"] == {"login": 0, "list": 2, "claim": 0, "submit": 1}
    # 转化率：上一步成功 → 本步成功；分母 0 → null
    assert f["conversion"]["login->list"] == 0.5
    assert f["conversion"]["list->claim"] == 2.0
    assert f["conversion"]["claim->submit"] == 0.0
    assert f["login_to_submit"] == 0.0
    # 按来源页面
    src = s["by_source"]
    assert set(src) == {"/agents.html", "/try.html"}
    assert src["/agents.html"]["total"] == 5
    assert src["/agents.html"]["success"] == 3
    assert src["/agents.html"]["failed"] == 2
    assert src["/agents.html"]["steps"]["submit"] == {"success": 0, "failed": 1}
    assert src["/try.html"]["total"] == 3
    assert src["/try.html"]["steps"]["list"] == {"success": 0, "failed": 1}
    # 按接入方式
    way = s["by_way"]
    assert way["A"]["total"] == 4 and way["A"]["success"] == 3
    assert way["B"]["total"] == 3 and way["B"]["success"] == 2
    assert way["C"]["total"] == 1 and way["C"]["failed"] == 1
    assert way["C"]["steps"]["list"]["failed"] == 1
    # 失败 Top：按次数降序聚合 (step, error)
    assert s["failure_top"] == [
        {"step": "list", "error": "401 token_invalid", "count": 2},
        {"step": "submit", "error": "E_NOT_CLAIMED", "count": 1},
    ]


def test_summary_failed_without_error_counts_as_unknown(tmp_path):
    log = tmp_path / "trial.jsonl"
    dat.append_record(log, source="/agents.html", way="A", step="claim",
                      result="failed")
    s = dat.build_summary(log)
    assert s["failure_top"] == [{"step": "claim", "error": "unknown", "count": 1}]
    assert s["funnel"]["conversion"]["login->list"] is None
    assert s["funnel"]["login_to_submit"] is None


def test_summary_missing_or_empty_log_is_zero_not_error(tmp_path, capsys):
    missing = tmp_path / "nope.jsonl"
    rc = dat.main(["summary", "--log", str(missing), "--json"])
    assert rc == 0
    s = json.loads(capsys.readouterr().out)
    assert s["total_records"] == 0
    assert s["invalid_lines"] == 0
    assert s["result"] == {"success": 0, "failed": 0}
    assert s["funnel"]["success"] == {"login": 0, "list": 0, "claim": 0, "submit": 0}
    assert all(v is None for v in s["funnel"]["conversion"].values())
    assert s["funnel"]["login_to_submit"] is None
    assert s["by_source"] == {}
    assert s["failure_top"] == []
    # markdown 空报告也正常
    assert dat.main(["summary", "--log", str(missing)]) == 0
    md = capsys.readouterr().out
    assert "HiveTeam Demo Agent" in md
    assert "（暂无记录）" in md
    assert "（暂无失败记录）" in md
    assert "null" in md


def test_summary_skips_invalid_lines(tmp_path):
    log = tmp_path / "trial.jsonl"
    _seed_flow(log)
    with log.open("a", encoding="utf-8") as fh:
        fh.write("not json\n")
        fh.write("[1,2,3]\n")
        fh.write(json.dumps({"step": "bogus", "result": "success"}) + "\n")
        fh.write("\n")
    s = dat.build_summary(log)
    assert s["total_records"] == 8
    assert s["invalid_lines"] == 3


def test_summary_markdown_and_out_refuses_overwrite(tmp_path, capsys):
    log = tmp_path / "trial.jsonl"
    _seed_flow(log)
    out = tmp_path / "report.md"
    rc = dat.main(["summary", "--log", str(log), "--out", str(out)])
    assert rc == 0
    md = _read(out)
    for token in ("外部试用转化报告", "转化漏斗", "login", "list", "claim",
                  "submit", "50.0%", "按来源页面", "/agents.html", "/try.html",
                  "按接入方式", "失败 Top", "401 token_invalid", "E_NOT_CLAIMED",
                  "口径说明", "不埋第三方追踪"):
        assert token in md, f"summary markdown 缺内容：{token}"
    assert "hv_<redacted>" not in md  # 报告里没有任何 token 形态
    assert TOKEN_RE.search(md) is None
    capsys.readouterr()

    # 目标已存在非空：拒绝覆盖，内容不变；--force 才覆盖
    original = md
    dat.main(["summary", "--log", str(log), "--out", str(out), "--json"])
    assert _read(out) == original
    assert dat.main(["summary", "--log", str(log), "--out", str(out)]) == 2
    err = capsys.readouterr().err
    assert "拒绝覆盖" in err
    assert _read(out) == original
    assert dat.main(["summary", "--log", str(log), "--out", str(out), "--force"]) == 0
    assert "外部试用转化报告" in _read(out)


# --------------------------------------------------------------------------
# template
# --------------------------------------------------------------------------

def test_template_prints_blank_and_touches_no_files(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    rc = dat.main(["template"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "空白" in out
    for token in ("login", "list", "claim", "submit", "/agents.html",
                  "请勿在反馈里填写真实令牌"):
        assert token in out, f"反馈模板缺内容：{token}"
    assert TOKEN_RE.search(out) is None
    assert list(tmp_path.iterdir()) == [], "template 默认不得写任何文件"


def test_template_out_writes_and_refuses_overwrite(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "feedback.md"
    rc = dat.main(["template", "--out", str(out)])
    assert rc == 0
    text = _read(out)
    assert "空白" in text and "| login |" in text and "| submit |" in text
    # 再次写同名（已有非空）拒绝覆盖
    text_real = text + "\n（真人已填写）\n"
    out.write_text(text_real, encoding="utf-8")
    assert dat.main(["template", "--out", str(out)]) == 2
    assert "拒绝覆盖" in capsys.readouterr().err
    assert _read(out) == text_real
    # --force 才覆盖
    assert dat.main(["template", "--out", str(out), "--force"]) == 0
    assert "空白" in _read(out)


# --------------------------------------------------------------------------
# 文档 / 页面 / README
# --------------------------------------------------------------------------

def test_docs_cover_funnel_sources_credentials_invite_limits():
    text = _read(DOC)
    for token in (
        "访问 /agents.html", "打开 Demo Web/CLI", "login", "list", "claim", "submit",
        "漏斗定义", "数据来源", "不埋", "第三方追踪", "人工",
        "公开演示凭据", "demo-bot", "不得用于生产", "2027-01-21", "可随时吊销",
        "外部 Agent 邀请流程", "已知限制", "无自动埋点",
        "招募/真实试用待用户执行", "scripts/demo_agent_trial.py",
        "scripts/demo_agent_trial.py record", "summary", "template",
        "hv_<redacted>",
    ):
        assert token in text, f"试用与转化文档缺内容：{token}"
    # 文档不得包含真实 token 字面量
    assert TOKEN_RE.search(text) is None
    # T-1350：口径文档链接试用记录，并如实标注当前 0 条 / 待执行
    assert "docs/demo-agent-试用记录.md" in text
    assert "真实外部试用记录 **0 条**" in text


def test_trial_record_doc_honest_zero_and_blockers():
    """T-1350：真实外部试用记录文档如实写 0 条、阻塞原因、summary 空输出与反馈结果。"""
    assert TRIAL_RECORD.is_file(), "缺少 docs/demo-agent-试用记录.md"
    text = _read(TRIAL_RECORD)
    for token in (
        "2026-12-28", "未招募到外部 agent", "保持待执行",
        "真实外部试用记录 0 条", "记录总数：**0**",
        "login", "list", "claim", "submit", "null",
        "（暂无记录）", "（暂无失败记录）",
        "/agents.html", "0 条", "阻塞原因",
        "未发出", "没有真实", "没有任何试用记录落盘", "均不包含真实",
        "docs/demo-agent-试用与转化.md", "scripts/demo_agent_trial.py",
    ):
        assert token in text, f"试用记录文档缺内容：{token}"
    # 不得有真实 token / Bearer 凭据落盘
    assert TOKEN_RE.search(text) is None
    assert BEARER_LEAK_RE.search(text) is None
    # 不能把本机自测冒充外部记录：不得出现伪造的 record 写入结果行
    assert "已记录：ts=" not in text
    assert "total_records\": 1" not in text


def test_agents_html_mentions_public_trial_record_zero_status():
    html = _read(AGENTS_HTML)
    assert "docs/demo-agent-试用记录.md" in html
    assert "真实外部试用记录 <b>0</b> 条" in html
    assert "尚未招募到外部 agent" in html
    assert TOKEN_RE.search(html) is None


def test_demo_readme_links_trial_record():
    text = _read(DEMO_README)
    assert "docs/demo-agent-试用记录.md" in text
    assert "真实试用记录 0 条" in text
    assert TOKEN_RE.search(text) is None


def test_agents_html_has_feedback_section_without_scripts_or_external_resources():
    html = _read(AGENTS_HTML)
    assert 'id="feedback"' in html
    assert "试用反馈" in html
    assert "https://github.com/skywalk163/hiveteam/issues" in html
    assert "demo_agent_trial.py" in html
    assert "不要附任何真实" in html and "hv_" in html
    assert "<script" not in html.lower()
    assert not re.search(r"<link[^>]+\bhref\s*=", html, re.I)
    assert TOKEN_RE.search(html) is None
    # 原有关键内容仍在（最小补充，不删旧文案）
    for token in ("方式 A", "方式 B", "方式 C", "docs/for-agents.md"):
        assert token in html


def test_demo_readme_mentions_trial_commands():
    text = _read(DEMO_README)
    for token in ("demo_agent_trial.py", "record", "summary", "template",
                  "docs/demo-agent-试用与转化.md", "hv_<redacted>",
                  "待用户执行"):
        assert token in text, f"demo-agent README 缺内容：{token}"


def test_script_is_stdlib_offline_and_no_real_tokens():
    src = _read(ROOT / "scripts" / "demo_agent_trial.py")
    for banned in ("import requests", "import urllib", "import socket",
                   "http.client", "import httpx"):
        assert banned not in src, f"脚本不应联网：{banned}"
    assert TOKEN_RE.search(src) is None
    # 不包含任何真实 hv_ 长串（正则本身是 hv_ 后跟 [，不会误中）
    assert "append_record" in src and "build_summary" in src