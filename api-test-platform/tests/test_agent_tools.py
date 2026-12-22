"""ToolRegistry / build_registry 单测：垃圾入参收敛、检索正确性、submit 暂存。"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.registry import ToolRegistry, ToolSpec
from agent.tools import build_registry, flat_endpoints, prescreen_endpoints


def _endpoints() -> dict:
    return {"services": [
        {"service": "cart-service", "endpoints": [
            {"service": "cart-service", "tag": "cart-controller", "method": "POST",
             "path": "/api/cart/items", "auth": "jwt", "summary": None,
             "request_body": {"schema_ref": "#/components/schemas/AddItemRequest"}},
            {"service": "cart-service", "tag": "cart-controller", "method": "GET",
             "path": "/api/cart", "auth": "jwt", "summary": None, "request_body": None},
        ]},
        {"service": "order-service", "endpoints": [
            {"service": "order-service", "tag": "order-controller", "method": "POST",
             "path": "/api/orders", "auth": "jwt", "summary": "下单",
             "request_body": None},
        ]},
    ]}


def _examples() -> list[dict]:
    return [{"title": "边界：购物车超 99 件",
             "gherkin": "Scenario: 购物车上限\n    Given 已登录\n    Then 拒绝"}]


def _reg() -> ToolRegistry:
    return build_registry({"rules": []}, _endpoints(), _examples(),
                          skill_name="testcase-generation")


# ---------- build_registry：检索正确性 ----------

def test_lookup_hits_by_path_and_service():
    text = _reg().dispatch("lookup_interfaces", json.dumps({"keyword": "cart"}))
    assert "/api/cart/items" in text and "AddItemRequest" in text


def test_lookup_hits_by_summary_chinese():
    text = _reg().dispatch("lookup_interfaces", json.dumps({"keyword": "下单"}))
    assert "/api/orders" in text


def test_lookup_no_hit_is_message_not_error():
    text = _reg().dispatch("lookup_interfaces", json.dumps({"keyword": "不存在的业务"}))
    assert "没有匹配" in text and "[ERROR]" not in text


def test_lookup_no_hit_carries_stop_searching_hint():
    # Phase 19 实弹教训：无命中原文本不阻止模型换词盲搜（7/8 卡满 max_turns）
    text = _reg().dispatch("lookup_interfaces", json.dumps({"keyword": "不存在的业务"}))
    assert "停止更换关键词" in text and "submit_case" in text


def test_lookup_miss_degrades_to_related_candidates():
    # Phase 20：「下单金额」精确无匹配但 bigram 重叠「下单」→ 给相关候选而非空手
    text = _reg().dispatch("lookup_interfaces", json.dumps({"keyword": "下单金额"}))
    assert "字形相关候选" in text and "/api/orders" in text
    assert "停止更换关键词" in text


def test_lookup_miss_degrades_to_full_contract_catalog():
    # 完全无重叠 → 给完整真实契约目录，杜绝模型无路径可引用而编造/卡死
    text = _reg().dispatch("lookup_interfaces", json.dumps({"keyword": "不存在的业务"}))
    assert "完整真实契约目录" in text and "/api/orders" in text and "/api/cart/items" in text


def test_lookup_empty_keyword_contained():
    assert _reg().dispatch("lookup_interfaces",
                           json.dumps({"keyword": ""})).startswith("[ERROR]")


def test_search_examples_hit():
    text = _reg().dispatch("search_examples", json.dumps({"keyword": "购物车"}))
    assert "参照[1]" in text and "购物车上限" in text


def test_search_examples_miss_is_message():
    assert "没有检索到" in _reg().dispatch("search_examples", json.dumps({"keyword": "无关词"}))


# ---------- submit_case 与垃圾入参收敛 ----------

def test_submit_case_echoes_and_stores_state():
    reg = _reg()
    payload = {"preconditions": "已登录", "steps": ["POST /api/cart/items"],
               "expected_results": "返回 200"}
    text = reg.dispatch("submit_case", json.dumps(payload, ensure_ascii=False))
    assert json.loads(text) == payload
    assert reg.state["submit_payload"] == payload


def test_invalid_json_args_contained():
    assert _reg().dispatch("lookup_interfaces", "{不是json").startswith("[ERROR]")


def test_unknown_tool_contained():
    assert "[ERROR] 未知工具" in _reg().dispatch("delete_database", "{}")


def test_non_object_args_contained():
    assert _reg().dispatch("lookup_interfaces", "[1,2]").startswith("[ERROR]")


def test_missing_required_contained():
    # 注册表层统一校验必填字段（原 ToolBox 没有这层）
    text = _reg().dispatch("lookup_interfaces", "{}")
    assert text.startswith("[ERROR] 参数校验失败: 缺少必填参数")


# ---------- ToolRegistry 基础机制 ----------

def test_schemas_openai_format():
    schemas = _reg().schemas()
    assert all(s["type"] == "function" and "parameters" in s["function"] for s in schemas)
    assert {s["function"]["name"] for s in schemas} == \
        {"lookup_interfaces", "search_examples", "submit_case"}


def test_duplicate_register_raises():
    reg = ToolRegistry()
    spec = ToolSpec(name="x", description="", parameters={},
                    handler=lambda a: "")
    reg.register(spec)
    with pytest.raises(ValueError):
        reg.register(spec)


def test_handler_exception_contained():
    def boom(args):
        raise RuntimeError("炸了")
    reg = ToolRegistry()
    reg.register(ToolSpec(name="boom", description="", parameters={},
                          handler=boom))
    assert reg.dispatch("boom", "{}").startswith("[ERROR] 工具执行失败")


def test_skill_attribution_recorded():
    reg = _reg()
    assert all(t.skill == "testcase-generation" for t in reg._tools.values())


# ---------- prescreen_endpoints：候选接口预筛 ----------

def test_prescreen_hits_relevant_endpoint():
    eps = flat_endpoints(_endpoints())
    got = prescreen_endpoints("下单时购物车金额结算", eps)
    assert got, "应至少命中一个端点"
    assert any(g["path"] == "/api/orders" for g in got)


def test_prescreen_top_limit():
    eps = flat_endpoints(_endpoints())
    got = prescreen_endpoints("购物车", eps, top=1)
    assert len(got) <= 1


def test_prescreen_no_hit_returns_empty():
    eps = flat_endpoints(_endpoints())
    assert prescreen_endpoints("完全无关的领域词汇表", eps) == []
