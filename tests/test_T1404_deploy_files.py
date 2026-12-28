# -*- coding: utf-8 -*-
"""T-1404 验收：部署对齐 —— deploy/incremental.sh 补齐看板运行时依赖 + 静态防漏。

纯静态解析（不执行 bash、不连接 ECS）：
  * 解析 scripts/dashboard_api.py（含传递依赖）的本地模块 import，断言全部在 FILES 且
    targets_for 有对应 $API_DIR/scripts/<x>.py 分支；
  * 断言 config/business-status-map.json（business_view 默认读取）与
    contracts/proposal.schema.json（proposal_intake 运行期读取）在 FILES 且落点正确；
  * 可选项白名单（如有）只允许懒加载模块且必须写明理由；
  * 既有 FILES 项不丢；无 targets_for 漏配；新目录能 mkdir -p；dry-run 默认不变。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
INCREMENTAL = ROOT / "deploy" / "incremental.sh"

# 可选项白名单：模块名 -> 理由（必须非空）。
# 当前全部本地依赖都是运行时必需，故为空；若将来把某个懒加载模块交给独立容器/既有发布路径，
# 在这里写明模块名与理由（且该模块必须是懒加载：import 在函数体内）。
OPTIONAL_ALLOWLIST: dict[str, str] = {}

EXISTING_FILES = (
    "scripts/dashboard_api.py",
    "scripts/agent_inbox.py",
    "scripts/agent_token.py",
    "scripts/agent_quota.py",
    "web/dashboard.html", "web/try.html", "web/proof.html",
    "web/report.html", "web/value.html", "web/agents.html",
    "web/build-info.json", "deploy/proposals.seed.json",
)

RUNTIME_DATA_FILES = {
    "config/business-status-map.json": "$API_DIR/config/business-status-map.json",
    "contracts/proposal.schema.json": "$API_DIR/contracts/proposal.schema.json",
}


def _sh_text() -> str:
    return INCREMENTAL.read_text(encoding="utf-8")


def _parse_files(text: str) -> list[str]:
    m = re.search(r"FILES=\((.*?)\)\s*\n", text, re.S)
    assert m, "deploy/incremental.sh 里找不到 FILES=(...)"
    body = m.group(1)
    tokens: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.split("#", 1)[0]
        tokens.extend(line.split())
    return tokens


def _parse_targets(text: str) -> dict[str, list[str]]:
    m = re.search(r"targets_for\(\)\s*\{(.*?)\n\}", text, re.S)
    assert m, "deploy/incremental.sh 里找不到 targets_for()"
    body = m.group(1)
    mapping: dict[str, list[str]] = {}
    for line in body.splitlines():
        lm = re.match(r"^\s*([A-Za-z0-9_./-]+)\)\s*(.+?)\s*;;", line)
        if not lm or lm.group(1) == "*":
            continue
        key = lm.group(1)
        rest = lm.group(2)
        printf_m = re.search(r"printf\s+'%s\\n'\s+(.+)$", rest)
        assert printf_m, f"targets_for 分支 {key} 没有按 printf 格式写落点：{line}"
        targets = re.findall(r'"([^"]+)"', printf_m.group(1))
        mapping[key] = targets
    return mapping


def _local_module_imports(src_path: Path, local_modules: set[str]):
    """返回 (top_level: set, lazy: set)：文件里 import 的本地模块（scripts/<x>.py 存在）。"""
    text = src_path.read_text(encoding="utf-8")
    top: set[str] = set()
    lazy: set[str] = set()
    # 用 AST 区分顶层 import 与函数体内（懒加载）import
    tree = ast.parse(text)
    top_level_nodes = set()
    for node in tree.body:
        for sub in ast.walk(node):
            top_level_nodes.add(sub)
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module.split(".")[0]]
        for name in names:
            if name in local_modules:
                if node in top_level_nodes:
                    top.add(name)
                else:
                    lazy.add(name)
    return top, lazy


def _closure_from_dashboard():
    local_modules = {p.stem for p in SCRIPTS.glob("*.py")}
    assert "dashboard_api" in local_modules
    required: dict[str, dict] = {}
    lazy_seen: set[str] = set()
    queue = ["dashboard_api"]
    while queue:
        cur = queue.pop()
        if cur in required:
            continue
        top, lazy = _local_module_imports(SCRIPTS / f"{cur}.py", local_modules)
        required[cur] = {"top": sorted(top), "lazy": sorted(lazy)}
        lazy_seen |= lazy
        for dep in sorted(top | lazy):
            if dep not in required:
                queue.append(dep)
    return required, lazy_seen


def test_required_local_modules_in_files_and_targets():
    text = _sh_text()
    files = _parse_files(text)
    targets = _parse_targets(text)
    required, _ = _closure_from_dashboard()
    required.pop("dashboard_api", None)  # 入口本身在既有 FILES 里
    assert required, "dashboard_api 应至少依赖一个本地模块"

    for mod in sorted(required):
        rel = f"scripts/{mod}.py"
        assert (SCRIPTS / f"{mod}.py").is_file(), f"解析出的本地模块不存在：{rel}"
        assert rel in files, f"{rel} 必须列入 FILES（dashboard_api 的本地依赖）"
        assert rel in targets, f"targets_for 缺少 {rel} 的落点分支"
        assert targets[rel] == [f"$API_DIR/scripts/{mod}.py"], targets[rel]

    # 明确点名的三个核心依赖
    for rel in ("scripts/public_projection.py", "scripts/business_view.py"):
        assert rel in files
    assert "scripts/business_view.py" in targets and "scripts/public_projection.py" in targets


def test_business_status_map_in_files_and_target():
    text = _sh_text()
    files = _parse_files(text)
    targets = _parse_targets(text)
    rel = "config/business-status-map.json"
    assert rel in files, "业务视图状态映射表必须随看板层发布"
    assert rel in targets, "targets_for 缺少 config/business-status-map.json 分支"
    assert targets[rel] == ["$API_DIR/config/business-status-map.json"]


def test_runtime_data_files_targets():
    text = _sh_text()
    files = _parse_files(text)
    targets = _parse_targets(text)
    for rel, want in RUNTIME_DATA_FILES.items():
        assert (ROOT / rel).is_file(), f"源码缺运行时数据文件：{rel}"
        assert rel in files, f"{rel} 必须在 FILES"
        assert rel in targets, f"targets_for 缺少 {rel} 分支"
        assert targets[rel] == [want], targets[rel]


def test_optional_allowlist_only_lazy_with_reason():
    text = _sh_text()
    files = _parse_files(text)
    required, lazy_seen = _closure_from_dashboard()
    required_mods = set(required) - {"dashboard_api"}

    # 1) 当前 allowlist 里每项都必须有非空理由 + 是懒加载模块
    for mod, reason in OPTIONAL_ALLOWLIST.items():
        assert isinstance(reason, str) and reason.strip(), f"{mod} 缺少可选项理由"
        assert mod in lazy_seen, f"{mod} 不是懒加载模块，不能列可选项"
        assert f"scripts/{mod}.py" not in files or mod not in required_mods

    # 2) 反向：已解析到的本地模块若不在 FILES，必须在 allowlist 且写明理由
    for mod in sorted(required_mods):
        rel = f"scripts/{mod}.py"
        if rel not in files:
            assert mod in OPTIONAL_ALLOWLIST and OPTIONAL_ALLOWLIST[mod].strip(), (
                f"{rel} 不在 FILES，也未在可选项白名单写明理由"
            )

    # 3) 脚本注释里若声明 OPTIONAL，必须带理由
    for line in text.splitlines():
        m = re.search(r"OPTIONAL[^：:]*[：:]\s*(.+)$", line)
        if m:
            assert m.group(1).strip(), f"可选项注释缺少理由：{line}"


def test_existing_files_preserved():
    files = _parse_files(_sh_text())
    for rel in EXISTING_FILES:
        assert rel in files, f"既有 FILES 项被删：{rel}"


def test_every_files_entry_has_target():
    text = _sh_text()
    files = _parse_files(text)
    targets = _parse_targets(text)
    for rel in files:
        assert rel in targets, f"FILES 里的 {rel} 在 targets_for 没有落点分支"


def test_new_directories_mkdir_p():
    text = _sh_text()
    # install_files / snapshot / do_rollback 都必须为新目录（如 config/ contracts/）先 mkdir -p
    for fn in ("install_files() {", "snapshot() {", "do_rollback() {"):
        start = text.index(fn)
        end = text.index("\n}", start)
        body = text[start:end]
        assert "mkdir -p" in body, f"{fn} 缺少 mkdir -p，新目录落盘会失败"
    install_body = text[text.index("install_files() {"):]
    install_body = install_body[:install_body.index("\n}")]
    assert 'mkdir -p "$(dirname "$dst")"' in install_body
    snap_body = text[text.index("snapshot() {"):]
    snap_body = snap_body[:snap_body.index("\n}")]
    assert 'mkdir -p "$dir/$(dirname "$dst")"' in snap_body or 'mkdir -p "$(dirname "$dir/$dst")"' in snap_body


def test_dry_run_default_and_apply_preserved():
    text = _sh_text()
    assert re.search(r"^\s*DRY_RUN=1\b", text, re.M), "dry-run 必须仍是默认"
    assert "--dry-run) DRY_RUN=1" in text
    assert "--apply) DRY_RUN=0" in text
    assert "main \"$@\"" in text


def test_sh_syntax_balanced_basic():
    """不执行 bash：只做括号/引号级别的粗检，避免改坏脚本结构。"""
    text = _sh_text()
    assert text.count("FILES=(") == 1
    assert text.count("targets_for() {") == 1
    # 新增分支行必须以 ;; 结尾
    start = text.index("targets_for() {")
    end = text.index("\n}", start)
    for line in text[start:end].splitlines():
        if re.match(r"^\s*[a-z_./-]+\.(py|json)\)", line):
            assert line.rstrip().endswith(";;"), f"targets_for 分支行格式不对：{line}"