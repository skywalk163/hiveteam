# -*- coding: utf-8 -*-
"""T-0754 验收：任务指针 task_ref + 映射表 + 证据包。

判据（卡面）：
  * 同一 (repo, tid) 永远同一指针；换 project 不变；
  * bridge 单独部署时的回退实现与 bridge/pointers.py 结果一致；
  * 映射表只增不改，重复 bind 保留首次 bound_at；
  * evidence 只搬真实字段，缺 head 不发；
  * 事件 schema 的 envelope 必填 task_ref。
"""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bridge"))

import pointers  # noqa: E402
import hive_buzz_bridge as bridge  # noqa: E402

REF_RE = re.compile(r"^ht_[a-z2-7]{22}$")


# --------------------------------------------------------------------------- #
# 指针算法
# --------------------------------------------------------------------------- #
def test_ref_format_and_stability():
    ref = pointers.task_ref_for("hiveteam", "T-0754")
    assert REF_RE.match(ref), ref
    assert len(ref) == 25
    assert ref == pointers.task_ref_for("hiveteam", "T-0754")
    assert pointers.is_task_ref(ref)


def test_ref_normalizes_case():
    assert pointers.task_ref_for("HIVETEAM", "t-0754") == pointers.task_ref_for("hiveteam", "T-0754")


def test_ref_depends_on_repo_and_tid():
    a = pointers.task_ref_for("hiveteam", "T-0754")
    b = pointers.task_ref_for("hiveteam", "T-0755")
    c = pointers.task_ref_for("other", "T-0754")
    assert len({a, b, c}) == 3


def test_ref_has_no_internal_id_shape():
    ref = pointers.task_ref_for("hiveteam", "T-0754")
    assert "T-0754" not in ref
    assert "0754" not in ref


def test_ref_rejects_empty():
    with pytest.raises(ValueError):
        pointers.task_ref_for("", "T-0754")
    with pytest.raises(ValueError):
        pointers.task_ref_for("hiveteam", "")


def test_bridge_fallback_matches_canonical():
    for repo, tid in [("hiveteam", "T-0754"), ("Light", "t-0001"), ("a-b_c", "T-9999")]:
        assert bridge._fallback_task_ref(repo, tid) == pointers.task_ref_for(repo, tid)


def test_envelope_refs_contains_pointer_and_internal_id():
    card = SimpleNamespace(repo="hiveteam", tid="T-0754")
    refs = bridge.envelope_refs(card)
    assert refs["task_ref"] == pointers.task_ref_for("hiveteam", "T-0754")
    assert refs["internal_id"] == "T-0754"


# --------------------------------------------------------------------------- #
# 映射表
# --------------------------------------------------------------------------- #
def test_pointer_book_bind_lookup_reverse(tmp_path):
    book = pointers.PointerBook(tmp_path / "pointers.json", hive_instance="vm-1")
    ref = pointers.task_ref_for("hiveteam", "T-0754")
    entry = book.bind(ref, tid="T-0754", project="hiveteam", base_commit="b" * 40, repo="hiveteam")
    assert entry["hive_instance"] == "vm-1"
    assert entry["base_commit"] == "b" * 40

    got = book.lookup(ref)
    assert got["tid"] == "T-0754"
    assert book.reverse(tid="T-0754", project="hiveteam") == ref
    assert book.reverse(tid="T-0754", project="other") is None
    assert book.lookup("ht_" + "a" * 22) is None


def test_pointer_book_first_bind_wins(tmp_path):
    book = pointers.PointerBook(tmp_path / "p.json")
    ref = pointers.task_ref_for("hiveteam", "T-0754")
    first = book.bind(ref, tid="T-0754", project="hiveteam", bound_at="2026-12-01T00:00:00Z")
    second = book.bind(ref, tid="T-0754", project="hiveteam",
                       base_commit="c" * 40, bound_at="2026-12-10T00:00:00Z")
    assert second["bound_at"] == first["bound_at"] == "2026-12-01T00:00:00Z"
    # 只补空字段，不覆盖身份
    assert second["base_commit"] == "c" * 40
    assert second["project"] == "hiveteam"


def test_pointer_book_rejects_bad_ref(tmp_path):
    book = pointers.PointerBook(tmp_path / "p.json")
    with pytest.raises(ValueError):
        book.bind("T-0754", tid="T-0754", project="hiveteam")


def test_pointer_file_is_valid_json_after_writes(tmp_path):
    path = tmp_path / "p.json"
    book = pointers.PointerBook(path)
    for tid in ("T-0001", "T-0002"):
        book.bind(pointers.task_ref_for("hiveteam", tid), tid=tid, project="hiveteam")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["pointers"]) == 2
    assert data["schema"] == 1


# --------------------------------------------------------------------------- #
# 证据包
# --------------------------------------------------------------------------- #
def test_evidence_from_result_builds_expected_fields():
    result = {
        "head": "a" * 40,
        "base": "b" * 40,
        "changed_files": ["bridge/pointers.py", "tests/test_task_ref.py"],
        "verify": [{"cmd": "python -m pytest -q bridge/tests", "code": 0,
                    "tail": ["2 passed", ""]}],
    }
    ev = pointers.evidence_from_result(result)
    assert ev["commit"] == "a" * 40
    assert ev["base"] == "b" * 40
    assert ev["diffstat"] == {"files": 2}
    assert ev["verify"][0]["code"] == 0
    assert ev["verify"][0]["log_hash"].startswith("sha256:")
    assert len(ev["verify"][0]["log_hash"]) == len("sha256:") + 64


def test_evidence_missing_head_is_none():
    assert pointers.evidence_from_result({"base": "b" * 40}) is None
    assert pointers.evidence_from_result(None) is None


def test_evidence_omits_absent_fields():
    ev = pointers.evidence_from_result({"head": "a" * 40})
    assert ev == {"commit": "a" * 40}


# --------------------------------------------------------------------------- #
# 契约
# --------------------------------------------------------------------------- #
def test_schema_requires_task_ref_and_evidence():
    schema = json.loads((ROOT / "contracts" / "events.schema.json").read_text(encoding="utf-8"))
    assert "task_ref" in schema["$defs"]["envelope"]["required"]
    assert "evidence" in schema["$defs"]["landedCard"]["required"]
    assert schema["$defs"]["envelope"]["properties"]["task_ref"]["pattern"] == "^ht_[a-z2-7]{22}$"
