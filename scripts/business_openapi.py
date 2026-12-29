#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""T-1502：业务视图只读接口 OpenAPI 3.0 契约导出（stdlib CLI）。

用法：
  python3 scripts/business_openapi.py [--out FILE] [--json]

行为：
  * 生成 OpenAPI 3.0.3 JSON（info.title=HiveTeam 业务视图 API，info.version=0.5.0，
    paths 覆盖 /api/business 及全部只读子接口）；
  * --json：标准输出打印整份 JSON；
  * --out FILE：落盘到指定文件；
  * 都不给：落盘到默认 docs/业务视图-openapi-v0.5.json；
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


def build_openapi() -> dict:
    """构建业务视图 v0.5 只读接口的 OpenAPI 3.0 文档（纯函数）。"""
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
    return {
        "openapi": OPENAPI_VERSION,
        "info": {
            "title": "HiveTeam 业务视图 API",
            "version": SPEC_VERSION,
            "description": "业务视图 v0.5 只读接口契约（分享令牌 bs_ 只读受限；审计/统计/订阅/OpenAPI 不对 share 开放）",
        },
        "servers": [{"url": "/"}],
        "paths": paths,
        "components": {"schemas": schemas},
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="导出业务视图 v0.5 只读接口 OpenAPI 契约")
    parser.add_argument("--out", default="", help="落盘路径（默认 docs/业务视图-openapi-v0.5.json）")
    parser.add_argument("--json", action="store_true", dest="as_json", help="标准输出打印 JSON")
    args = parser.parse_args(argv)
    doc = build_openapi()
    if args.as_json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    elif not args.as_json:
        DEFAULT_OUT.parent.mkdir(parents=True, exist_ok=True)
        DEFAULT_OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                                encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())