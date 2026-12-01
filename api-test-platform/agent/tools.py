"""Agent 工具层：schema 定义（给 LLM 看）+ build_registry（真实实现，注册进注册表）。

设计约束（延续 ToolBox 时代的纪律，机制换成 ToolRegistry）：
  - 工具返回的是给 LLM 读的紧凑文本（token 是钱），不是原始 JSON 全量；
  - 垃圾入参（非法 JSON / 未知工具 / 字段缺失）一律收敛为 [ERROR] 文本喂回模型，
    绝不炸循环——收敛逻辑在 ToolRegistry.dispatch 统一实现；
  - submit_case 是唯一结束通道（permission=terminal），runner 特判，
    handler 只做载荷暂存与回显。
"""
from __future__ import annotations

import json

from .registry import ToolRegistry, ToolSpec

_MAX_EP_SHOWN = 5          # lookup_interfaces 最多返回条数
_MAX_EXAMPLES = 2          # search_examples 最多返回条数
_EXAMPLE_CUT = 500         # 参照用例文本截断


def _compact_ep(ep: dict) -> dict:
    body = ep.get("request_body") or {}
    return {
        "service": ep.get("service", ""),
        "method": ep.get("method", ""),
        "path": ep.get("path", ""),
        "auth": ep.get("auth", ""),
        "request_schema": (body.get("schema_ref") or "").replace("#/components/schemas/", ""),
    }


def build_registry(product: dict, endpoints: dict, examples: list[dict],
                   skill_name: str = "") -> ToolRegistry:
    """把用例生成 Skill 的三个工具注册进注册表。

    endpoints/examples 注入闭包；submit 载荷暂存在 reg.state["submit_payload"]。
    """
    reg = ToolRegistry()
    eps: list[dict] = [
        ep for svc in endpoints.get("services", []) for ep in svc.get("endpoints", [])
    ]

    def h_lookup_interfaces(args: dict) -> str:
        kw = str(args.get("keyword", "")).strip().lower()
        if not kw:
            return "[ERROR] keyword 不能为空"
        hits = [
            _compact_ep(ep) for ep in eps
            if kw in (ep.get("path", "") + ep.get("tag", "") + ep.get("service", "")
                      + str(ep.get("summary") or "")).lower()
        ]
        if not hits:
            return f"接口库中没有匹配「{args.get('keyword')}」的接口（共 {len(eps)} 个可查）。"
        shown = hits[:_MAX_EP_SHOWN]
        more = (f"\n（共 {len(hits)} 个命中，仅显示前 {len(shown)} 个）"
                if len(hits) > len(shown) else "")
        return json.dumps(shown, ensure_ascii=False) + more

    def h_search_examples(args: dict) -> str:
        kw = str(args.get("keyword", "")).strip().lower()
        if not kw:
            return "[ERROR] keyword 不能为空"
        scored = [
            ex for ex in examples
            if kw in (ex.get("title", "") + ex.get("gherkin", "")).lower()
        ]
        if not scored:
            return "没有检索到风格参照用例，请按标准 Gherkin 自行组织。"
        texts = [
            f"参照[{i + 1}] {ex.get('title', '')}\n{ex.get('gherkin', '')[:_EXAMPLE_CUT]}"
            for i, ex in enumerate(scored[:_MAX_EXAMPLES])
        ]
        return "\n\n".join(texts)

    def h_submit_case(args: dict) -> str:
        reg.state["submit_payload"] = args
        return json.dumps(args, ensure_ascii=False)

    reg.register(ToolSpec(
        name="lookup_interfaces",
        description="按业务关键词检索平台已登记的真实接口契约（匹配路径/标签/服务名），"
                    "返回 method/path/auth/请求体结构。写测试步骤前必须先查，禁止编造接口路径。",
        parameters={"type": "object", "properties": {
            "keyword": {"type": "string",
                        "description": "业务关键词，如 购物车/cart、订单/order"}},
            "required": ["keyword"]},
        handler=h_lookup_interfaces,
        permission="read", skill=skill_name,
    ))
    reg.register(ToolSpec(
        name="search_examples",
        description="按关键词检索已有的完整 Gherkin 用例作为风格与粒度参照（词面重叠检索）。",
        parameters={"type": "object", "properties": {"keyword": {"type": "string"}},
                    "required": ["keyword"]},
        handler=h_search_examples,
        permission="read", skill=skill_name,
    ))
    reg.register(ToolSpec(
        name="submit_case",
        description="提交最终测试步骤。唯一结束方式：preconditions 数据/状态准备；"
                    "steps 1~10 条真实操作（引用查到的接口）；expected_results 单一可断言结果。",
        parameters={"type": "object", "properties": {
            "preconditions": {"type": "string"},
            "steps": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "expected_results": {"type": "string"},
            "notes": {"type": "string", "description": "一句话设计依据"}},
            "required": ["preconditions", "steps", "expected_results"]},
        handler=h_submit_case,
        permission="terminal", skill=skill_name,
    ))
    return reg
