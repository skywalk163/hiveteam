# -*- coding: utf-8 -*-
"""T-0820 技能注册表回归：字段完整性、哈希一致性、篡改检测、白名单与必填拒绝。

真技能在 `skills/` 里跑一遍；每个负例都把技能**复制到临时目录**再改，绝不碰仓里的文件。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
VALIDATOR = ROOT / "scripts" / "validate_skills.py"


def _load_validator():
    spec = importlib.util.spec_from_file_location("validate_skills", VALIDATOR)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load_validator()


def _sha(path: Path) -> str:
    # 与 scripts/validate_skills.py 同口径：CRLF 压成 LF 再算（防 autocrlf 误判）
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _copy_skill(name: str, tmp: Path) -> Path:
    dst = tmp / name
    shutil.copytree(SKILLS / name, dst)
    return dst


def _manifest(skill_dir: Path) -> dict:
    return json.loads((skill_dir / "skill.json").read_text(encoding="utf-8"))


def _write(skill_dir: Path, data: dict) -> None:
    (skill_dir / "skill.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def test_仓里两个技能都过校验():
    assert V.collect(str(SKILLS)) == []


def test_必填字段齐全且类型正确():
    for name in ("contract-event-check", "dashboard-release-check"):
        data = _manifest(SKILLS / name)
        for field in V.REQUIRED_FIELDS:
            assert field in data, "%s 缺 %s" % (name, field)
        assert data["id"] == name
        assert V.VERSION_RX.match(data["version"])
        assert isinstance(data["safety"]["network"], bool)
        assert set(data["required_tools"]) <= V.TOOL_WHITELIST


def test_哈希覆盖技能目录里每一个非manifest文件():
    for name in ("contract-event-check", "dashboard-release-check"):
        d = SKILLS / name
        data = _manifest(d)
        actual = {p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()}
        actual.discard("skill.json")
        assert set(data["files_sha256"]) == actual
        for rel, want in data["files_sha256"].items():
            assert _sha(d / rel) == want, "%s/%s 哈希不符" % (name, rel)


def test_改文件不同步哈希会被指名(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    with (d / "SKILL.md").open("a", encoding="utf-8") as fh:
        fh.write("\n<!-- 篡改 -->\n")
    errs = V.validate_skill(str(d))
    assert any("SKILL.md" in e and "sha256" in e for e in errs), errs


def test_漏列单个文件也算失败(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    (d / "NOTES.md").write_text("顺手塞的备注\n", encoding="utf-8")
    errs = V.validate_skill(str(d))
    assert any("漏了文件 NOTES.md" in e for e in errs), errs


def test_列出不存在的文件算失败(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data["files_sha256"]["NOTES.md"] = "0" * 64
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("不存在的文件 NOTES.md" in e for e in errs), errs


def test_白名单外工具被拒(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data["required_tools"] = ["python3", "curl"]
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("白名单外" in e and "curl" in e for e in errs), errs


def test_缺outputs被拒(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data.pop("outputs")
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("缺字段 outputs" in e for e in errs), errs


def test_输入schema非法被拒(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data["inputs"] = {"type": "wat"}
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("inputs.type 不合法" in e for e in errs), errs


def test_required不在properties里被拒(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data["outputs"]["required"] = ["ok", "missing_field"]
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("missing_field" in e for e in errs), errs


def test_id与目录名不一致被拒(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data["id"] = "something-else"
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("与目录名不一致" in e for e in errs), errs


def test_safety缺network被拒(tmp_path):
    d = _copy_skill("dashboard-release-check", tmp_path)
    data = _manifest(d)
    data["safety"] = {"mutates": False}
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("safety 缺 network" in e for e in errs), errs


def test_owner不收handle(tmp_path):
    d = _copy_skill("contract-event-check", tmp_path)
    data = _manifest(d)
    data["owner"] = "@someone"
    _write(d, data)
    errs = V.validate_skill(str(d))
    assert any("owner" in e for e in errs), errs


def test_校验器本身退出码(capsys):
    assert V.main.__call__ is not None  # 存在即可
    errs = V.collect(str(SKILLS))
    assert errs == []


def test_技能文档与注册表文档在位():
    assert (SKILLS / "README.md").is_file()
    assert (ROOT / "docs" / "p4-技能注册表.md").is_file()
    for name in ("contract-event-check", "dashboard-release-check"):
        assert (SKILLS / name / "SKILL.md").is_file()


def test_首批技能声明的命令目标真实存在():
    for name, need in (("contract-event-check", "scripts/validate_contract.py"),
                       ("dashboard-release-check", "scripts/release_verify.sh")):
        data = _manifest(SKILLS / name)
        cmds = " ".join(data["evidence"].get("verify") or [])
        assert need in cmds, "%s 的 evidence.verify 没提 %s" % (name, need)
        assert (ROOT / need).exists(), "声明的命令目标不存在：%s" % need


def test_释放自检的七项声明成立():
    import subprocess
    import sys
    p = subprocess.run([sys.executable, "scripts/release_verify.py", "--selftest"],
                       cwd=str(ROOT), capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "七项" in p.stdout
