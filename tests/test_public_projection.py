# -*- coding: utf-8 -*-
"""T-0755 验收：对外投影白名单 + 单一 projector + 脱敏断言。

判据（卡面）：
  * 未列入白名单的卡面字段不出现在公开 payload；
  * 注入 `/home/...`、`C:\\...`、`192.168.x`、机器名，公开 JSON 查不到；
  * 投影 fail closed：命中即抛 PublicLeakError，不静默替换；
  * schema 字段与 projector 的字段集一致（新增字段必须两处同时改）。
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import public_projection as pp  # noqa: E402
import dashboard_api  # noqa: E402


def _card(**extra):
    base = {
        "id": "T-0755",
        "task_ref": "ht_abcdefghijklmnopqrstuv",
        "title": "对外投影白名单",
        "state": "running",
        "owner": "doubao-win",
        "priority": "P0",
        "repo": "hiveteam",
        "series": "hiveteam-community-v2",
        "updated_at": "2026-12-10T23:00:00+08:00",
        "finished_at": "",
        "paths": ["scripts", "tests"],
        "needs": ["code", "verify"],
        "verify": ["python -m pytest -q tests/test_public_projection.py"],
        # 以下都是内部字段，不该外发
        "internal_note": "/home/skywalk/secret",
        "source_path": "tasks/hiveteam/T-0755.md",
        "worktree": "/home/skywalk/.hive/wt/T-0755",
        "agent": "scnet-win",
    }
    base.update(extra)
    return base


# --------------------------------------------------------------------------- #
# 白名单
# --------------------------------------------------------------------------- #
def test_unknown_fields_are_dropped():
    out = pp.project_card(_card())
    for leaked in ("internal_note", "source_path", "worktree", "agent"):
        assert leaked not in out
    assert out["id"] == "T-0755"
    assert out["owner"].startswith("agent-")


def test_detail_adds_only_declared_fields():
    out = pp.project_card(_card(), detail=True, mask=lambda v: "agent-x" if v else "")
    assert set(out) <= set(pp.PUBLIC_CARD_FIELDS + pp.PUBLIC_CARD_DETAIL_EXTRA)
    assert out["claim_agent"] == ""  # 空值也走 mask，保持空串
    assert "paths" in out and "verify" in out


def test_mask_is_applied_to_owner():
    out = pp.project_card(_card(), mask=lambda v: "<masked>")
    assert out["owner"] == "<masked>"


# --------------------------------------------------------------------------- #
# fail closed
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad", [
    "见 /home/skywalk/dswork/hive",
    "C:\\Users\\skywalk\\x",
    "relay 在 192.168.1.5:8443",
    "由 doubao-win 执行",
])
def test_leaks_raise(bad):
    with pytest.raises(pp.PublicLeakError):
        pp.project_card(_card(title=bad))


def test_assert_public_accepts_clean_payload():
    pp.assert_public({"a": 1, "b": ["x", "y"], "task_ref": "ht_abcdefghijklmnopqrstuv"})


def test_assert_public_flags_secret_key():
    with pytest.raises(pp.PublicLeakError):
        pp.assert_public({"private_key": "a" * 64})


# --------------------------------------------------------------------------- #
# 自由文本与证据
# --------------------------------------------------------------------------- #
def test_result_summary_is_sanitized():
    out = pp.project_card(_card(summary="失败于 /home/skywalk/x，主机 doubao-win"), detail=True)
    assert "/home/" not in out["result_summary"]
    assert "doubao-win" not in out["result_summary"]
    assert "[已脱敏]" in out["result_summary"]


def test_evidence_summary_folds_fields():
    card = _card(evidence={"commit": "a" * 40, "diffstat": {"files": 3},
                           "verify": [{"cmd": "pytest", "code": 0}]},
                 audit_verdict="pass", revert_count=0)
    out = pp.project_card(card, detail=True)
    ev = out["evidence_summary"]
    assert ev["commit"] == "a" * 40
    assert ev["files"] == 3
    assert ev["verify"] == [{"cmd": "pytest", "code": 0}]
    assert ev["audit"] == "pass"


# --------------------------------------------------------------------------- #
# dashboard 接线
# --------------------------------------------------------------------------- #
def test_dashboard_card_view_uses_projector():
    view = dashboard_api._card_view(_card())
    assert "internal_note" not in view
    assert view["owner"].startswith("agent-")


def test_dashboard_card_detail_drops_raw_summary():
    detail = dashboard_api._card_detail(_card(summary="路径 /home/skywalk/x"))
    assert "summary" not in detail
    assert "/home/" not in json.dumps(detail, ensure_ascii=False)


def test_aggregate_snapshot_has_no_internal_paths():
    summary = dashboard_api.aggregate([_card()], generated_at="2026-12-10T23:00:00+08:00",
                                      data_generated_at="2026-12-10T23:00:00+08:00")
    text = json.dumps(summary, ensure_ascii=False)
    for bad in ("/home/", "C:\\\\Users", "192.168.", "internal_note", "worktree"):
        assert bad not in text


# --------------------------------------------------------------------------- #
# schema 与代码同源
# --------------------------------------------------------------------------- #
def test_schema_matches_projector_fields():
    schema = json.loads((ROOT / "contracts" / "public-card.schema.json").read_text(encoding="utf-8"))
    assert set(schema["properties"]) == set(pp.PUBLIC_CARD_FIELDS + pp.PUBLIC_CARD_DETAIL_EXTRA)
    assert schema["additionalProperties"] is False
