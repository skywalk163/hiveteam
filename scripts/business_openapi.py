#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-1502 / T-1571：业务视图只读接口 OpenAPI 3.0 契约导出（stdlib CLI）。

用法：
  python3 scripts/business_openapi.py [--version 0.5.0|0.6.0] [--out FILE] [--json]

行为：
  * 生成 OpenAPI 3.0.3 JSON（info.title=HiveTeam 业务视图 API，info.version 随
    --version，默认 0.5.0；0.6.0 覆盖 v0.6 全部新 GET 接口与健康台账白名单 POST）；
  * --json：标准输出打印整份 JSON；
  * --out FILE：落盘到指定文件；
  * 都不给：按版本落盘到 docs/业务视图-openapi-v0.5.json 或 v0.6.json；
  * 同一份生成逻辑被 dashboard_api 的 GET /api/business/openapi 复用，保证脚本与接口一致。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT_DIR / "docs" / "业务视图-openapi-v0.5.json"
OPENAPI_VERSION = "3.0.3"
SPEC_VERSION = "0.5.0"
SUPPORTED_VERSIONS = ("0.5.0", "0.6.0")


def _err(*codes: str) -> dict:
    responses = {}
    for code in codes:
        responses[code] = {
            "description": "错误响应（error 字段为稳定错误码）",
            "content": {"application/json": {
                "schema": {"type": "object", "properties": {
                    "error": {"type": "string"},
                }},
            }},
        }
    return responses


def _operation(operation_id: str, summary: str, params: list[dict],
               schema_name: str, errors: tuple[str, ...] = ()) -> dict:
    responses = {
        "200": {
            "description": "成功",
            "content": {"application/json": {
                "schema": {"$ref": f"#/components/schemas/{schema_name}"},
            }},
        },
    }
    responses.update(_err(*errors))
    return {
        "tags": ["business"],
        "operationId": operation_id,
        "summary": summary,
        "parameters": params,
        "responses": responses,
    }


def _q(name: str, required: bool = False, description: str = "",
       type_: str = "string") -> dict:
    return {
        "name": name,
        "in": "query",
        "required": bool(required),
        "description": description,
        "schema": {"type": type_},
    }


SERIES = _q("series", False, "业务组名（小写字母/数字/连字符，1-32 位）")
SERIES_REQ = _q("series", True, "业务组名（必填）")
TENANT = _q("tenant", False, "租户 id（可选；未知租户 404 tenant_not_found）")
SHARE = _q("share", False, "只读分享令牌（bs_ 前缀）")
LIMIT = _q("limit", False, "分页大小", "integer")
OFFSET = _q("offset", False, "分页偏移", "integer")


def _v06_paths() -> dict:
    """T-1571：v0.6 新增/扩展 GET 接口与健康台账白名单 POST。"""
    return {
        "/api/business/ops": {"get": _operation(
            "getBusinessOps", "运营总览（卡/完成/阻塞/demo/健康/审计/令牌/订阅）",
            [SERIES_REQ, TENANT], "BusinessOps", ("400", "403", "404"))},
        "/api/business/share/tokens": {"get": _operation(
            "getBusinessShareTokens", "分享令牌只读状态（jti 脱敏；share 禁止）",
            [SERIES_REQ, TENANT], "BusinessShareTokens", ("400", "403", "404"))},
        "/api/business/audit/stats": {"get": _operation(
            "getBusinessAuditStats", "审计访问统计（按 reason TopN；share 禁止）",
            [SERIES_REQ, _q("days", False, "窗口天数 1..365（默认 7）", "integer"), TENANT],
            "BusinessAuditStats", ("400", "403", "404"))},
        "/api/business/audit/export": {"get": _operation(
            "getBusinessAuditExport", "审计导出（json/csv/jsonl 链导出）",
            [SERIES, _q("format", False, "json | csv | jsonl"),
             _q("include_chain", False, "1/true 给每条补 prev_hash/entry_hash 并置 X-Hive-Audit-Verify"),
             _q("jti"), _q("ok"), _q("from"), _q("to"), LIMIT, OFFSET, TENANT],
            "BusinessAuditExport", ("400", "403", "404"))},
        "/api/business/cards/export": {"get": _operation(
            "getBusinessCardsExport", "业务卡片 CSV 导出（外部安全字段）",
            [SERIES_REQ, _q("format", False, "csv"), TENANT, SHARE],
            "BusinessCardsExport", ("400", "401", "403", "404"))},
        "/api/business/history/diff": {"get": _operation(
            "getBusinessHistoryDiff", "两期归档周报 diff（变化与新增完成卡号）",
            [SERIES_REQ, _q("from", True, "起始周 YYYY-Www"),
             _q("to", True, "结束周 YYYY-Www"), TENANT],
            "BusinessHistoryDiff", ("400", "403", "404"))},
        "/api/business/health/history": {"get": _operation(
            "getBusinessHealthHistory", "健康历史趋势（页面内联 SVG 数据源）",
            [SERIES_REQ, LIMIT, TENANT], "BusinessHealthHistory", ("400", "403", "404"))},
        "/api/business/health/record": {"post": _operation(
            "recordBusinessHealth", "健康台账 POST 白名单路由（唯一放行 /api/business 写路由）",
            [SERIES_REQ, TENANT], "BusinessHealthRecord", ("400", "403", "404"))},
        "/api/business/subscriptions": {"get": _operation(
            "listBusinessSubscriptions", "只读订阅清单（channel/week/q 筛选；目标脱敏；share 禁止）",
            [SERIES_REQ, _q("channel", False, "渠道精确筛选"),
             _q("week", False, "周次 YYYY-Www"),
             _q("q", False, "脱敏内容关键词"), TENANT],
            "BusinessSubscriptions", ("400", "403", "404"))},
    }


def _v06_schemas() -> dict:
    return {
        "BusinessOps": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-ops/v1"]},
            "series": {"type": "string"},
            "cards": {"type": "object"},
            "demo": {"type": "object"},
            "health": {"type": "object"},
            "audit": {"type": "object"},
            "share": {"type": "object"},
            "subscriptions": {"type": "object"},
        }},
        "BusinessShareTokens": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-share-tokens/v1"]},
            "series": {"type": "string"},
            "tokens": {"type": "array", "items": {"type": "object"}},
        }},
        "BusinessAuditStats": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-audit-stats/v1"]},
            "series": {"type": "string"}, "days": {"type": "integer"},
            "total": {"type": "integer"}, "ok": {"type": "integer"},
            "failed": {"type": "integer"}, "by_reason": {"type": "object"},
        }},
        "BusinessAuditExport": {"type": "object", "properties": {
            "schema": {"type": "string"}, "items": {"type": "array", "items": {"type": "object"}},
            "total": {"type": "integer"},
        }},
        "BusinessCardsExport": {"type": "string", "description": "text/csv; charset=utf-8"},
        "BusinessHistoryDiff": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-history-diff/v1"]},
            "series": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"},
            "delta": {"type": "object"}, "new_done_ids": {"type": "array", "items": {"type": "string"}},
        }},
        "BusinessHealthHistory": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-health-history/v1"]},
            "series": {"type": "string"}, "points": {"type": "array", "items": {"type": "object"}},
        }},
        "BusinessHealthRecord": {"type": "object", "properties": {
            "ok": {"type": "boolean"}, "record": {"type": "object"},
        }},
    }


def build_openapi(version: str = SPEC_VERSION) -> dict:
    """构建业务视图 OpenAPI 3.0 文档（纯函数；0.5.0 保持原状，0.6.0 含 v0.6 契约）。"""
    ver = str(version or SPEC_VERSION).strip()
    if ver not in SUPPORTED_VERSIONS:
        raise ValueError("unsupported_version: %s" % ver)
    paths = {
        "/api/business": {"get": _operation(
            "getBusinessView", "业务视图总览/单组三问（?overview=1 为组列表）",
            [SERIES, TENANT, SHARE, _q("overview", False, "1/true 返回组总览")],
            "BusinessView", ("400", "401", "403", "404"))},
        "/api/business/diff": {"get": _operation(
            "getBusinessDiff", "业务周对比",
            [SERIES, TENANT, SHARE], "BusinessDiff", ("400", "401", "403", "404"))},
        "/api/business/metrics": {"get": _operation(
            "getBusinessMetrics", "业务健康度指标",
            [SERIES, TENANT, SHARE], "BusinessMetrics", ("400", "401", "403", "404"))},
        "/api/business/audit": {"get": _operation(
            "getBusinessAudit", "内部只读分享访问审计（share 禁止）",
            [SERIES, _q("jti", False, "按 jti 过滤"),
             _q("ok", False, "true/false 过滤结果"),
             _q("from", False, "起始时间 ISO 日期/时间（含）"),
             _q("to", False, "结束时间 ISO 日期/时间（含）"),
             LIMIT, OFFSET, TENANT],
            "BusinessAuditView", ("400", "403", "404"))},
        "/api/business/report": {"get": _operation(
            "getBusinessReport", "业务周报导出（md/json）",
            [SERIES, _q("format", False, "md | json"), TENANT, SHARE],
            "BusinessReport", ("400", "401", "403", "404"))},
        "/api/business/history": {"get": _operation(
            "getBusinessHistory", "业务周报历史（列表或单周 markdown）",
            [SERIES, _q("week", False, "YYYY-Www 单周"), LIMIT, TENANT, SHARE],
            "BusinessHistory", ("400", "401", "403", "404"))},
        "/api/business/health": {"get": _operation(
            "getBusinessHealth", "业务健康检查（当前时点）",
            [SERIES, TENANT, SHARE], "BusinessHealth", ("400", "401", "403", "404"))},
        "/api/business/card": {"get": _operation(
            "getBusinessCard", "业务卡片详情（外部安全字段）",
            [SERIES_REQ, _q("id", True, "卡片编号 T-xxxx"), TENANT, SHARE],
            "BusinessCardDetail", ("400", "401", "403", "404"))},
        "/api/business/share/stats": {"get": _operation(
            "getBusinessShareStats", "分享访问统计（share 禁止）",
            [SERIES_REQ, TENANT], "BusinessShareStats", ("400", "403", "404"))},
        "/api/business/cards": {"get": _operation(
            "listBusinessCards", "业务卡片搜索/筛选/分页（外部安全字段）",
            [SERIES_REQ, _q("state", False, "外部状态标签过滤"),
             _q("q", False, "标题/业务结果关键词（大小写不敏感）"),
             LIMIT, OFFSET, TENANT, SHARE],
            "BusinessCards", ("400", "401", "403", "404"))},
        "/api/business/subscriptions": {"get": _operation(
            "listBusinessSubscriptions", "只读订阅清单（目标脱敏；share 禁止）",
            [SERIES_REQ, TENANT], "BusinessSubscriptions",
            ("400", "403", "404"))},
        "/api/business/openapi": {"get": _operation(
            "getBusinessOpenApi", "业务视图 OpenAPI 契约（share 禁止）",
            [], "OpenApiDocument", ("403",))},
    }
    schemas = {
        "BusinessView": {"type": "object", "properties": {
            "series": {"type": "string"}, "group": {"type": "string"},
            "groups": {"type": "array", "items": {"type": "object"}},
            "ready": {"type": "array", "items": {"type": "object"}},
            "blocked": {"type": "array", "items": {"type": "object"}},
            "validating": {"type": "object"},
            "out_of_scope": {"type": "array", "items": {"type": "string"}},
            "meta": {"type": "object"}, "freshness": {"type": "object"},
        }},
        "BusinessDiff": {"type": "object", "properties": {
            "schema": {"type": "string"}, "available": {"type": "boolean"},
            "reason": {"type": "string"},
        }},
        "BusinessMetrics": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-metrics/v1"]},
            "series": {"type": "string"},
            "cards_total": {"type": "integer", "nullable": True},
            "done": {"type": "integer"}, "blocked": {"type": "integer"},
            "demo_coverage": {"type": "number", "nullable": True},
            "avg_done_seconds": {"type": "number", "nullable": True},
            "stale_signed_days": {"type": "integer", "nullable": True},
        }},
        "BusinessAuditView": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-audit-view/v1"]},
            "items": {"type": "array", "items": {"type": "object"}},
            "total": {"type": "integer"}, "limit": {"type": "integer"},
            "offset": {"type": "integer"},
        }},
        "BusinessReport": {"type": "object", "properties": {
            "series": {"type": "string"}, "format": {"type": "string"},
        }},
        "BusinessHistory": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-history/v1"]},
            "series": {"type": "string"},
            "weeks": {"type": "array", "items": {"type": "object"}},
        }},
        "BusinessHealth": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-health/v1"]},
            "series": {"type": "string"},
            "status": {"type": "string", "enum": ["ok", "warn"]},
            "checks": {"type": "array", "items": {"type": "object"}},
        }},
        "BusinessCardDetail": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-card/v1"]},
            "series": {"type": "string"}, "card": {"type": "object"},
        }},
        "BusinessShareStats": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-share-stats/v1"]},
            "series": {"type": "string"}, "total": {"type": "integer"},
            "ok": {"type": "integer"}, "failed": {"type": "integer"},
        }},
        "BusinessCards": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-cards/v1"]},
            "series": {"type": "string"}, "total": {"type": "integer"},
            "limit": {"type": "integer"}, "offset": {"type": "integer"},
            "cards": {"type": "array", "items": {"type": "object"}},
        }},
        "BusinessSubscriptions": {"type": "object", "properties": {
            "schema": {"type": "string", "enum": ["hiveteam.business-subscriptions/v1"]},
            "series": {"type": "string"},
            "subscriptions": {"type": "array", "items": {"type": "object"}},
        }},
        "OpenApiDocument": {"type": "object", "properties": {
            "openapi": {"type": "string"}, "info": {"type": "object"},
            "paths": {"type": "object"}, "components": {"type": "object"},
        }},
    }
    if ver == "0.6.0":
        paths.update(_v06_paths())
        schemas.update(_v06_schemas())
        description = ("业务视图 v0.6 只读接口契约（分享令牌 bs_ 只读受限；审计/统计/订阅/OpenAPI "
                       "不对 share 开放；POST 仅健康台账白名单路由）")
    else:
        description = ("业务视图 v0.5 只读接口契约（分享令牌 bs_ 只读受限；"
                       "审计/统计/订阅/OpenAPI 不对 share 开放）")
    return {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": "HiveTeam 业务视图 API",
            "version": ver,
            "description": description,
        },
        "servers": [{"url": "/"}],
        "paths": paths,
        "components": {"schemas": schemas},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="导出业务视图只读接口 OpenAPI 契约")
    parser.add_argument("--version", default=SPEC_VERSION,
                        help="契约版本 0.5.0（默认）或 0.6.0")
    parser.add_argument("--out", default="",
                        help="落盘路径（默认 docs/业务视图-openapi-<版本>.json）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="标准输出打印 JSON")
    args = parser.parse_args(argv)
    doc = build_openapi(args.version)
    out = Path(args.out) if args.out else (
        ROOT_DIR / "docs" / ("业务视图-openapi-v%s.json" % doc["info"]["version"][:3]))
    if args.as_json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    if args.out or not args.as_json:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())