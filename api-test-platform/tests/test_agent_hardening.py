"""Phase 18 Agent Runtime/Tool 工程化单测：Schema 校验、双层权限、异常恢复、
多 Tool Call 协议、deadline、内容 hash 缓存、Session 断点恢复。零外部依赖、不花 token。
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.permissions import PermissionPolicy
from agent.preflight import cache_key, classify
from agent.registry import ToolRegistry, ToolSpec, validate_args
from agent.runner import run_case_agent
from agent.session import Session
from agent.skills import load_skill
from agent.tools import build_registry


def _tc(call_id, name, **args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def _reply(tool_calls=None, usage=(10, 5)):
    return {"role": "assistant", "content": "", "tool_calls": tool_calls or [],
            "_usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


class _FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    def chat(self, messages, tools=None):
        self.seen.append({"messages": list(messages), "tools": tools})
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


_TP = {"id": "TP-232", "kind": "exception", "priority": "P1",
       "title": "异常：重复提交订单", "expected_results": "只生成一笔订单"}
_VALID = {"preconditions": "购物车中已有商品且已登录",
          "steps": ["调用 POST /api/orders 提交", "再次提交"],
          "expected_results": "仅生成一笔订单"}


def _harness():
    eps = {"services": [{"service": "order-service", "endpoints": [
        {"service": "order-service", "tag": "order-controller", "method": "POST",
         "path": "/api/orders", "auth": "jwt", "summary": "下单", "request_body": None}]}]}
    return build_registry({}, eps, []), load_skill("testcase-generation")


def _run(client, **kw):
    reg, sk = _harness()
    kw.setdefault("sleep_fn", lambda _: None)
    return run_case_agent(_TP, "重复提交应只生成一笔", [], reg, client, sk, **kw)


# ---------- P0: 完整 Schema 校验 ----------

def test_schema_validates_type_enum_minitems_and_extra():
    schema = {"type": "object",
              "properties": {
                  "keyword": {"type": "string", "minLength": 2},
                  "mode": {"type": "string", "enum": ["a", "b"]},
                  "items": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                  "nested": {"type": "object", "properties": {
                      "n": {"type": "integer"}}, "additionalProperties": False},
              },
              "required": ["keyword"], "additionalProperties": False}
    assert validate_args({"keyword": "订单", "mode": "a",
                          "items": ["x"], "nested": {"n": 3}}, schema) is None
    assert "类型" in validate_args({"keyword": 12345}, schema)
    assert "长度不能小于" in validate_args({"keyword": "a"}, schema)
    assert "之一" in validate_args({"keyword": "订单", "mode": "c"}, schema)
    assert "至少需要" in validate_args({"keyword": "订单", "items": []}, schema)
    assert "items[0]" in validate_args({"keyword": "订单", "items": [1]}, schema)
    assert "额外参数" in validate_args({"keyword": "订单", "unknown": 1}, schema)
    assert "额外参数" in validate_args({"keyword": "订单", "nested": {"bad": 1}}, schema)
    assert "缺少必填" in validate_args({}, schema)


def test_registry_rejects_bad_typed_args_without_calling_handler():
    reg = _harness()[0]
    # fail-fast：额外参数先报，再单测类型错
    out = reg.dispatch("lookup_interfaces", json.dumps({"keyword": 12345, "unknown": "x"}))
    assert out.startswith("[ERROR] 参数校验失败") and "额外参数" in out
    out2 = reg.dispatch("lookup_interfaces", json.dumps({"keyword": 12345}))
    assert "类型" in out2


def test_registry_rejects_invalid_permission_level_at_register():
    reg = ToolRegistry()
    import pytest
    with pytest.raises(ValueError, match="权限等级非法"):
        reg.register(ToolSpec(name="bad", description="", parameters={},
                              handler=lambda a: "", permission="admin"))


# ---------- P0: 双层权限（模型可见性 + 权限等级） ----------

def test_schemas_pruned_by_skill_allowlist():
    reg, sk = _harness()
    reg.register(ToolSpec(name="dangerous_tool", description="", parameters={},
                          handler=lambda a: "boom", permission="write"))
    visible = [s["function"]["name"] for s in reg.schemas(allow=set(sk.tools))]
    assert "dangerous_tool" not in visible
    assert set(visible) == set(sk.tools)


def test_permission_level_enforced():
    p = PermissionPolicy(allow={"lookup_interfaces", "submit_case"},
                         allow_levels={"read"})
    assert p.check("lookup_interfaces", "read") is None
    assert "权限等级" in p.check("submit_case", "terminal")


def test_runner_does_not_expose_unauthorized_tools_to_model():
    reg, sk = _harness()
    reg.register(ToolSpec(name="secret_tool", description="", parameters={},
                          handler=lambda a: "boom", permission="write"))
    client = _FakeClient([_reply(tool_calls=[_tc("c1", "submit_case", **_VALID)])])
    result = _run(client, permission=PermissionPolicy(allow=set(sk.tools)))
    assert result["status"] == "filled"
    names = [s["function"]["name"] for s in client.seen[0]["tools"]]
    assert "secret_tool" not in names


# ---------- P0: LLM 异常恢复 + 结构化 Trace ----------

def test_llm_retryable_error_recovers_with_backoff():
    err = RuntimeError("429 rate limit exceeded")
    client = _FakeClient([err, err, _reply(tool_calls=[_tc("c1", "submit_case", **_VALID)])])
    waits = []
    result = _run(client, max_retries=2, sleep_fn=waits.append)
    assert result["status"] == "filled"
    assert waits == [0.5, 1.0]                       # 指数退避
    llm_events = [t for t in result["trace"] if t["tool"] == "(llm_call)"]
    assert len(llm_events) == 3
    assert [t["retry_count"] for t in llm_events] == [0, 1, 2]
    assert llm_events[0]["status"] == "error" and llm_events[-1]["status"] == "success"
    assert all("duration_ms" in t and "timestamp" in t for t in llm_events)


def test_llm_retry_exhausted_returns_error_status_not_crash():
    client = _FakeClient([RuntimeError("503 service unavailable")] * 3)
    result = _run(client, max_retries=2)
    assert result["status"] == "error" and "LLM 调用失败" in result["reason"]
    assert len([t for t in result["trace"] if t["tool"] == "(llm_call)"]) == 3


def test_llm_fatal_error_does_not_retry():
    client = _FakeClient([RuntimeError("401 invalid api key")] * 3)
    waits = []
    result = _run(client, max_retries=2, sleep_fn=waits.append)
    assert result["status"] == "error" and waits == []


def test_deadline_stops_run():
    client = _FakeClient([_reply(tool_calls=[_tc("c1", "lookup_interfaces", keyword="订单")])] * 5)
    calls = []
    result = _run(client, deadline_s=0.0, sleep_fn=calls.append,
                  max_retries=0)
    # 首轮即超 deadline（monotonic 已过 0.0），不调用 LLM
    assert result["status"] == "failed" and "deadline" in result["reason"]
    assert len(client.seen) == 0


# ---------- P0: 多 Tool Call 协议（全部配对 + terminal 唯一） ----------

def test_multi_tool_call_including_terminal_pairs_all_calls():
    # 用 Session 保留完整消息队列（含 assistant 与本轮追加的所有 tool 消息）
    s = Session(skill="testcase-generation", session_id="multi-tc")
    client = _FakeClient([_reply(tool_calls=[
        _tc("c1", "lookup_interfaces", keyword="订单"),
        _tc("c2", "submit_case", **_VALID),
        _tc("c3", "search_examples", keyword="订单"),
    ])])
    result = _run(client, session=s)
    assert result["status"] == "filled"
    assistant = [m for m in s.messages if m.get("role") == "assistant"][0]
    tool_ids = [m["tool_call_id"] for m in s.messages if m.get("role") == "tool"]
    assert set(tool_ids) == {t["id"] for t in assistant["tool_calls"]}
    assert len(tool_ids) == 3


def test_duplicate_terminal_in_same_batch_rejected():
    client = _FakeClient([_reply(tool_calls=[
        _tc("c1", "submit_case", **_VALID),
        _tc("c2", "submit_case", **_VALID),
    ])])
    result = _run(client)
    assert result["status"] == "filled"
    assert any("忽略重复提交" in t["result"] for t in result["trace"])


# ---------- P0: 接地校验（steps 必须引用契约内真实路径） ----------

def test_submit_without_interface_path_rejected():
    client = _FakeClient([
        _reply(tool_calls=[_tc("c1", "submit_case", preconditions="已登录",
                               steps=["调用渠道清单查询接口获取数据"],
                               expected_results="返回 200")]),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    result = _run(client)
    assert result["status"] == "filled"
    assert any("真实接口路径" in t["result"] for t in result["trace"])


def test_submit_with_unknown_path_rejected():
    bad = dict(_VALID, steps=["调用 POST /api/ghost 提交"])
    client = _FakeClient([
        _reply(tool_calls=[_tc("c1", "submit_case", **bad)]),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    result = _run(client)
    assert result["status"] == "filled"
    assert any("/api/ghost" in t["result"] for t in result["trace"])


# ---------- P1: preflight 缓存失效（内容 / 源版本） ----------

def test_preflight_cache_invalidates_on_content_or_version_change(tmp_path):
    tp1 = {"id": "TP-001", "kind": "positive", "title": "正向：用例清单"}
    tp2 = {"id": "TP-001", "kind": "positive", "title": "正向：下单接口返回201"}
    client = SimpleNamespace(complete=lambda sys_, user: SimpleNamespace(
        text='{"domain": "doc_spec", "reason": "改判"}'))
    path = tmp_path / "d.json"
    v1 = classify([tp1], client, path, source_version="v1")
    assert v1["TP-001"]["domain"] == "doc_spec"
    assert classify([tp1], client, path, source_version="v1") == v1   # 命中缓存
    v2 = classify([tp2], client, path, source_version="v1")            # 内容变了 -> 重判
    assert v2["TP-001"]["cache_key"] != v1["TP-001"]["cache_key"]
    v3 = classify([tp1], client, path, source_version="v2")            # 版本变了 -> 重判
    assert v3["TP-001"]["cache_key"] != v1["TP-001"]["cache_key"]
    assert cache_key(tp1, "v1") == cache_key(tp1, "v1")


# ---------- P1: Session 断点恢复状态机 ----------

def test_session_resumability_state_machine(tmp_path):
    s = Session(skill="testcase-generation", session_id="TC-001")
    assert not s.is_resumable()
    s.messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "u"}]
    assert s.is_resumable()
    path = tmp_path / "TC-001.json"
    s.save(path)
    assert Session.load(path).is_resumable()
    s.mark("filled", turns=2)
    s.save(path)
    loaded = Session.load(path)
    assert not loaded.is_resumable() and loaded.status == "filled" and loaded.meta["turns"] == 2


def test_runner_resumes_existing_session_messages():
    reg, sk = _harness()
    s = Session(skill=sk.name, session_id="TC-232")
    s.messages = [{"role": "system", "content": sk.instructions},
                  {"role": "user", "content": "已有上下文"}]
    client = _FakeClient([_reply(tool_calls=[_tc("c1", "submit_case", **_VALID)])])
    result = _run(client, session=s)
    assert result["status"] == "filled"
    assert s.messages[1]["content"] == "已有上下文"   # 续跑保留原消息，不重置
