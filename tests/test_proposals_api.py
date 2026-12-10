# -*- coding: utf-8 -*-
"""T-0759：提案 HTTP 接口验收（离线，起真服务打真请求）。

判据（卡面）：
  * 无签名 401；签名过期（created_at 偏差 > 300s）401；重放（同 event id）409
  * 提案里带 `/home/...` 或内网 IP → 公开响应里查不到
  * 限流触发 429，且带 `Retry-After`
  * 列表/详情走公开投影白名单，不泄漏内部机器名
"""

import base64
import hashlib
import http.client
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import dashboard_api as api  # noqa: E402
import proposals_api as papi  # noqa: E402
from comms import keys as comms_keys  # noqa: E402

SECRET = "7a" * 32
PUBKEY = comms_keys.pubkey_from_secret(SECRET)
BASE = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT),
                      capture_output=True, text=True).stdout.strip()


def proposal(**over):
    payload = {
        "title": "补一页提案接入说明",
        "goal": "把提案的六道闸门写成外部 agent 能照着做的一页",
        "repo_namespace": "skywalk163/hiveteam",
        "base_commit": BASE,
        "paths": ["docs"],
        "verify": ["bash scripts/p5_submission_check.sh"],
        "acceptance": ["文档里每条命令都能离线照抄", "闸门结果一眼可读", "不出现私钥与内网地址"],
        "difficulty": "low",
        "est_hours": 2,
        "reward_rep": 8,
        "deadline": "2026-12-31",
        "proposer": PUBKEY,
        "diff_lines": 80,
        "diff_files": 2,
    }
    payload.update(over)
    return payload


def sign(created_at=None, *, content="", tags=None, secret=SECRET, kind=27235):
    stamps = int(created_at if created_at is not None else time.time())
    tags = tags if tags is not None else [["u", "https://hiveteam.quye.com/api/proposals"],
                                          ["method", "POST"]]
    pubkey = comms_keys.pubkey_from_secret(secret)
    body = json.dumps([0, pubkey, stamps, kind, tags, content],
                      separators=(",", ":"), ensure_ascii=False)
    event = {"pubkey": pubkey, "created_at": stamps, "kind": kind, "tags": tags,
             "content": content, "id": hashlib.sha256(body.encode()).hexdigest()}
    event["sig"] = comms_keys.bip340_sign(secret, bytes.fromhex(event["id"]))
    return event


def auth_header(event):
    raw = json.dumps(event, separators=(",", ":"), ensure_ascii=False).encode()
    return "Nostr " + base64.b64encode(raw).decode()


@pytest.fixture()
def server(tmp_path):
    srv = api.make_server(
        api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None),
        host="127.0.0.1", port=0,
        proposals_file=str(tmp_path / "proposals.json"),
        proposals_repo=str(ROOT),
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def post(srv, body, headers=None):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
    payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
    conn.request("POST", "/api/proposals", body=payload,
                 headers=dict({"Content-Type": "application/json"}, **(headers or {})))
    resp = conn.getresponse()
    text = resp.read().decode("utf-8")
    conn.close()
    try:
        data = json.loads(text)
    except ValueError:
        data = {"raw": text}
    return resp.status, dict(resp.getheaders()), data


def get(srv, path):
    conn = http.client.HTTPConnection(*srv.server_address, timeout=10)
    conn.request("GET", path)
    resp = conn.getresponse()
    text = resp.read().decode("utf-8")
    conn.close()
    return resp.status, text


def test_post_without_signature_is_401(server):
    status, _, body = post(server, proposal())
    assert status == 401
    assert "Authorization" in body["error"]


def test_stale_signature_is_401(server):
    event = sign(created_at=time.time() - 1000)
    status, _, body = post(server, proposal(), {"Authorization": auth_header(event)})
    assert status == 401
    assert "偏差" in body["error"]


def test_replay_same_event_is_409(server):
    event = sign()
    head = {"Authorization": auth_header(event)}
    first, _, _ = post(server, proposal(), head)
    assert first == 200
    second, _, body = post(server, proposal(), head)
    assert second == 409
    assert "重放" in body["error"]


def test_proposer_must_match_signer(server):
    event = sign(secret="8b" * 32)
    status, _, body = post(server, proposal(), {"Authorization": auth_header(event)})
    assert status == 403
    assert "proposer" in body["error"]


def test_wrong_u_tag_is_401(server):
    event = sign(tags=[["u", "https://hiveteam.quye.com/api/other"], ["method", "POST"]])
    status, _, body = post(server, proposal(), {"Authorization": auth_header(event)})
    assert status == 401
    assert "u" in body["error"]


def test_accepted_then_list_and_detail(server):
    event = sign()
    status, _, body = post(server, proposal(), {"Authorization": auth_header(event)})
    assert status == 200, body
    assert body["state"] == "accepted"
    pid = body["proposal_id"]
    assert pid.startswith("P-")

    status, text = get(server, "/api/proposals")
    assert status == 200
    listed = json.loads(text)
    assert listed["count"] == 1 and listed["proposals"][0]["id"] == pid

    status, text = get(server, "/api/proposals/%s" % pid)
    assert status == 200
    assert json.loads(text)["state"] == "accepted"


def test_public_response_redacts_paths_and_private_ip(server):
    dirty = "参考 /home/skywalk/work 与 192.168.1.5 的做法"
    event = sign()
    status, _, body = post(server, proposal(goal=dirty, acceptance=[dirty]),
                           {"Authorization": auth_header(event)})
    assert status == 200, body
    pid = body["proposal_id"]
    _, text = get(server, "/api/proposals/%s" % pid)
    assert "/home/" not in text and "192.168" not in text and "skywalk/" not in text
    assert "已脱敏" in text
    # 仓库 namespace 本身是公开信息（skywalk163/hiveteam），不因含 owner 名被抹掉
    assert "skywalk163/hiveteam" in text


def test_unknown_proposal_is_404(server):
    status, text = get(server, "/api/proposals/P-9999")
    assert status == 404


def test_bad_state_filter_is_400(server):
    status, text = get(server, "/api/proposals?state=bogus")
    assert status == 400
    assert "state" in json.loads(text)["error"]


def test_rate_limit_per_pubkey_is_429_with_retry_after(server):
    statuses = []
    last = None
    for index in range(4):
        event = sign(content=str(index))  # 每条唯一 id，避开 409
        status, headers, body = post(server, proposal(), {"Authorization": auth_header(event)})
        statuses.append(status)
        last = (headers, body)
    assert statuses[:3] == [200, 200, 200]
    assert statuses[3] == 429
    assert "Retry-After" in last[0]
    assert last[1]["code"] == 429


def test_proposals_off_when_no_file():
    srv = api.make_server(api.Dashboard(api.StaticStatus([]), ttl=60.0, cache_file=None),
                          host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        status, text = get(srv, "/api/proposals")
        assert status == 503
        assert "proposals_off" in text
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_public_view_whitelist():
    row = {"id": "P-0001", "state": "accepted", "created_at": "2026-12-10T00:00:00Z",
           "proposal": proposal(), "verdict": {"reasons": [], "suggested": "hive task new"}}
    view = papi.public_view(row)
    assert set(view) <= set(papi.PUBLIC_FIELDS)
    assert "internal_id" not in view and "pubkey" not in view
