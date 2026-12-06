"""Phase 5 - 用例生成编排器。

流程：加载 endpoints.json -> 规则基线全量生成 -> （可选）LLM 逐接口增强
      -> 校验/去重 -> 统计 -> 写 artifacts/testcases.json。

容错策略：单个接口 LLM 失败只跳过并计数，不中断整体（企业级必备）。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from pydantic import ValidationError

from parser.models import Endpoint

from . import prompts, rules
from .config import LLMSettings
from .llm import LLMError, extract_json_array, make_client
from .models import (
    CaseCategory,
    CaseSource,
    ExpectedResult,
    RequestSpec,
    TestCase,
    TestCaseSet,
)

logger = logging.getLogger(__name__)

_CATEGORY_VALUES = {c.value for c in CaseCategory}


def load_endpoints(path: Path) -> tuple[list[Endpoint], dict[str, dict]]:
    """返回 (endpoints, service->schemas)。schemas 供造数据与 LLM 上下文使用。"""
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    endpoints: list[Endpoint] = []
    schemas_by_service: dict[str, dict] = {}
    for svc in data.get("services", []):
        schemas_by_service[svc.get("service", "")] = svc.get("schemas", {}) or {}
        endpoints.extend(Endpoint.model_validate(e) for e in svc.get("endpoints", []))
    return endpoints, schemas_by_service


def _load_req_points(path: Path) -> tuple[list[dict], dict[str, dict]]:
    """读 Phase 16 产物 requirements.json。

    返回 (需求测试点提示[最多 24 条], tp_id -> 追溯信息)。
    P0 全给 + P1 补充；只注入 api 域 TP——domain 字段优先（T2 产生时打标），
    旧产物无字段时回退标题关键词。doc_spec/data_layer 不注入：
    doc_spec 永远不可能被 API 用例追溯（死提示 8/24 实证），
    data_layer 在 61 接口全量下也无出口（只多救回 2 条）。
    """
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    index: dict[str, dict] = {}
    p0: list[dict] = []
    p1: list[dict] = []
    for tp in data.get("test_points", []):
        tid = tp.get("id")
        if not tid:
            continue
        index[tid] = {
            "tp_id": tid,
            "ac_id": tp.get("ac_id", ""),
            "module_id": tp.get("module_id", ""),
        }
        if (tp.get("domain") or _fallback_domain(str(tp.get("title", "")))) != "api":
            continue
        hint = {"id": tid, "kind": tp.get("kind", ""), "title": tp.get("title", "")}
        if tp.get("priority") == "P0":
            p0.append(hint)
        elif tp.get("priority") == "P1":
            p1.append(hint)
    # P0 全给 + P1 补充，上限 24 条：旧版只给 8 条 P0 是 trace 率 0.30 的主因
    # （模型可见需求面太窄）；24 条约 +1.5k token/接口，换追溯覆盖率，账算得过来
    return (p0 + p1)[:24], index


# 旧产物回退分类（与新产物的 domain 字段同口径，词表源自 testpoints._classify_domain）
# 2026-12-06 与 testpoints 同步扩表：章节/架构图 + 碰撞分析安全词（见 testpoints 注释）
_DOC_SPEC_MARKS = ("标题", "文档", "版本号", "迭代", "产品标识", "创建日期", "章节", "架构图",
                   "表格", "术语表", "图示", "判定失败", "判定不通过")
_DATA_LAYER_MARKS = ("让利金额", "支付行", "商品行", "落库", "写入", "同步至")


def _fallback_domain(title: str) -> str:
    if any(m in title for m in _DOC_SPEC_MARKS):
        return "doc_spec"
    if any(m in title for m in _DATA_LAYER_MARKS):
        return "data_layer"
    return "api"


def _case_from_ai(
    endpoint: Endpoint, idx: int, raw: dict, tp_index: dict[str, dict] | None = None
) -> TestCase:
    req = raw.get("request", {})
    exp = raw.get("expected", {})
    tp_id = str(raw.get("tp_id") or "").strip()
    trace = (tp_index or {}).get(tp_id)     # 只认已加载的测试点 id，编造的丢弃
    return TestCase(
        id=f"{endpoint.service}__{endpoint.operation_id or 'op'}__ai-{idx:02d}",
        service=endpoint.service,
        endpoint_key=endpoint.key,
        name=str(raw.get("name", "AI用例"))[:80],
        category=CaseCategory(raw.get("category", "positive")),
        description=raw.get("description"),
        request=RequestSpec(
            method=req.get("method", endpoint.method.value).upper(),
            path_template=req.get("path_template", endpoint.path),
            path_params=req.get("path_params", {}) or {},
            query_params=req.get("query_params", {}) or {},
            headers=req.get("headers", {}) or {},
            body=req.get("body"),
            auth=req.get("auth", "none" if endpoint.auth.value == "none" else "jwt"),
        ),
        expected=ExpectedResult(
            status_codes=[int(s) for s in (exp.get("status_codes") or [])],
            status_class=exp.get("status_class"),
            json_path_contains=exp.get("json_path_contains", []) or [],
        ),
        source=CaseSource.AI,
        tags=["ai"] + list(raw.get("tags", [])),
        req_trace=trace,
    )


def generate(
    endpoints_path: Path,
    out_path: Path,
    settings: LLMSettings | None = None,
    only_service: str | None = None,
    limit: int | None = None,
    requirements_path: Path | None = None,
) -> TestCaseSet:
    settings = settings or LLMSettings.from_env()
    endpoints, schemas_by_service = load_endpoints(endpoints_path)
    if only_service:
        endpoints = [e for e in endpoints if e.service == only_service]
    if limit:
        endpoints = endpoints[:limit]

    # 0) 可选：加载 Phase 16 需求测试点（用于提示 + 追溯）
    req_hints: list[dict] = []
    tp_index: dict[str, dict] = {}
    if requirements_path is not None and requirements_path.exists():
        req_hints, tp_index = _load_req_points(requirements_path)

    # 1) 规则基线（基于真实 schema 造数据）
    cases: list[TestCase] = []
    for ep in endpoints:
        cases.extend(rules.generate_rule_cases(ep, schemas_by_service.get(ep.service, {})))

    # 2) LLM 增强（mock/未配 Key 时自动跳过，纯基线可用）
    ai_stats = {"requested": 0, "ok": 0, "failed": 0, "cases": 0}
    client = make_client(settings) if settings.provider != "mock" else None
    if client is not None:
        for ep in endpoints:
            ai_stats["requested"] += 1
            try:
                reply = client.complete(
                    prompts.SYSTEM_PROMPT,
                    prompts.build_user_prompt(
                        ep, schemas_by_service.get(ep.service, {}), req_hints
                    ),
                )
                raw_cases = extract_json_array(reply.text)
                parsed: list[TestCase] = []
                for i, raw in enumerate(raw_cases, 1):
                    try:
                        if raw.get("category") not in _CATEGORY_VALUES:
                            raise ValueError(f"非法 category: {raw.get('category')}")
                        parsed.append(_case_from_ai(ep, i, raw, tp_index))
                    except (ValidationError, ValueError, TypeError, KeyError) as exc:
                        logger.warning("AI 用例校验失败，跳过: %s", exc)
                cases.extend(parsed)
                ai_stats["ok"] += 1
                ai_stats["cases"] += len(parsed)
            except (LLMError, json.JSONDecodeError) as exc:
                ai_stats["failed"] += 1
                logger.warning("LLM 生成失败 %s: %s", ep.key, exc)

    case_set = TestCaseSet(cases=cases).merged_dedupe()
    ai_cases_list = [c for c in case_set.cases if c.source == CaseSource.AI]
    filled = [c for c in ai_cases_list
              if c.description and (c.expected.status_codes or c.expected.status_class)]
    case_set.stats = {
        "endpoints": len(endpoints),
        "provider": settings.provider,
        "model": settings.model or "-",
        "mode": "prompt",
        "rule_cases": sum(1 for c in case_set.cases if c.source == CaseSource.RULE),
        "ai_cases": len(ai_cases_list),
        "ai_endpoints_ok": ai_stats["ok"],
        "ai_endpoints_failed": ai_stats["failed"],
        "filled_rate": (round(len(filled) / len(ai_cases_list), 3)
                        if ai_cases_list else 0.0),
        "by_category": _count_by_category(case_set.cases),
        "req_points": len(req_hints),                        # Phase 16 提示条数
        # QueryLog 思想（借鉴 WHartTest）：记录注入了哪些 hint id，
        # 离线可评测"哪些需求提示从未被追溯命中"（死提示），指导检索优化
        "hint_ids": [h.get("id") for h in req_hints],
        "trace_cases": sum(1 for c in case_set.cases if c.req_trace),
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(case_set.model_dump_json(indent=2), encoding="utf-8")
    return case_set


def _count_by_category(cases: list[TestCase]) -> dict[str, int]:
    out: dict[str, int] = {}
    for c in cases:
        out[c.category.value] = out.get(c.category.value, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))
