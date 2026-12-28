"""T-0676 验收：看板只读聚合 API + SSE 的自检。

这些用例全部离线：聚合用内存卡片，HTTP 用 `127.0.0.1:0` 随机端口起一个
真实服务再打请求，不读真 hive、不依赖浏览器，因此 Windows / Linux / FreeBSD
都能直接跑：

    python -m pytest -q tests/test_dashboard_api.py

覆盖点：
  * 聚合口径（counts / today / cards / agents / series / sync / events）
  * 单卡详情含 result / verify
  * 缓存语义（TTL 内不重复取数；取数失败保留上一份好快照）
  * HTTP 契约（/api/summary、/api/card/<tid>、/api/stream、/api/healthz、CORS）
  * 只读铁律（AST 里没有写类子命令；子进程 argv 只有 status --json）
"""

from __future__ import annotations

import ast
import http.client
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "dashboard_api.py"
STATUS_SAMPLE = ROOT / "web" / "sample-summary.json"

sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_api as api  # noqa: E402

TZ8 = timezone(timedelta(hours=8))
TODAY = datetime.now(TZ8).strftime("%Y-%m-%d")
YESTERDAY = (datetime.now(TZ8) - timedelta(days=1)).strftime("%Y-%m-%d")


def _iso(day: str, clock: str) -> str:
    return f"{day}T{clock}+08:00"


def _sync(repo: str, *, state="up-to-date", behind=False, head="a" * 40, remote=None,
          error=""):
    return {
        "state": state,
        "behind": behind,
        "head_sha": head,
        "remote_sha": remote or head,
        "sync_error": error,
        "repo_path": f"G:\\dswork\\duan-light-merge\\{repo}" if repo else "",
        "last_sync_ts": 1796660152.0,
        "last_sync_at": _iso(YESTERDAY, "23:00:00"),
        "clean": True,
    }


@pytest.fixture()
def cards():
    """8 张卡，覆盖五列 + 搁置/阻塞，带 series、sync_health、result、verify。"""
    return [
        {
            "id": "T-0001", "title": "昨天的已完成卡", "state": "done", "owner": "agent-a",
            "priority": "P1", "repo": "hiveteam", "series": "series-x",
            "claimed_at": _iso(YESTERDAY, "09:00:00"),
            "finished_at": _iso(YESTERDAY, "10:00:00"),
            "result": "done", "result_status": "done",
            "summary": "改了 scripts 里的一个脚本",
            "verify": [{"cmd": "pytest -q tests/test_x.py", "code": 0, "tail": ["1 passed"]}],
            "sync_health": _sync("hive"),
        },
        {
            "id": "T-0002", "title": "今天凌晨完成的卡", "state": "done", "owner": "agent-a",
            "priority": "P1", "repo": "hiveteam", "series": "series-x",
            "claimed_at": _iso(TODAY, "00:01:00"),
            "finished_at": _iso(TODAY, "00:05:00"),
            "result": "done", "verify": [], "sync_health": _sync("hive"),
        },
        {
            "id": "T-0003", "title": "正在跑的卡", "state": "running", "owner": "agent-a",
            "priority": "P2", "repo": "hiveteam", "series": "series-y",
            "claimed_at": _iso(TODAY, "00:10:00"),
            "sync_health": _sync("hive"),
        },
        {
            "id": "T-0004", "title": "待领取的卡", "state": "ready", "owner": "",
            "priority": "P2", "repo": "hiveteam", "series": "series-y",
            "sync_health": _sync("hive"),
        },
        {
            "id": "T-0005", "title": "等验收的卡", "state": "submitted", "owner": "agent-b",
            "priority": "P1", "repo": "light", "series": "series-x",
            "claimed_at": _iso(TODAY, "00:02:00"),
            "sync_health": _sync("light", state="behind", behind=True, head="b" * 40),
        },
        {
            "id": "T-0006", "title": "搁置的卡", "state": "shelved", "owner": "agent-b",
            "priority": "P3", "repo": "hiveteam", "series": "",
            "shelved_at": _iso(YESTERDAY, "12:00:00"), "shelved_from": "ready",
            "sync_health": _sync("hive"),
        },
        {
            "id": "T-0007", "title": "阻塞的卡", "state": "blocked", "owner": "",
            "priority": "P3", "repo": "light", "series": "",
            "sync_health": _sync("light", state="behind", behind=True, head="b" * 40),
        },
        {
            "id": "T-0008", "title": "更早的已完成卡", "state": "done", "owner": "agent-c",
            "priority": "P2", "repo": "hive", "series": "",
            "finished_at": _iso("2026-01-01", "08:00:00"),
            "sync_health": _sync("hive"),
        },
    ]


@pytest.fixture()
def summary(cards):
    return api.aggregate(cards, generated_at=_iso(TODAY, "01:00:00"))


@pytest.fixture()
def server(cards):
    dashboard = api.Dashboard(
        api.StaticStatus(cards), ttl=60.0, cache_file=None, source_label="test",
    )
    dashboard.refresh(force=True)
    srv = api.make_server(
        dashboard,
        host="127.0.0.1",
        port=0,
        allowed_origins=api.DEFAULT_ORIGINS,
        stream_interval=0.15,
        first_wait=1.0,
    )
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def _get(srv, path, headers=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


# ---------------------------------------------------------------- 聚合口径
def test_counts_group_by_state(summary):
    counts = summary["counts"]
    assert counts["ready"] == 1
    assert counts["running"] == 1
    assert counts["submitted"] == 1
    assert counts["done"] == 3
    assert counts["shelved"] == 1
    assert counts["blocked"] == 1
    assert counts["closed"] == 0
    assert counts["total"] == 8


def test_today_uses_beijing_day(summary):
    today = summary["today"]
    assert today["date"] == TODAY
    assert today["done"] == 1  # 只有 T-0002 是今天完成的
    assert summary["today_done"] == 1


def test_cards_keep_pipeline_states_and_trim_done(cards):
    out = api.aggregate(cards, generated_at=_iso(TODAY, "01:00:00"), max_done_cards=1)
    done = [c for c in out["cards"] if c["state"] == "done"]
    assert [c["id"] for c in done] == ["T-0002"]  # 只留最近一张 done
    assert out["counts"]["done"] == 3  # 总量不受裁剪影响
    assert out["cards_truncated"] is True
    hot = {c["id"] for c in out["cards"] if c["state"] != "done"}
    assert hot == {"T-0003", "T-0004", "T-0005", "T-0006", "T-0007"}


def test_card_view_fields(summary):
    card = next(c for c in summary["cards"] if c["id"] == "T-0003")
    assert set(card) >= {"id", "title", "state", "owner", "priority", "repo",
                         "series", "updated_at"}
    assert card["owner"] == api.mask_agent("agent-a")
    assert card["updated_at"] == _iso(TODAY, "00:10:00")


def test_agents_rollup(summary):
    # T-0743：对外 agents[] 用脱敏代号，内部仍按真实名聚合。
    a, b, c = (api.mask_agent(name) for name in ("agent-a", "agent-b", "agent-c"))
    agents = {row["id"]: row for row in summary["agents"]}
    assert agents[a]["done"] == 2
    assert agents[a]["running"] == 1
    assert agents[a]["total"] == 3
    assert agents[a]["last_active"] == _iso(TODAY, "00:10:00")
    assert agents[b]["submitted"] == 1
    assert agents[c]["done"] == 1
    # 按完成数降序
    assert [row["id"] for row in summary["agents"]][0] == a


def test_series_progress(summary):
    series = {s["name"]: s for s in summary["series"]}
    assert series["series-x"]["total"] == 3
    assert series["series-x"]["done"] == 2
    assert series["series-x"]["percent"] == 67
    assert series["series-y"]["total"] == 2
    assert series["series-y"]["done"] == 0
    assert "" not in series  # 没 series 的卡不聚合成一个空名系列


def test_sync_health_per_repo(summary):
    sync = summary["sync"]
    assert set(sync) == {"hive", "light"}
    assert sync["hive"]["state"] == "up-to-date"
    assert sync["hive"]["behind"] is False
    assert sync["light"]["behind"] is True
    assert sync["light"]["head_sha"] == "b" * 40
    assert sync["hive"]["remote_sha"]


def test_events_derived_sorted_and_limited(cards):
    out = api.aggregate(cards, generated_at=_iso(TODAY, "01:00:00"), max_events=4)
    events = out["events"]
    assert len(events) == 4
    stamps = [e["ts"] for e in events]
    assert stamps == sorted(stamps, reverse=True)
    assert set(events[0]) == {"ts", "tid", "title", "from", "to", "agent"}
    running = [e for e in out["events"] + events if e["tid"] == "T-0003"][0]
    assert (running["from"], running["to"]) == ("assigned", "running")
    done_today = [e for e in api.aggregate(cards)["events"] if e["tid"] == "T-0002"][0]
    assert done_today["to"] == "done"
    assert done_today["ts"] == _iso(TODAY, "00:05:00")


def test_summary_is_json_serializable(summary):
    text = json.dumps(summary, ensure_ascii=False)
    assert api.mask_agent("agent-a") in text
    assert '"agent-a"' not in text  # 代号是 agent-<hex>，不会原样回真实名
    assert json.loads(text)["counts"]["total"] == 8


def test_aggregate_is_fast_on_555_cards():
    """500+ 卡时聚合本身要够快（慢的是 hive 取数，不是聚合）。"""
    cards = []
    for i in range(600):
        state = ["ready", "running", "submitted", "done"][i % 4]
        cards.append({
            "id": f"T-{i:04d}", "title": f"卡 {i}", "state": state,
            "owner": f"agent-{i % 7}", "priority": "P1", "repo": "hiveteam",
            "series": f"s-{i % 5}",
            "claimed_at": _iso(TODAY, "00:00:00"),
            "finished_at": _iso(TODAY, "00:30:00") if state == "done" else "",
            "sync_health": _sync("hive"),
        })
    started = time.monotonic()
    out = api.aggregate(cards, max_events=60)
    elapsed = time.monotonic() - started
    # 取 5 次里最快的一次：聚合是纯函数，首次可能被 Windows 杀软/冷缓存/CI 并发拖慢（T-0920 去抖，T-0921 再放宽以免误红）
    best = elapsed
    for _ in range(4):
        t0 = time.monotonic()
        api.aggregate(cards, max_events=60)
        best = min(best, time.monotonic() - t0)
    assert out["counts"]["total"] == 600
    limit = 2.0 if sys.platform == "win32" else 1.0   # 只挡「数量级不对」的退化，不做微基准
    assert best < limit, f"聚合 600 卡最快一次也用了 {best:.2f}s，太慢（首次 {elapsed:.2f}s，阈值 {limit}s）"


# ---------------------------------------------------------------- 缓存语义
class _CountingSource:
    def __init__(self, cards, fail_after=None):
        self.cards = cards
        self.calls = 0
        self.fail_after = fail_after

    def __call__(self):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise api.SourceError("取数炸了")
        return list(self.cards)


def test_ttl_cache_avoids_second_fetch(cards):
    source = _CountingSource(cards)
    dashboard = api.Dashboard(source, ttl=60.0, cache_file=None)
    first = dashboard.get()
    second = dashboard.get()
    assert first is second
    assert source.calls == 1
    again = dashboard.refresh(force=True)
    assert again is not first
    assert source.calls == 2


def test_failed_refresh_keeps_last_snapshot(cards):
    source = _CountingSource(cards, fail_after=1)
    dashboard = api.Dashboard(source, ttl=0.0, cache_file=None)
    good = dashboard.refresh(force=True)
    assert good.summary["counts"]["total"] == 8
    # 显式把快照的取数时刻推到过去，避免 ttl=0 在低精度时钟上 age_s 仍为 0 的假绿。
    good.fetched_at = time.time() - 10
    stale = dashboard.get()  # 快照已过期 → 触发刷新，但取数失败
    assert stale is good
    assert "取数炸了" in dashboard.last_error()


def test_card_detail_has_result_and_verify(cards):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0)
    dashboard.refresh(force=True)
    detail = dashboard.card("T-0001")
    assert detail["result"] == "done"
    assert detail["verify"][0]["cmd"].startswith("pytest")
    assert detail["updated_at"] == _iso(YESTERDAY, "10:00:00")
    assert dashboard.card("T-9999") is None


def test_status_file_source_reads_list_and_dict(tmp_path, cards):
    as_list = tmp_path / "list.json"
    as_list.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    assert len(api.StatusFile(as_list)()) == 8
    as_dict = tmp_path / "dict.json"
    as_dict.write_text(json.dumps({"tasks": cards}, ensure_ascii=False), encoding="utf-8")
    assert len(api.StatusFile(as_dict)()) == 8


# ---------------------------------------------------------------- HTTP 契约
def test_summary_endpoint(server):
    status, headers, body = _get(
        server, "/api/summary", {"Origin": "https://hiveteam.quye.com"}
    )
    assert status == 200
    assert headers["Content-Type"].startswith("application/json")
    assert headers["Access-Control-Allow-Origin"] == "https://hiveteam.quye.com"
    data = json.loads(body.decode("utf-8"))
    for key in ("generated_at", "counts", "today", "cards", "agents", "series",
                "sync", "events"):
        assert key in data
    assert data["counts"]["total"] == 8
    assert data["meta"]["stale"] is False


def test_summary_endpoint_localhost_origin_allowed(server):
    status, headers, _ = _get(
        server, "/api/summary", {"Origin": "http://localhost:8080"}
    )
    assert status == 200
    assert headers["Access-Control-Allow-Origin"] == "http://localhost:8080"


def test_unlisted_origin_gets_no_cors_header(server):
    status, headers, _ = _get(server, "/api/summary", {"Origin": "https://evil.example"})
    assert status == 200
    assert "Access-Control-Allow-Origin" not in headers


def test_options_preflight(server):
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        conn.request("OPTIONS", "/api/summary",
                     headers={"Origin": "https://hiveteam.quye.com",
                              "Access-Control-Request-Method": "GET"})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 204
        assert resp.getheader("Access-Control-Allow-Origin") == "https://hiveteam.quye.com"
        assert "GET" in resp.getheader("Access-Control-Allow-Methods")
    finally:
        conn.close()


def test_card_endpoint(server):
    status, _, body = _get(server, "/api/card/T-0001")
    assert status == 200
    data = json.loads(body.decode("utf-8"))
    assert data["id"] == "T-0001"
    assert data["verify"][0]["code"] == 0


def test_card_endpoint_404_and_400(server):
    status, _, body = _get(server, "/api/card/T-9999")
    assert status == 404
    assert json.loads(body.decode("utf-8"))["error"] == "card_not_found"
    status, _, body = _get(server, "/api/card/..%2Fetc")
    assert status == 400
    assert json.loads(body.decode("utf-8"))["error"] == "bad_tid"


def test_healthz(server):
    status, _, body = _get(server, "/api/healthz")
    assert status == 200
    data = json.loads(body.decode("utf-8"))
    assert data["ok"] is True
    assert data["snapshot"] is True


def test_unknown_path_404(server):
    status, headers, body = _get(server, "/api/nope")
    assert status == 404
    assert json.loads(body.decode("utf-8"))["code"] == 404
    assert headers["Content-Type"].startswith("application/json")


def _read_sse_frames(srv, count, deadline_s=5.0):
    """连上 /api/stream，取下 count 个 data 帧（跳过注释/空行）。"""
    conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
    frames = []
    try:
        conn.request("GET", "/api/stream")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.getheader("Content-Type").startswith("text/event-stream")
        deadline = time.monotonic() + deadline_s
        while len(frames) < count and time.monotonic() < deadline:
            line = resp.readline()
            if not line:
                break
            text = line.decode("utf-8").strip()
            if text.startswith("data:"):
                frames.append(json.loads(text[len("data:"):].strip()))
        return frames
    finally:
        conn.close()


def test_stream_pushes_summary_then_heartbeat(server):
    frames = _read_sse_frames(server, 2)
    assert len(frames) == 2, f"只收到 {len(frames)} 帧"
    assert "summary" in frames[0]
    assert frames[0]["summary"]["counts"]["total"] == 8
    assert frames[1]["type"] == "heartbeat"
    assert "counts" not in frames[1]  # 心跳不能带聚合字段，否则前端会当成新快照


def test_stream_waits_without_snapshot_then_pushes(cards):
    """冷启动：SSE 先给心跳，等首份快照到了再推 summary。"""
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.1, first_wait=0.0)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection(*srv.server_address, timeout=5)
        conn.request("GET", "/api/stream")
        resp = conn.getresponse()
        first = resp.readline()
        while first and not first.decode("utf-8").startswith("data:"):
            first = resp.readline()
        assert json.loads(first.decode("utf-8").strip()[5:])["type"] == "heartbeat"
        dashboard.refresh(force=True)
        deadline = time.monotonic() + 5
        got = None
        while time.monotonic() < deadline:
            line = resp.readline()
            if not line:
                break
            text = line.decode("utf-8").strip()
            if text.startswith("data:"):
                payload = json.loads(text[5:])
                if "summary" in payload:
                    got = payload
                    break
        assert got is not None
        assert got["summary"]["counts"]["total"] == 8
        conn.close()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


# ---------------------------------------------------------------- 只读铁律
FORBIDDEN_SUBCOMMANDS = {"take", "submit", "land", "close"}


def _module_source() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_no_write_subcommand_strings_in_code():
    """代码里不出现写类子命令字符串（AST 精确比对，避免被 close_connection 误伤）。

    T-0920：HTTP 响应头 `{"Connection": "close"}` 也是字符串常量，但不是 hive 子命令，按父节点放行。
    """
    tree = ast.parse(_module_source())
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def _is_http_close_header(node) -> bool:
        parent = parents.get(node)
        if not isinstance(parent, ast.Dict):
            return False
        for key, value in zip(parent.keys, parent.values):
            if value is node and isinstance(key, ast.Constant) and key.value == "Connection":
                return True
        return False

    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.strip().lower() in FORBIDDEN_SUBCOMMANDS:
                if node.value.strip().lower() == "close" and _is_http_close_header(node):
                    continue
                offenders.append((node.lineno, node.value))
    assert not offenders, f"出现了写类子命令字符串：{offenders}"


def test_status_command_only_runs_status(monkeypatch, tmp_path):
    captured = {}

    class _Done:
        returncode = 0
        stdout = b'[{"id": "T-1", "state": "ready", "title": "x"}]'
        stderr = b""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env") or {}
        return _Done()

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    (tmp_path / "hive.py").write_text("# stub", encoding="utf-8")
    source = api.StatusCommand(tmp_path, python="python3")
    cards = source()
    assert len(cards) == 1
    argv = captured["cmd"]
    assert argv[-2:] == ["status", "--json"]
    assert not (set(a.lower() for a in argv[1:]) & FORBIDDEN_SUBCOMMANDS)
    # 默认给子进程钉住“不自动同步”，看板不碰协调仓的写
    assert captured["env"].get("HIVE_SYNC_NO_AUTOSYNC") == "1"


def test_status_command_reports_nonzero(monkeypatch, tmp_path):
    class _Fail:
        returncode = 3
        stdout = b""
        stderr = "锁被占用".encode("utf-8")

    monkeypatch.setattr(api.subprocess, "run", lambda *a, **k: _Fail())
    (tmp_path / "hive.py").write_text("# stub", encoding="utf-8")
    with pytest.raises(api.SourceError) as excinfo:
        api.StatusCommand(tmp_path)()
    assert "rc=3" in str(excinfo.value)


def test_missing_hive_script_is_source_error(tmp_path):
    with pytest.raises(api.SourceError):
        api.StatusCommand(tmp_path)()


# ---------------------------------------------------------------- 命令行
def test_cli_once_json_from_status_file(tmp_path, cards):
    snapshot = tmp_path / "status.json"
    snapshot.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--once", "--json",
         "--status-file", str(snapshot), "--no-cache"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        env={**dict(__import__("os").environ), "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    data = json.loads(proc.stdout.decode("utf-8"))
    assert data["counts"]["total"] == 8
    assert data["counts"]["done"] == 3
    assert data["source"] == "status-file"


def test_cli_reports_failure_rc(tmp_path):
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--once", "--json",
         "--status-file", str(tmp_path / "不存在.json"), "--no-cache"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        env={**dict(__import__("os").environ), "PYTHONIOENCODING": "utf-8"},
    )
    assert proc.returncode == 1
    assert "取数失败" in proc.stderr.decode("utf-8", "replace")


def test_cli_accepts_deploy_flags(tmp_path):
    """T-0675 的容器启动行：--serve --host 0.0.0.0 --port 8099 必须能解析。"""
    args = api.build_parser([]).parse_args(
        ["--serve", "--host", "0.0.0.0", "--port", "8099"]
    )
    assert args.serve is True
    assert args.host == "0.0.0.0"
    assert args.port == 8099


def test_cache_file_roundtrip(tmp_path, cards):
    cache = tmp_path / "cache" / "summary.json"
    source = _CountingSource(cards)
    first = api.Dashboard(source, ttl=60.0, cache_file=cache)
    first.refresh(force=True)
    assert cache.is_file()

    second = api.Dashboard(_CountingSource(cards), ttl=60.0, cache_file=cache)
    snap = second.load_cache()
    assert snap is not None
    assert snap.summary["counts"]["total"] == 8
    assert snap.from_cache is True
    # 盘上缓存只有摘要：详情标 detail_truncated，而不是假装完整
    detail = second.card("T-0001")
    assert detail["detail_truncated"] is True


def test_sample_summary_matches_contract():
    """web/sample-summary.json（T-0672 前端契约）的关键字段，聚合结果要有同名同形。"""
    sample = json.loads(STATUS_SAMPLE.read_text(encoding="utf-8"))
    needed = {"generated_at", "counts", "today", "cards", "agents", "series",
              "sync", "events"}
    assert needed <= set(sample)
    assert {"ready", "assigned", "running", "submitted", "done", "total"} <= set(sample["counts"])


# ---------------------------------------------------------------- T-0738 数据新鲜度
def test_aggregate_keeps_data_time_and_fetch_time_apart():
    """generated_at 必须等于数据时刻，fetched_at 是另一路传进来的取数时刻。"""
    data_time = "2026-12-08T00:55:00+08:00"
    fetch_time = "2026-12-09T11:54:00+00:00"
    out = api.aggregate(
        [],
        data_generated_at=data_time,
        data_time_source="file-mtime",
        meta={"fetched_at": fetch_time, "fetch_ms": 12},
    )
    assert out["generated_at"] == data_time
    assert out["meta"]["generated_at"] == data_time
    assert out["meta"]["data_generated_at"] == data_time
    assert out["meta"]["data_time_source"] == "file-mtime"
    assert out["meta"]["fetched_at"] == fetch_time


def test_aggregate_without_data_time_is_unknown_not_now():
    """取不到数据时刻就报 None + unknown，绝不能把 now 当数据时刻。"""
    out = api.aggregate([], generated_at=_iso(TODAY, "01:00:00"))
    assert out["meta"]["data_generated_at"] is None
    assert out["meta"]["data_time_source"] == "unknown"


def test_status_file_uses_file_mtime_as_data_time(tmp_path, cards):
    """status-file 的诚实数据时刻：没有自带时间时用文件 mtime。"""
    path = tmp_path / "status.json"
    path.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    import os
    old = time.time() - 3600
    os.utime(path, (old, old))
    source = api.StatusFile(path)
    assert len(source()) == 8
    assert source.data_time_source == "file-mtime"
    dt = api._parse_iso(source.data_generated_at)
    assert dt is not None
    assert abs(dt.timestamp() - old) < 2


def test_status_file_payload_time_wins_over_mtime(tmp_path, cards):
    """快照自带 data_generated_at 时优先用它，mtime 只做兜底。"""
    stamp = "2026-12-07T23:00:00+08:00"
    path = tmp_path / "status.json"
    path.write_text(json.dumps({"data_generated_at": stamp, "tasks": cards}, ensure_ascii=False),
                    encoding="utf-8")
    source = api.StatusFile(path)
    source()
    assert source.data_generated_at == stamp
    assert source.data_time_source == "payload:data_generated_at"


def test_snapshot_freshness_levels():
    """数据年龄分级：ok / warn / critical / unknown，按数据时刻而非取数时刻。"""
    now = datetime.now(timezone.utc)
    def snap_for(stamp, **kw):
        meta = {"data_generated_at": stamp}
        return api.Snapshot(
            summary={"meta": meta}, cards_by_id={}, fetched_at=time.time(),
            fetch_ms=1, generation=1, data_generated_at=stamp, **kw)
    ok = snap_for(_iso_ts_to_str(now - timedelta(minutes=3)))
    assert ok.payload()["meta"]["data_level"] == "ok"
    warn = snap_for(_iso_ts_to_str(now - timedelta(minutes=20)))
    assert warn.payload()["meta"]["data_level"] == "warn"
    crit = snap_for(_iso_ts_to_str(now - timedelta(hours=34)))
    assert crit.payload()["meta"]["data_level"] == "critical"
    assert crit.payload()["meta"]["data_stale"] is True
    unknown = snap_for("")
    assert unknown.payload()["meta"]["data_level"] == "unknown"
    assert unknown.payload()["meta"]["data_age_s"] is None


def _iso_ts_to_str(dt):
    return dt.isoformat(timespec="seconds")


def test_dashboard_passes_data_time_through(tmp_path, cards):
    """Dashboard 从 source 取数据时刻并透传到 meta（不是刷新时刻）。"""
    source = api.StaticStatus(cards, data_generated_at="2026-12-08T00:55:00+08:00",
                              data_time_source="test-file-mtime")
    dashboard = api.Dashboard(source, ttl=60.0, cache_file=None)
    snap = dashboard.refresh(force=True)
    meta = snap.payload()["meta"]
    assert meta["data_generated_at"] == "2026-12-08T00:55:00+08:00"
    assert meta["data_time_source"] == "test-file-mtime"
    assert meta["generated_at"] == "2026-12-08T00:55:00+08:00"
    assert meta["fetched_at"] != meta["data_generated_at"]
    assert meta["data_level"] == "critical"

# ---------------------------------------------------------- /api/tasks.json
# T-0749 交付物 4：公开目录必须有界（只回 ready、条数硬上限、超了要标出来）。
def _serve(cards, *, max_tasks=api.DEFAULT_MAX_TASKS):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0,
                              cache_file=None, source_label="test")
    dashboard.refresh(force=True)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.15, first_wait=1.0,
                          max_tasks=max_tasks)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, thread


def _stop(srv, thread):
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=3)


def _ready_card(tid, **extra):
    card = {"id": tid, "title": "可领的 " + tid, "state": "ready", "owner": "",
            "priority": "P1", "repo": "hiveteam", "series": "series-x",
            "needs": ["code"], "paths": ["scripts"],
            "verify": ["bash scripts/p5_submission_check.sh"],
            "complexity": "medium",
            "updated_at": _iso(TODAY, "01:00:00")}
    card.update(extra)
    return card


def test_tasks_json_only_ready_with_bounded_projection(cards):
    srv, thread = _serve(cards)
    try:
        status, headers, body = _get(srv, "/api/tasks.json")
    finally:
        _stop(srv, thread)
    assert status == 200
    payload = json.loads(body)
    assert payload["total_ready"] == 1
    assert [t["id"] for t in payload["tasks"]] == ["T-0004"]
    task = payload["tasks"][0]
    # 外部只需要「拿什么活、怎么验」，内部字段（owner/result/summary）不该出现
    assert set(task) == {"id", "title", "repo", "priority", "series", "needs",
                         "paths", "verify", "complexity", "updated_at"}
    assert "owner" not in task and "result" not in task
    assert payload["truncated"] is False
    assert payload["limit"] == api.DEFAULT_MAX_TASKS


def test_tasks_json_limit_is_hard_capped(cards):
    srv, thread = _serve(cards)
    try:
        status, _, body = _get(srv, "/api/tasks.json?limit=99999")
    finally:
        _stop(srv, thread)
    payload = json.loads(body)
    assert status == 200
    assert payload["limit"] == api.HARD_MAX_TASKS
    assert payload["limit_clamped"] is True


def test_tasks_json_rejects_bad_limit(cards):
    srv, thread = _serve(cards)
    try:
        for bad in ("abc", "0", "-3"):
            status, _, body = _get(srv, "/api/tasks.json?limit=" + bad)
            assert status == 400, bad
            assert json.loads(body)["error"] == "bad_limit"
    finally:
        _stop(srv, thread)


def test_tasks_json_truncates_and_says_so():
    many = [_ready_card("T-%04d" % i) for i in range(5)]
    srv, thread = _serve(many, max_tasks=2)
    try:
        status, _, body = _get(srv, "/api/tasks.json")
        assert status == 200
        payload = json.loads(body)
        assert payload["count"] == 2
        assert payload["total_ready"] == 5
        assert payload["truncated"] is True
        assert len(payload["tasks"]) == 2
        # limit 参数可以在默认值之内再收窄
        _, _, body2 = _get(srv, "/api/tasks.json?limit=1")
        assert json.loads(body2)["count"] == 1
    finally:
        _stop(srv, thread)


def test_make_server_clamps_max_tasks(cards):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0, max_tasks=9999)
    try:
        assert srv.max_tasks == api.HARD_MAX_TASKS
    finally:
        srv.server_close()


def test_leaky_card_is_skipped_not_fatal():
    """一张带内部机器名的旧卡不该把整份快照带死（2026-12-14 看板冻结事故）。

    口径：投影仍然 fail-closed——这张卡不进 cards、也不进 events；
    但 counts.total 照实报（不许静默少卡），少掉的是谁在 meta 里点名。
    """
    cards = [
        {"id": "T-0900", "title": "正常卡", "state": "ready", "owner": "",
         "priority": "P2", "repo": "hiveteam", "claimed_at": "",
         "finished_at": "", "sync_health": _sync("hive")},
        {"id": "T-0901", "title": "accept.sh 环境欠账：workbuddy 账户消失",
         "state": "done", "owner": "agent-x", "priority": "P2", "repo": "hiveteam",
         "finished_at": _iso(YESTERDAY, "12:00:00"), "sync_health": _sync("hive")},
    ]
    out = api.aggregate(cards, generated_at=_iso(TODAY, "01:00:00"))
    ids = {c["id"] for c in out["cards"]}
    assert "T-0900" in ids
    assert "T-0901" not in ids
    assert out["counts"]["total"] == 2
    assert out["meta"]["projection_skipped_total"] == 1
    assert out["meta"]["projection_skipped"][0]["id"] == "T-0901"
    assert all(e["tid"] != "T-0901" for e in out["events"])
    assert all("workbuddy" not in json.dumps(c, ensure_ascii=False) for c in out["cards"])

# ------------------------------------------------ T-0891 阈值入 meta（同源）
def _snap(*, ttl=60.0, warn=600.0, crit=1800.0, age_s=0.0):
    now = datetime.now(timezone.utc)
    generated = (now - timedelta(seconds=age_s)).isoformat()
    summary = api.aggregate([], generated_at=generated)
    return api.Snapshot(summary, {}, time.time(), 1.0, 1, ttl=ttl,
                        data_generated_at=generated,
                        data_warn_s=warn, data_critical_s=crit)


def test_meta_carries_thresholds_and_poll_interval():
    meta = _snap(ttl=7200.0, warn=600.0, crit=1800.0).payload()["meta"]
    assert meta["poll_interval_s"] == 7200.0
    assert meta["data_warn_s"] == 600.0
    assert meta["data_critical_s"] == 1800.0


def test_meta_thresholds_match_same_request_decision():
    """同一次 payload 里：meta 给的阈值必须就是这次判 level 用的那组。"""
    for age_s, want in ((0, "ok"), (700, "warn"), (2000, "critical")):
        meta = _snap(age_s=age_s, warn=600.0, crit=1800.0).payload()["meta"]
        assert meta["data_level"] == want
        assert meta["data_warn_s"] == 600.0 and meta["data_critical_s"] == 1800.0


def test_meta_thresholds_follow_custom_values():
    meta = _snap(age_s=100.0, warn=50.0, crit=5000.0).payload()["meta"]
    assert meta["data_warn_s"] == 50.0 and meta["data_level"] == "warn"


def test_env_thresholds_read_hive_and_dashboard_names(monkeypatch):
    monkeypatch.delenv("DASHBOARD_DATA_WARN_S", raising=False)
    monkeypatch.setenv("HIVE_DATA_WARN_S", "120")
    assert api._env_seconds("DASHBOARD_DATA_WARN_S", "HIVE_DATA_WARN_S",
                            default=600.0) == 120.0
    monkeypatch.setenv("DASHBOARD_DATA_WARN_S", "90")
    assert api._env_seconds("DASHBOARD_DATA_WARN_S", "HIVE_DATA_WARN_S",
                            default=600.0) == 90.0
    monkeypatch.setenv("HIVE_DATA_WARN_S", "abc")
    monkeypatch.setenv("DASHBOARD_DATA_WARN_S", "  ")
    assert api._env_seconds("DASHBOARD_DATA_WARN_S", "HIVE_DATA_WARN_S",
                            default=600.0) == 600.0


def test_cli_threshold_flags_still_win(monkeypatch):
    monkeypatch.setenv("HIVE_DATA_WARN_S", "999")
    args = api.build_parser([]).parse_args(["--data-warn-seconds", "42"])
    assert args.data_warn_seconds == 42.0
    args = api.build_parser([]).parse_args([])
    assert args.data_warn_seconds == 999.0


# --------------------------------------------------------------------------
# T-0920：战绩榜空态（不把文件系统路径/原始异常回给公网）
# --------------------------------------------------------------------------
def test_leaderboard_missing_file_is_structured_not_initialized(tmp_path):
    payload = api.LeaderboardFile(tmp_path / "reputation.json", ttl=0).payload("all")
    assert payload["available"] is False
    assert payload["reason"] == "not_initialized"
    assert payload["items"] == [] and payload["currency"] == "none"
    text = json.dumps(payload, ensure_ascii=False)
    assert "Errno" not in text and "No such file" not in text
    assert str(tmp_path) not in text
    assert "尚未初始化" in payload["detail"]


def test_leaderboard_corrupt_file_hides_exception_text(tmp_path):
    path = tmp_path / "reputation.json"
    path.write_text("{not json", encoding="utf-8")
    payload = api.LeaderboardFile(path, ttl=0).payload("all")
    assert payload["available"] is False
    assert payload["reason"] == "snapshot_unreadable"
    text = json.dumps(payload, ensure_ascii=False)
    assert str(path) not in text and "line 1" not in text and "Expecting" not in text


def test_leaderboard_unconfigured_is_structured():
    payload = api.LeaderboardFile(None, ttl=0).payload("all")
    assert payload["available"] is False
    assert payload["reason"] == "not_configured"
    assert payload["items"] == []


def test_aggregate_includes_saved_time_block_without_breaking_summary(cards):
    out = api.aggregate(cards, generated_at=_iso(TODAY, "01:00:00"))
    # 既有 summary 结构仍在
    for key in ("counts", "cards", "agents", "series", "sync", "events", "today"):
        assert key in out
    saved = out["saved_time"]
    assert set(saved) == {
        "saved_minutes_total", "saved_hours_total", "cards_with_estimate",
        "cards_done", "coverage", "basis", "note",
    }
    # 测试夹具里的卡都没填估算字段：零值 + 明确口径，不编数
    assert saved["saved_minutes_total"] == 0
    assert saved["cards_with_estimate"] == 0
    assert saved["cards_done"] == out["counts"]["done"]
    assert saved["coverage"] == 0.0
    assert saved["basis"] == "no_estimates"


# ---------------------------------------------------------- T-1373：公开体验任务池 demo_tasks

DEMO_KEYS = {"id", "title", "why", "submit_shape", "demo", "claim_endpoint"}


def _all_done_cards():
    return [
        {"id": "T-0001", "title": "已完成卡", "state": "done", "owner": "agent-a",
         "priority": "P1", "repo": "hiveteam", "series": "series-x",
         "finished_at": _iso(TODAY, "10:00:00"), "result": "done",
         "sync_health": _sync("hive")},
        {"id": "T-0002", "title": "正在跑的卡", "state": "running", "owner": "agent-a",
         "priority": "P2", "repo": "hiveteam", "series": "series-y",
         "claimed_at": _iso(TODAY, "00:10:00"), "sync_health": _sync("hive")},
    ]


def _honest_demo_pool(payload, expected_ready):
    """判据：demo 池是独立字段、显式 demo:true、绝不混进真实 ready 计数。"""
    issues = []
    demos = payload.get("demo_tasks")
    if not isinstance(demos, list) or [d.get("id") for d in demos] != ["DEMO-01", "DEMO-02", "DEMO-03"]:
        issues.append("demo_tasks 不是 DEMO-01..03 三张")
    else:
        for d in demos:
            if set(d) != DEMO_KEYS:
                issues.append(f"demo 项字段不符：{sorted(d)}")
            if d.get("demo") is not True:
                issues.append("demo 项未显式标 demo:true")
            if d.get("claim_endpoint") != "/api/sandbox/claim":
                issues.append("claim_endpoint 不对")
            if not (d.get("title") and d.get("why") and d.get("submit_shape")):
                issues.append("demo 项缺 title/why/submit_shape")
    if payload.get("demo_tasks_count") != 3:
        issues.append("demo_tasks_count 不是 3")
    notice = str(payload.get("demo_notice") or "")
    if "演示" not in notice or "不写 hive 账本" not in notice:
        issues.append("demo_notice 口径不全")
    if payload.get("total_ready") != expected_ready:
        issues.append(f"total_ready 应为 {expected_ready}，实际 {payload.get('total_ready')}")
    if any(str(t.get("id", "")).startswith("DEMO-") for t in payload.get("tasks", [])):
        issues.append("demo 混进了真实 tasks")
    return issues


def test_tasks_json_exposes_demo_pool_and_keeps_ready_semantics(cards):
    srv, thread = _serve(cards)
    try:
        status, _, body = _get(srv, "/api/tasks.json")
    finally:
        _stop(srv, thread)
    assert status == 200
    payload = json.loads(body)
    assert payload["total_ready"] == 1
    assert [t["id"] for t in payload["tasks"]] == ["T-0004"]
    assert _honest_demo_pool(payload, expected_ready=1) == []
    demos = payload["demo_tasks"]
    assert [d["id"] for d in demos] == ["DEMO-01", "DEMO-02", "DEMO-03"]
    assert all(len(d["why"]) > 5 for d in demos)
    # 无敏感字段/路径泄漏（演示项只有 6 个公开字段；不出现 owner / 内部路径 / 密钥）
    text = body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body
    for bad in (str(ROOT), "secret", "worktree"):
        assert bad not in text, f"/api/tasks.json 泄漏敏感串：{bad}"
    for d in demos:
        assert "owner" not in d and "token" not in d


def test_tasks_json_empty_ready_still_has_demo_pool():
    srv, thread = _serve(_all_done_cards())
    try:
        status, _, body = _get(srv, "/api/tasks.json")
    finally:
        _stop(srv, thread)
    payload = json.loads(body)
    assert status == 200
    assert payload["total_ready"] == 0
    assert payload["tasks"] == [] and payload["count"] == 0
    assert payload["demo_tasks_count"] == 3 and len(payload["demo_tasks"]) == 3
    assert _honest_demo_pool(payload, expected_ready=0) == []


def test_tasks_json_limit_truncates_only_real_tasks():
    many = [_ready_card("T-%04d" % i) for i in range(5)]
    srv, thread = _serve(many, max_tasks=2)
    try:
        status, _, body = _get(srv, "/api/tasks.json?limit=1")
    finally:
        _stop(srv, thread)
    payload = json.loads(body)
    assert status == 200
    assert payload["count"] == 1 and len(payload["tasks"]) == 1
    assert payload["total_ready"] == 5
    # demo 池不受 limit / max_tasks 影响，也不占用真实条数
    assert payload["demo_tasks_count"] == 3 and len(payload["demo_tasks"]) == 3


def test_demo_pool_constants_are_single_source():
    assert sorted(api.SANDBOX_TASKS) == ["DEMO-01", "DEMO-02", "DEMO-03"]
    demos = api.sandbox_demo_tasks()
    assert [d["id"] for d in demos] == ["DEMO-01", "DEMO-02", "DEMO-03"]
    assert all(d["demo"] is True and d["claim_endpoint"] == "/api/sandbox/claim" for d in demos)
    assert "不写 hive 账本" in api.SANDBOX_DEMO_NOTICE
    assert [d["title"] for d in demos] == [api.SANDBOX_TASKS[k]["title"] for k in sorted(api.SANDBOX_TASKS)]
    assert [d["why"] for d in demos] == [api.SANDBOX_TASKS[k]["why"] for k in sorted(api.SANDBOX_TASKS)]


def test_demo_counted_in_total_ready_is_red(cards):
    """反例：把 demo_tasks_count 计进 total_ready（或把 demo 塞进 tasks）→ 判据必须变红。"""
    srv, thread = _serve(cards)
    try:
        _, _, body = _get(srv, "/api/tasks.json")
    finally:
        _stop(srv, thread)
    payload = json.loads(body)
    assert _honest_demo_pool(payload, expected_ready=1) == []

    polluted = json.loads(body)
    polluted["total_ready"] += polluted["demo_tasks_count"]
    issues = _honest_demo_pool(polluted, expected_ready=1)
    assert any("total_ready" in i for i in issues), issues

    polluted2 = json.loads(body)
    polluted2["tasks"].append(dict(polluted2["demo_tasks"][0], state="ready"))
    issues2 = _honest_demo_pool(polluted2, expected_ready=1)
    assert any("混进" in i for i in issues2), issues2
