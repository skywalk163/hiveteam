#!/usr/bin/env python3
"""D1–D3 契约负例测试：把 fixtures/ + 校验器复制到临时树，逐个改坏一处，
验证 validate_contract.py 必须报错（rc≠0）。干净副本作为基线对照。

既可 pytest 运行：
    python3 -m pytest scripts/test_d1d3_negative.py -q
也可独立运行（rc=0 全过 / rc=1 有失败）：
    python3 scripts/test_d1d3_negative.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VC_SCRIPT = os.path.join(REPO_ROOT, "scripts", "validate_contract.py")
DOC_SOURCE = os.path.join(REPO_ROOT, "docs", "事件映射契约.md")
DEBATE_DOC_SOURCE = os.path.join(REPO_ROOT, "docs", "辩论机制.md")

# ── 临时树搭建 ─────────────────────────────────────────────────────────────

def _make_tree(tmp: str) -> str:
    """把校验器、schema/fixture、契约文档复制到 tmp 下的 repo/ 子树。"""
    tree = os.path.join(tmp, "repo")
    os.makedirs(os.path.join(tree, "scripts"))
    os.makedirs(os.path.join(tree, "docs"))
    shutil.copytree(os.path.join(REPO_ROOT, "contracts"),
                    os.path.join(tree, "contracts"))
    shutil.copy(VC_SCRIPT, os.path.join(tree, "scripts", "validate_contract.py"))
    shutil.copy(DOC_SOURCE, os.path.join(tree, "docs", "事件映射契约.md"))
    shutil.copy(DEBATE_DOC_SOURCE, os.path.join(tree, "docs", "辩论机制.md"))
    return tree


def _load_event(tree: str, fixture: str) -> dict:
    path = os.path.join(tree, "contracts", "fixtures", fixture)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _dump_event(tree: str, fixture: str, event: dict) -> None:
    path = os.path.join(tree, "contracts", "fixtures", fixture)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(event, fh, ensure_ascii=False, indent=2)


def _run_vc(tree: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, os.path.join(tree, "scripts", "validate_contract.py")],
        capture_output=True, text=True, timeout=60,
    )

# ── 单条破坏 ───────────────────────────────────────────────────────────────

def _break_idem(tree: str) -> None:
    """改坏 idem：tid 与 revision 不再匹配。"""
    ev = _load_event(tree, "card.created.json")
    c = json.loads(ev["content"])
    c["idem"] = "T-9999:card.created:9"
    ev["content"] = json.dumps(c, ensure_ascii=False, separators=(",", ":"))
    _dump_event(tree, "card.created.json", ev)


def _break_kind(tree: str) -> None:
    """把 kind 换成白名单外的 43006（job 系列，relay 拒写）。"""
    ev = _load_event(tree, "card.created.json")
    ev["kind"] = 43006
    _dump_event(tree, "card.created.json", ev)


def _break_approved_checks(tree: str) -> None:
    """清空 card.approved 的 checks 数组（schema 要求 minItems=1）。"""
    ev = _load_event(tree, "card.approved.json")
    c = json.loads(ev["content"])
    c["card"]["checks"] = []
    ev["content"] = json.dumps(c, ensure_ascii=False, separators=(",", ":"))
    _dump_event(tree, "card.approved.json", ev)


def _break_duplicate_created_at(tree: str) -> None:
    """改 duplicate fixture 的 created_at，使同 idem 两行 created_at 不一致。

    校验器要求同一 idem 的重复投递 id/created_at 完全一致；created_at 是
    Unix 时间戳（int），平移 1 小时（3600s）即可打破。
    """
    ev = _load_event(tree, "card.claimed.duplicate.json")
    assert isinstance(ev["created_at"], int), "created_at 应为 Unix 时间戳 int"
    ev["created_at"] = ev["created_at"] + 3600
    _dump_event(tree, "card.claimed.duplicate.json", ev)


def _break_doc_reference(tree: str) -> None:
    """从契约文档里删掉 "NIP-29 Direct" 引用，触发文档检查失败。"""
    path = os.path.join(tree, "docs", "事件映射契约.md")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    text = text.replace("NIP-29 Direct", "Direct NIP-29 (renamed)")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


# ── pytest 用例 ─────────────────────────────────────────────────────────────

class _TreeFixture:
    """pytest fixture 替代：每个测试用新的临时树。"""

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="d1d3-neg.")
        return _make_tree(self._tmp.name)

    def __exit__(self, *a):
        self._tmp.cleanup()


def test_clean_baseline():
    with _TreeFixture() as tree:
        r = _run_vc(tree)
        assert r.returncode == 0, f"干净副本应通过，实际 rc={r.returncode}\n{r.stdout[-300:]}"


def test_break_idem():
    with _TreeFixture() as tree:
        _break_idem(tree)
        r = _run_vc(tree)
        assert r.returncode != 0, "改坏 idem 后校验器应报错，实际 rc=0（橡皮图章）"


def test_break_kind_whitelist():
    with _TreeFixture() as tree:
        _break_kind(tree)
        r = _run_vc(tree)
        assert r.returncode != 0, "换白名单外 kind 后校验器应报错，实际 rc=0"


def test_break_approved_checks_empty():
    with _TreeFixture() as tree:
        _break_approved_checks(tree)
        r = _run_vc(tree)
        assert r.returncode != 0, "清空 approved checks 后校验器应报错，实际 rc=0"


def test_break_duplicate_created_at():
    with _TreeFixture() as tree:
        _break_duplicate_created_at(tree)
        r = _run_vc(tree)
        assert r.returncode != 0, "重复样本 created_at 漂移后校验器应报错，实际 rc=0"


def test_break_doc_nip29_reference():
    with _TreeFixture() as tree:
        _break_doc_reference(tree)
        r = _run_vc(tree)
        assert r.returncode != 0, "删文档 NIP-29 引用后校验器应报错，实际 rc=0"

# ── 独立运行入口 ─────────────────────────────────────────────────────────────

def _run_standalone() -> int:
    cases = [
        ("clean_baseline",              lambda t: None),
        ("break_idem",                  _break_idem),
        ("break_kind_whitelist",        _break_kind),
        ("break_approved_checks_empty", _break_approved_checks),
        ("break_duplicate_created_at",  _break_duplicate_created_at),
        ("break_doc_nip29_reference",   _break_doc_reference),
    ]
    passed = failed = 0
    for name, mutate in cases:
        with _TreeFixture() as tree:
            mutate(tree)
            r = _run_vc(tree)
        expect_fail = name != "clean_baseline"
        ok_rc = (r.returncode != 0) if expect_fail else (r.returncode == 0)
        tag = "PASS" if ok_rc else "FAIL"
        if ok_rc:
            passed += 1
        else:
            failed += 1
        expect = "rc≠0" if expect_fail else "rc=0"
        print(f"  [{tag}] {name:<32s} rc={r.returncode}  (期望 {expect})")
        if not ok_rc:
            print(f"        stdout tail: {r.stdout[-200:]}")
    print(f"负例测试：{passed} 过 / {failed} 败 / 共 {len(cases)} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_run_standalone())
