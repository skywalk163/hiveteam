"""T-0743 验收：公开 API 不返回真实内部机器账户名。

看板已对公众开放（`hiveteam.quye.com`），但 `/api/summary` 的
`cards[].owner` 与 `agents[].id` 曾明文返回 `workbuddy` / `fb98-dsh`
这类内部机器账户名。这里用一张黑名单（线上实测出现过的真实名）做回归：

  * `cards[].owner`、`agents[].id`、`events[].agent`、`/api/card/<tid>`
    的 owner / claim_agent / result_agent 都不能命中黑名单；
  * 代号形如 `agent-<hex>`，同一次部署内同一真实名映射稳定；
  * hive 内部语义不动：聚合不修改入参卡片，空 owner 仍是空串；
  * 落盘缓存 / SSE 推的也是脱敏后的快照（同一份 summary 对象）。

全部离线：不起真 hive、不依赖浏览器，Windows / Linux / FreeBSD 都能跑。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "dashboard_api.py"

sys.path.insert(0, str(ROOT / "scripts"))

import dashboard_api as api  # noqa: E402

TID = "2026-12-09T21:00:00+08:00"
TID_TODAY = "2026-12-09T22:30:00+08:00"

# 只用仓库里本来就出现过的通用内部名做固定黑名单；完整的真实名册不往公开仓里抄，
# 改成从 web/sample-summary.json 动态取（见 test_sample_snapshot_owners_are_masked）。
INTERNAL_NAMES = (
    "workbuddy",
    "fb98-dsh",
    "doubao-win",
)

MASK_RE = re.compile(r"^agent-[0-9a-f]{6,}$")


def _card(tid, state, owner, *, result_agent="", claim_agent=""):
    card = {
        "id": tid,
        "title": f"回归卡 {tid}",
        "state": state,
        "owner": owner,
        "priority": "P1",
        "repo": "hiveteam",
        "series": "hiveteam-redaction",
        "updated_at": TID,
        "finished_at": TID_TODAY if state == "done" else "",
    }
    if result_agent:
        card["result_agent"] = result_agent
    if claim_agent:
        card["claim_agent"] = claim_agent
    if state == "running":
        card["claimed_at"] = TID
    return card


@pytest.fixture()
def cards():
    """黑名单里的真实名 + 空 owner，覆盖外部端点所有投射面。"""
    return [
        _card("T-9001", "running", "workbuddy", claim_agent="workbuddy"),
        _card("T-9002", "done", "fb98-dsh", result_agent="fb98-dsh"),
        _card("T-9003", "submitted", "doubao-win"),
        _card("T-9004", "ready", ""),
        _card("T-9005", "done", "workbuddy-win11", result_agent="workbuddy-win11"),
    ]


def _summary(cards):
    return api.aggregate(cards, generated_at=TID_TODAY, max_events=60)


def _assert_no_internal(text, names=INTERNAL_NAMES):
    hit = [name for name in names if name in text]
    assert not hit, f"公开输出里仍有内部账户名：{hit}"


def test_cards_owner_is_masked(cards):
    out = _summary(cards)
    for view in out["cards"]:
        owner = view["owner"]
        assert owner == "" or MASK_RE.match(owner), f"{view['id']} owner={owner!r}"
        assert owner not in INTERNAL_NAMES


def test_agents_ids_are_masked_and_unique(cards):
    out = _summary(cards)
    ids = [row["id"] for row in out["agents"]]
    assert len(ids) == 4  # workbuddy / fb98-dsh / doubao-win / workbuddy-win11
    for agent_id in ids:
        assert MASK_RE.match(agent_id), agent_id
        assert agent_id not in INTERNAL_NAMES
    assert len(set(ids)) == len(ids), "不同真实名不能共用同一个代号"


def test_card_detail_fields_are_masked(cards):
    detail = api._card_detail(next(c for c in cards if c["id"] == "T-9001"))
    assert MASK_RE.match(detail["owner"])
    assert MASK_RE.match(detail["claim_agent"])
    # 未设置的字段不应被编造出代号
    assert detail.get("result_agent", "") in ("", None) or MASK_RE.match(detail["result_agent"])


def test_events_agent_is_masked(cards):
    out = _summary(cards)
    assert out["events"], "这张卡集应产生状态迁移事件"
    for event in out["events"]:
        assert event["agent"] == "" or MASK_RE.match(event["agent"]), event


def test_whole_summary_has_no_internal_name(cards):
    text = json.dumps(_summary(cards), ensure_ascii=False)
    _assert_no_internal(text)


def test_mask_is_stable_and_distinct(cards):
    once = _summary(cards)
    twice = _summary(cards)
    assert [c["owner"] for c in once["cards"]] == [c["owner"] for c in twice["cards"]]
    assert [a["id"] for a in once["agents"]] == [a["id"] for a in twice["agents"]]
    # 同一真实名在卡片与 agents[] 里必须是同一个代号
    by_real = {}
    for card in cards:
        if card["owner"]:
            by_real.setdefault(card["owner"], set()).add(
                next(v["owner"] for v in once["cards"] if v["id"] == card["id"])
            )
    assert all(len(v) == 1 for v in by_real.values())


def test_internal_card_objects_are_not_mutated(cards):
    before = [dict(c) for c in cards]
    _summary(cards)
    assert cards == before
    assert cards[0]["owner"] == "workbuddy"  # 内部仍是真实名


def test_empty_owner_stays_empty():
    assert api.mask_agent("") == ""
    assert api.mask_agent(None) == ""


SAMPLE = ROOT / "web" / "sample-summary.json"


def _sample_names():
    """从样例快照取一批真实内部名（不在本文件里抄名册，避免又泄一份）。"""
    if not SAMPLE.is_file():
        return []
    try:
        data = json.loads(SAMPLE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = set()
    if isinstance(data, dict):
        for card in data.get("cards") or []:
            if isinstance(card, dict) and card.get("owner"):
                names.add(str(card["owner"]).strip())
        for agent in data.get("agents") or []:
            if isinstance(agent, dict) and agent.get("id"):
                names.add(str(agent["id"]).strip())
    elif isinstance(data, list):
        for card in data:
            if isinstance(card, dict) and card.get("owner"):
                names.add(str(card["owner"]).strip())
    return sorted(n for n in names if n)


def test_sample_snapshot_owners_are_masked():
    """用仓库里现成的真实 owner 名单打一遍，公开输出不能命中任何一个。"""
    names = _sample_names()
    if not names:
        pytest.skip("sample-summary.json 里没有可用的真实名")
    cards = [_card(f"T-91{i:02d}", "running", name)
             for i, name in enumerate(names[:20])]
    text = json.dumps(_summary(cards), ensure_ascii=False)
    _assert_no_internal(text, names)
    assert not any(name in text for name in names)


def test_fixed_salt_is_stable_across_processes():
    """设了盐 → 重启后代号不变（演示环境固定截图时需要）。"""
    code = (
        "import sys, json;"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r});"
        "import dashboard_api as a;"
        "print(json.dumps([a.mask_agent(n) for n in ('workbuddy','fb98-dsh')]))"
    )
    env = dict(os.environ)
    env[api.ANON_SALT_ENV] = "regression-fixed-salt"
    runs = [subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env=env, timeout=60) for _ in range(2)]
    for run in runs:
        assert run.returncode == 0, run.stderr
    assert runs[0].stdout.strip() == runs[1].stdout.strip()
    codes = json.loads(runs[0].stdout)
    assert all(MASK_RE.match(c) for c in codes)


def test_different_salt_changes_codes():
    code = (
        "import sys, json;"
        f"sys.path.insert(0, {str(ROOT / 'scripts')!r});"
        "import dashboard_api as a;"
        "print(json.dumps(a.mask_agent('workbuddy')))"
    )
    outs = []
    for salt in ("salt-one", "salt-two"):
        env = dict(os.environ)
        env[api.ANON_SALT_ENV] = salt
        run = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             env=env, timeout=60)
        assert run.returncode == 0, run.stderr
        outs.append(json.loads(run.stdout))
    assert outs[0] != outs[1], "换盐后代号必须变，否则等于可反推的固定假名"


def test_stale_cache_without_marker_is_discarded(tmp_path, cards):
    """升级前的落盘缓存（owner 是真名）必须丢弃，不能冷启动先泄 60 秒。"""
    cache = tmp_path / "summary.json"
    legacy = {
        "saved_at": "2026-12-09T22:00:00+00:00",
        "fetched_at": time.time(),
        "summary": {"cards": [{"id": "T-9001", "owner": "workbuddy"}], "meta": {}},
    }
    cache.write_text(json.dumps(legacy), encoding="utf-8")
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=cache)
    assert dashboard.load_cache() is None


def test_cache_roundtrip_stays_masked(tmp_path, cards):
    cache = tmp_path / "summary.json"
    first = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=cache)
    first.refresh(force=True)
    _assert_no_internal(cache.read_text(encoding="utf-8"))

    second = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=cache)
    snap = second.load_cache()
    assert snap is not None and snap.from_cache is True
    _assert_no_internal(json.dumps(snap.payload(), ensure_ascii=False))


# ------------------------------------------------------------------ HTTP
def _get(server, path):
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        headers = dict(resp.getheaders())
        return resp.status, headers, body
    finally:
        conn.close()


@pytest.fixture()
def server(cards):
    dashboard = api.Dashboard(api.StaticStatus(cards), ttl=60.0)
    srv = api.make_server(dashboard, host="127.0.0.1", port=0,
                          allowed_origins=api.DEFAULT_ORIGINS,
                          stream_interval=0.1, first_wait=2.0)
    thread = threading.Thread(target=srv.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def test_summary_endpoint_leaks_nothing(server):
    status, _, body = _get(server, "/api/summary")
    assert status == 200
    text = body.decode("utf-8")
    _assert_no_internal(text)
    data = json.loads(text)
    assert all(c["owner"] == "" or MASK_RE.match(c["owner"]) for c in data["cards"])
    assert all(MASK_RE.match(a["id"]) for a in data["agents"])


def test_card_endpoint_leaks_nothing(server):
    status, _, body = _get(server, "/api/card/T-9001")
    assert status == 200
    text = body.decode("utf-8")
    _assert_no_internal(text)
    data = json.loads(text)
    assert MASK_RE.match(data["owner"])


def test_stream_first_frame_leaks_nothing(server):
    # 冷启动时 SSE 只发心跳（看板已知行为），先让后台取到首份快照。
    server.dashboard.refresh(force=True)
    conn = http.client.HTTPConnection(*server.server_address, timeout=5)
    try:
        conn.request("GET", "/api/stream")
        resp = conn.getresponse()
        assert resp.status == 200
        payload = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            line = resp.readline()
            if not line:
                break
            text = line.decode("utf-8").strip()
            if not text.startswith("data:"):
                continue
            frame = json.loads(text[len("data:"):].strip())
            if "summary" in frame:
                payload = frame
                break
        assert payload and "summary" in payload
        _assert_no_internal(json.dumps(payload, ensure_ascii=False))
    finally:
        conn.close()
