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


def flat_endpoints(endpoints: dict) -> list[dict]:
    """{"services": [{endpoints:[...]}]} 拍平为端点列表（预筛与注册共用）。"""
    return [ep for svc in endpoints.get("services", []) for ep in svc.get("endpoints", [])]


def _bigrams(text: str) -> set[str]:
    text = text.lower()
    return {text[i:i + 2] for i in range(len(text) - 1)} if len(text) > 1 else {text}


def prescreen_endpoints(text: str, eps: list[dict], top: int = 5) -> list[dict]:
    """按 TP 上下文与端点描述的字符二元组重叠做相关性预筛（语言无关，零依赖）。

    用途：把候选接口直接放进初始上下文，lookup_interfaces 降级为兜底补查——
    砍掉模型盲搜轮次（实弹 TC-001 曾盲搜 19 次）。词面检索的局限与
    search_examples 相同：宁可多给候选（top=5），不可漏掉真接口。
    """
    grams = _bigrams(text)
    scored = []
    for ep in eps:
        hay = (ep.get("path", "") + ep.get("tag", "") + ep.get("service", "")
               + str(ep.get("summary") or "")).lower()
        hits = sum(1 for g in _bigrams(hay) if g in grams)
        if hits:
            scored.append((hits, ep))
    scored.sort(key=lambda x: -x[0])
    return [_compact_ep(ep) for _, ep in scored[:top]]


def build_registry(product: dict, endpoints: dict, examples: list[dict],
                   skill_name: str = "") -> ToolRegistry:
    """把用例生成 Skill 的三个工具注册进注册表。

    endpoints/examples 注入闭包；submit 载荷暂存在 reg.state["submit_payload"]。
    """
    reg = ToolRegistry()
    eps: list[dict] = [
        ep for svc in endpoints.get("services", []) for ep in svc.get("endpoints", [])
    ]
    # 契约路径清单：runner 的 grounding 校验用（steps 引用路径必须 ⊆ 契约，禁编造）
    reg.state["interface_paths"] = {ep.get("path", "") for ep in eps if ep.get("path")}

    def h_lookup_interfaces(args: dict) -> str:
        kw = str(args.get("keyword", "")).strip().lower()
        if not kw:
            return "[ERROR] keyword 不能为空"
        hay = lambda ep: (ep.get("path", "") + ep.get("tag", "") + ep.get("service", "")
                          + str(ep.get("summary") or "")).lower()
        hits = [_compact_ep(ep) for ep in eps if kw in hay(ep)]
        if not hits:
            # 精确子串无命中：中文措辞差异（如"订单金额" vs summary"下单"）造成的假空，
            # 降级给 bigram 相关候选；仍无重叠则给全量精简契约目录，让模型始终有真实路径可接地。
            stop = ("停止更换关键词反复检索：请直接选用以下真实路径提交 submit_case；"
                    "确无可用接口时也须提交并在 notes 说明不可测原因。")
            related = prescreen_endpoints(args.get("keyword", ""), eps, top=_MAX_EP_SHOWN)
            if related:
                return (f"精确关键词「{args.get('keyword')}」没有匹配，以下为字形相关候选：\n"
                        + json.dumps(related, ensure_ascii=False) + "\n" + stop)
            catalog = "\n".join(f"{ep.get('method', '')} {ep.get('path', '')}"
                                f"（{ep.get('summary') or ep.get('tag', '')}）" for ep in eps)
            return (f"精确关键词「{args.get('keyword')}」没有匹配（共 {len(eps)} 个可查），"
                    "以下为完整真实契约目录：\n" + catalog + "\n" + stop)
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
            "required": ["keyword"], "additionalProperties": False},
        handler=h_lookup_interfaces,
        permission="read", skill=skill_name,
    ))
    reg.register(ToolSpec(
        name="search_examples",
        description="按关键词检索已有的完整 Gherkin 用例作为风格与粒度参照（词面重叠检索）。",
        parameters={"type": "object", "properties": {"keyword": {"type": "string"}},
                    "required": ["keyword"], "additionalProperties": False},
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
            "required": ["preconditions", "steps", "expected_results"],
            "additionalProperties": False},
        handler=h_submit_case,
        permission="terminal", skill=skill_name,
    ))
    return reg
