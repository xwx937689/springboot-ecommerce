"""Agent harness 循环单测：用脚本化 FakeClient 走完所有分支——不花一分钱 token。

覆盖：正常闭环 / 纯文本 nudge / submit 被打回重写 / 轮次耗尽 failed / usage 审计 /
权限拒绝 / 上下文折叠 / Session 集成。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.permissions import PermissionPolicy
from agent.runner import run_case_agent, build_user_context
from agent.session import Session
from agent.skills import load_skill
from agent.tools import build_registry


def _tc(call_id: str, name: str, **args) -> dict:
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def _reply(content="", tool_calls=None, usage=(10, 5)) -> dict:
    return {"role": "assistant", "content": content, "tool_calls": tool_calls or [],
            "_usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


class FakeClient:
    """脚本化客户端：按序弹出预设回复，记录收到的消息队列供断言。"""

    def __init__(self, replies: list[dict]):
        self.replies = list(replies)
        self.calls = 0
        self.seen: list[list[dict]] = []

    def chat(self, messages: list[dict], tools=None) -> dict:
        self.calls += 1
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0)


_TP = {"id": "TP-232", "kind": "exception", "priority": "P1",
       "title": "异常：重复提交订单", "expected_results": "只生成一笔订单"}

_VALID = {"preconditions": "购物车中已有商品且已登录",
          "steps": ["调用 POST /api/cart/items 加入商品", "连续两次调用 POST /api/orders 提交"],
          "expected_results": "仅生成一笔订单", "notes": "防重提交校验"}


def _harness() -> tuple:
    eps = {"services": [
        {"service": "order-service", "endpoints": [
            {"service": "order-service", "tag": "order-controller", "method": "POST",
             "path": "/api/orders", "auth": "jwt", "summary": "下单", "request_body": None}]},
        {"service": "cart-service", "endpoints": [
            {"service": "cart-service", "tag": "cart-controller", "method": "POST",
             "path": "/api/cart/items", "auth": "jwt", "summary": "加购", "request_body": None}]},
    ]}
    return build_registry({}, eps, []), load_skill("testcase-generation")


def _run(client, max_turns=6, permission=None, session=None):
    reg, sk = _harness()
    return run_case_agent(_TP, "重复提交应只生成一笔", ["订单不能重复提交"],
                          reg, client, sk, permission=permission,
                          session=session, max_turns=max_turns)


# ---------- 正常闭环 ----------

def test_happy_path_lookup_then_submit():
    client = FakeClient([
        _reply(tool_calls=[_tc("c1", "lookup_interfaces", keyword="订单")]),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    result = _run(client)
    assert result["status"] == "filled"
    assert result["steps"] == _VALID["steps"]
    assert result["turns"] == 2
    assert [t["tool"] for t in result["trace"]
            if t["tool"] != "(llm_call)"] == ["lookup_interfaces", "submit_case"]
    assert any(t["tool"] == "(llm_call)" and t["status"] == "success"
               for t in result["trace"])      # 结构化 LLM 调用观测事件
    assert result["usage"] == {"prompt_tokens": 20, "completion_tokens": 10}
    assert any(m.get("role") == "tool" for batch in client.seen for m in batch)


# ---------- 纯文本回复 -> nudge ----------

def test_plain_text_gets_nudged_then_submit():
    client = FakeClient([
        _reply(content="我觉得可以提交了"),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    result = _run(client)
    assert result["status"] == "filled"
    assert any(m.get("role") == "user" and "唯一的结束方式" in m.get("content", "")
               for batch in client.seen for m in batch)


def test_plain_text_reply_has_no_empty_tool_calls_key():
    # 协议回归（实弹抓到）：assistant 消息带空 tool_calls 数组会被网关 400 拒绝——
    # 纯文本轮次的 assistant 消息必须不含 tool_calls 键，而不是空数组
    client = FakeClient([
        _reply(content="我觉得可以提交了"),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    _run(client)
    for batch in client.seen:
        for m in batch:
            if m.get("role") == "assistant":
                assert "tool_calls" not in m or m["tool_calls"]


# ---------- submit 不合法 -> 打回重写 ----------

def test_invalid_submit_rejected_then_retry():
    invalid = dict(_VALID, steps=[])
    client = FakeClient([
        _reply(tool_calls=[_tc("c1", "submit_case", **invalid)]),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    result = _run(client)
    assert result["status"] == "filled"
    assert any(m.get("role") == "tool" and "[REJECTED]" in m.get("content", "")
               for batch in client.seen for m in batch)
    # Schema 校验(minItems=1)与 validator 均透传精确诊断，不能吞成"载荷不是合法 JSON"
    assert any("steps" in t["result"] and "1" in t["result"] for t in result["trace"])


# ---------- 轮次耗尽 -> failed（宁可失败，不可编造） ----------

def test_max_turns_exhausted_fails():
    stalling = _reply(tool_calls=[_tc("c1", "lookup_interfaces", keyword="订单")])
    client = FakeClient([stalling] * 3)
    result = _run(client, max_turns=3)
    assert result["status"] == "failed"
    assert "max_turns" in result["reason"]
    assert client.calls == 3


# ---------- 上下文组装 ----------

def test_build_user_context_contains_tp_and_rules():
    text = build_user_context(_TP, "重复提交应只生成一笔", ["订单不能重复提交"])
    assert "TP-232" in text and "重复提交应只生成一笔" in text and "订单不能重复提交" in text


def test_build_user_context_empty_ac_fallback():
    assert "（无，依据关联规则）" in build_user_context(_TP, "", [])


def test_build_user_context_embeds_prescreened_candidates():
    candidates = [{"service": "order-service", "method": "POST", "path": "/api/orders",
                   "auth": "jwt", "request_schema": "OrderCreate"}]
    text = build_user_context(_TP, "", [], candidates)
    assert "候选接口契约" in text and "POST /api/orders" in text
    assert "lookup_interfaces 补查" in text    # 检索工具降级为兜底的口径进上下文


def test_build_user_context_no_candidates_keeps_legacy_shape():
    text = build_user_context(_TP, "", [], None)
    assert "候选接口契约" not in text


# ---------- 权限拒绝：未授权调用不执行，[DENIED] 留痕 ----------

def test_permission_denied_tool_not_executed():
    stall = _reply(tool_calls=[_tc("c9", "lookup_interfaces", keyword="订单")])
    client = FakeClient([
        _reply(tool_calls=[_tc("c1", "lookup_interfaces", keyword="订单")]),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
        stall, stall, stall, stall,               # 打回后剩余轮次继续挣扎，直至耗尽
    ])
    result = _run(client, permission=PermissionPolicy(allow={"lookup_interfaces"}))
    assert result["status"] == "failed"                  # terminal 被拒 → 走不到结束
    assert any(t["result"].startswith("[DENIED]") and t["tool"] == "submit_case"
               for t in result["trace"])
    assert any(m.get("role") == "tool" and "[DENIED]" in m.get("content", "")
               for batch in client.seen for m in batch)   # 拒绝原因喂回了模型


# ---------- 上下文折叠：历史 tool 结果被替换，配对关系保留 ----------

def test_compaction_folds_old_tool_results():
    stalling = _reply(tool_calls=[_tc("c1", "lookup_interfaces", keyword="订单")])
    client = FakeClient([stalling] * 25)
    result = _run(client, max_turns=25)
    assert result["status"] == "failed"
    # 后期请求里出现了折叠占位（_CTX_TRIGGER=40：每轮 +2 条消息，约 20 轮后触发）
    assert any(any(m.get("role") == "tool" and "[compacted]" in m.get("content", "")
                   for m in batch) for batch in client.seen[-5:])
    # 折叠不打折审计：工具 trace 依然全量 25 条（另有 25 条 llm_call 观测事件）
    assert len([t for t in result["trace"] if t["tool"] != "(llm_call)"]) == 25


# ---------- Session 集成：消息/trace/usage 挂在会话上，可落盘恢复 ----------

def test_session_records_and_persists(tmp_path):
    client = FakeClient([
        _reply(tool_calls=[_tc("c1", "lookup_interfaces", keyword="订单")]),
        _reply(tool_calls=[_tc("c2", "submit_case", **_VALID)]),
    ])
    reg, sk = _harness()
    sess = Session(skill=sk.name, session_id="TC-001-20261201-000000")
    result = run_case_agent(_TP, "重复提交应只生成一笔", ["订单不能重复提交"],
                            reg, client, sk, session=sess)
    assert result["session_id"] == "TC-001-20261201-000000"
    assert sess.usage["prompt_tokens"] == 20             # usage 挂在会话上累计
    assert sess.trace and sess.messages                  # 审计与消息都在会话里
    path = tmp_path / "s.json"
    sess.save(path)
    reloaded = Session.load(path)
    assert reloaded.trace == sess.trace and reloaded.messages == sess.messages


def test_session_resume_continues_loop(tmp_path):
    # 恢复：预置一个只含 system 的消息队列 -> 循环不再重复注入 system+任务上下文
    sess = Session(skill="testcase-generation", session_id="resume-1")
    sess.messages = [{"role": "system", "content": "已有系统提示"}]
    client = FakeClient([
        _reply(tool_calls=[_tc("c1", "submit_case", **_VALID)]),
    ])
    reg, sk = _harness()
    result = run_case_agent(_TP, "", [], reg, client, sk, session=sess)
    assert result["status"] == "filled"
    assert client.seen[0][0]["content"] == "已有系统提示"   # 没有重新注入 system
