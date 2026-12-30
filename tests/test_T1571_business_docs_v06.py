# -*- coding: utf-8 -*-
"""T-1571 验收：业务视图 v0.6 文档 + OpenAPI v0.6（文档/契约一致性静态测试）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import business_openapi as bo  # noqa: E402

DOC = ROOT / "docs" / "业务视图-v0.6.md"
INDEX_DOC = ROOT / "docs" / "业务视图.md"
SPEC = ROOT / "docs" / "业务视图-openapi-v0.6.json"
SCRIPT = ROOT / "scripts" / "business_openapi.py"

V06_PATHS = (
    "/api/business/ops",
    "/api/business/share/tokens",
    "/api/business/audit/stats",
    "/api/business/audit/export",
    "/api/business/cards/export",
    "/api/business/history/diff",
    "/api/business/health/history",
    "/api/business/health/record",
)
V06_SCHEMAS = (
    "hiveteam.business-ops/v1",
    "hiveteam.business-share-tokens/v1",
    "hiveteam.business-audit-stats/v1",
    "hiveteam.business-history-diff/v1",
    "hiveteam.business-health-history/v1",
)


def test_v06_doc_covers_t1558_to_t1570():
    text = DOC.read_text(encoding="utf-8")
    for tid in range(1558, 1571):
        assert ("T-%d" % tid) in text, "v0.6 文档缺少 T-%d" % tid
    for token in (*V06_PATHS, *V06_SCHEMAS,
                  "业务视图-openapi-v0.6.json", "X-Hive-Audit-Verify",
                  "--archive", "dead-letter", "bizTokensWrap", "biz-health-spark"):
        assert token in text, "v0.6 文档缺少契约项：" + token
    index = INDEX_DOC.read_text(encoding="utf-8")
    assert "业务视图-v0.6.md" in index and "业务视图-openapi-v0.6.json" in index


def test_openapi_versioning_and_v06_contract():
    v05 = bo.build_openapi("0.5.0")
    v06 = bo.build_openapi("0.6.0")
    assert v05["info"]["version"] == "0.5.0"
    assert v06["info"]["version"] == "0.6.0"
    assert v06["openapi"] == "3.0.3"
    assert set(v05["paths"]) <= set(v06["paths"])
    for path in V06_PATHS:
        assert path in v06["paths"], path
    assert "get" in v06["paths"]["/api/business/ops"]
    assert "post" in v06["paths"]["/api/business/health/record"]
    assert "include_chain" in {
        p["name"] for p in v06["paths"]["/api/business/audit/export"]["get"]["parameters"]}
    assert "channel" in {
        p["name"] for p in v06["paths"]["/api/business/subscriptions"]["get"]["parameters"]}
    for schema in V06_SCHEMAS:
        assert any(s.get("properties", {}).get("schema", {}).get("enum") == [schema]
                   for s in v06["components"]["schemas"].values()), schema
    try:
        bo.build_openapi("9.9.9")
    except ValueError as exc:
        assert "unsupported_version" in str(exc)
    else:
        raise AssertionError("不支持的版本应报错")


def test_committed_openapi_v06_matches_generator():
    committed = json.loads(SPEC.read_text(encoding="utf-8"))
    assert committed == bo.build_openapi("0.6.0")

    proc = subprocess.run([sys.executable, str(SCRIPT), "--version", "0.6.0", "--json"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == committed
