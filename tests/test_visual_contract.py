"""T-0810 看板可用性回归的静态契约测试（不启浏览器）。

分工：
  * 本文件保证「回归工程本身」没走样：五状态三视口齐全、基线清单与截图对得上、
    更新基线必须显式开关、页面关键结构与无障碍样式没被删；
  * 真正的渲染断言在 tests/visual/check_dashboard.mjs，由 scripts/visual_check.sh 跑。

为什么不在 pytest 里起 Chromium：pytest 是每张卡都要跑的，加浏览器依赖会让
「没装 Playwright 的机器」整条 verify 变红。浏览器用例单独一条命令，缺浏览器记 SKIP。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
VISUAL = ROOT / "tests" / "visual"
HARNESS = VISUAL / "check_dashboard.mjs"
BASELINE = VISUAL / "baseline"
MANIFEST = BASELINE / "manifest.json"
SHELL = ROOT / "scripts" / "visual_check.sh"
PAGE = ROOT / "web" / "dashboard.html"

STATES = ["normal", "stale", "cold503", "empty", "offline"]
VIEWPORTS = {"1440x900": (1440, 900), "768x1024": (768, 1024), "390x844": (390, 844)}


def jpeg_size(data: bytes) -> tuple[int, int]:
    """读 JPEG 的 SOF 段拿宽高，用来校验「截图确实按声明的视口拍的」。"""
    assert data[:2] == b"\xff\xd8", "不是 JPEG"
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        length = struct.unpack(">H", data[i + 2 : i + 4])[0]
        if 0xC0 <= marker <= 0xC3:
            height, width = struct.unpack(">HH", data[i + 5 : i + 9])
            return width, height
        i += 2 + length
    raise AssertionError("JPEG 里找不到 SOF 段")


def test_harness_and_shell_exist():
    assert HARNESS.is_file(), "缺 tests/visual/check_dashboard.mjs"
    assert SHELL.is_file(), "缺 scripts/visual_check.sh"
    assert os.access(SHELL, os.X_OK), "visual_check.sh 要有可执行位"


def test_five_states_and_three_viewports_declared():
    src = HARNESS.read_text(encoding="utf-8")
    states = re.search(r"const STATES = \[([^\]]+)\]", src)
    assert states, "check_dashboard.mjs 里找不到 STATES"
    assert [s.strip().strip('"') for s in states.group(1).split(",")] == STATES

    for name, (width, height) in VIEWPORTS.items():
        assert f'name: "{name}", width: {width}, height: {height}' in src, f"视口没按 {name} 声明"


def test_harness_stubs_every_api_the_page_needs():
    src = HARNESS.read_text(encoding="utf-8")
    for endpoint in ["/api/summary", "/api/metrics", "/api/stream", "/api/card/"]:
        assert endpoint in src, f"没有为 {endpoint} 准备桩；静态站没有后端，缺桩会假红"


def test_baseline_update_requires_explicit_flag():
    shell = SHELL.read_text(encoding="utf-8")
    assert re.search(r"^UPDATE=0$", shell, re.M), "shell 默认必须是「只比对」"
    assert re.search(r"--update-baseline\)\s*UPDATE=1", shell), "--update-baseline 才允许打开写入"

    src = HARNESS.read_text(encoding="utf-8")
    # 写基线只能发生在 if (args.update) 里面
    writes = [m.start() for m in re.finditer(r"writeFileSync\(baselinePath", src)]
    assert writes, "找不到写基线的代码"
    for pos in writes:
        before = src[:pos]
        assert before.rfind("if (args.update)") > before.rfind("for (const viewport"), "写基线必须在显式开关内"


def test_page_keeps_the_structure_we_assert_on():
    html = PAGE.read_text(encoding="utf-8")
    for needle in [
        'id="opsBar"',
        'id="cardDetail"',
        'id="detailClose"',
        ":focus-visible",
        "prefers-reduced-motion",
        'name="hiveteam-build"',
        'data-count="ready"',
        'data-count="done"',
    ]:
        assert needle in html, f"页面缺少 {needle}"
    # 构建戳只断言存在，不断言具体 sha（T-0807 会改它）
    assert not re.search(r'name="hiveteam-build" content="[0-9a-f]{7,40}/', PAGE.read_text(encoding="utf-8"))
    # 冷启动 / 降级文案不许把开发者命令甩给使用者
    assert "python3 -m http.server" not in html


def test_detail_dialog_has_the_three_required_fields():
    html = PAGE.read_text(encoding="utf-8")
    for label in ["状态", "负责人", "证据位置"]:
        assert label in html, f"详情浮层缺「{label}」字段"


@pytest.mark.skipif(not MANIFEST.is_file(), reason="没有基线（需在有浏览器的机器上 --update-baseline）")
def test_manifest_lists_every_shot():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["states"] == STATES
    assert manifest["viewports"] == list(VIEWPORTS)
    files = {Path(shot["file"]).name for shot in manifest["shots"]}
    expected = {f"{state}-{viewport}.jpg" for state in STATES for viewport in VIEWPORTS}
    assert files == expected, f"基线清单与预期不一致：{sorted(files ^ expected)}"
    assert len(manifest["shots"]) == 15


@pytest.mark.skipif(not MANIFEST.is_file(), reason="没有基线")
def test_baseline_files_match_declared_viewports_and_stay_small():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    total = 0
    for shot in manifest["shots"]:
        path = VISUAL / shot["file"]
        assert path.is_file(), f"清单里的 {shot['file']} 不存在"
        data = path.read_bytes()
        total += len(data)
        width, _height = jpeg_size(data)
        expect_width = VIEWPORTS[shot["viewport"]][0]
        assert width == expect_width, f"{path.name} 宽度 {width}，应为 {expect_width}"
        assert len(data) < 400 * 1024, f"{path.name} 单张 {len(data) // 1024}KB，超过 400KB 上限"
    assert total < 6 * 1024 * 1024, f"基线目录共 {total // 1024}KB，超过 6MB 上限"


@pytest.mark.skipif(not MANIFEST.is_file(), reason="没有基线")
def test_manifest_records_no_absolute_paths():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    for shot in manifest["shots"]:
        assert not Path(shot["file"]).is_absolute(), "清单里不许出现本机绝对路径"
        assert shot["file"].startswith("baseline/"), "清单路径要相对 baseline/"


node = shutil.which("node")


@pytest.mark.skipif(node is None, reason="没有 node")
def test_selftest_passes_on_the_real_page():
    proc = subprocess.run(
        [node, str(HARNESS), "--selftest"], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "selftest OK" in proc.stdout


@pytest.mark.skipif(node is None, reason="没有 node")
@pytest.mark.parametrize(
    "needle, message",
    [
        (":focus-visible", "看不见"),
        ("prefers-reduced-motion", "减弱动效"),
        ('name="hiveteam-build"', "构建戳"),
        ('id="detailClose"', "detailClose"),
    ],
)
def test_selftest_goes_red_when_page_loses_a_guard(tmp_path, needle, message):
    """故意删掉一处保障 → selftest 必须红并点名，而不是静默通过。"""
    html = PAGE.read_text(encoding="utf-8")
    assert needle in html
    broken = tmp_path / "dashboard.html"
    broken.write_text(html.replace(needle, "x"), encoding="utf-8")
    proc = subprocess.run(
        [node, str(HARNESS), "--selftest"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "VISUAL_PAGE": str(broken)},
    )
    assert proc.returncode != 0, f"删掉 {needle} 之后 selftest 还在绿"
    assert message in (proc.stdout + proc.stderr)