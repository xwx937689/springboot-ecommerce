"""Phase 18 Agent Eval 单测：离线跑 Agent 循环后对审计记录打分。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.eval import evaluate
from agent.runner import run_case_agent
from agent.skills import load_skill
from agent.tools import build_registry

_TP = {"id": "TP-232", "kind": "exception", "priority": "P1",
       "title": "异常：重复提交订单", "expected_results": "只生成一笔订单"}
_VALID = {"preconditions": "购物车中已有商品且已登录",
          "steps": ["调用 POST /api/orders 提交", "再次提交"],
          "expected_results": "仅生成一笔订单"}
_EPS = {"services": [{"service": "order-service", "endpoints": [
    {"service": "order-service", "tag": "order-controller", "method": "POST",
     "path": "/api/orders", "auth": "jwt", "summary": "下单", "request_body": None}]}]}


def _tc(call_id, name, **args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


class _FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, messages, tools=None):
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _reply(tool_calls=None, usage=(10, 5)):
    return {"role": "assistant", "content": "", "tool_calls": tool_calls or [],
            "_usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


def test_eval_clean_run_scores_full_marks():
    reg = build_registry({}, _EPS, [])
    client = _FakeClient([_reply(tool_calls=[_tc("c1", "submit_case", **_VALID)])])
    rec = run_case_agent(_TP, "", [], reg, client, load_skill("testcase-generation"),
                         sleep_fn=lambda _: None)
    rep = evaluate([rec], _EPS)
    m = rep["metrics"]
    assert rep["attempted"] == 1
    assert m["task_success_rate"] == 100.0
    assert m["tool_argument_validity"] == 100.0
    assert m["tool_call_efficiency"] == 100.0
    assert m["hallucination_rate"] == 0.0
    assert m["grounded_rate"] == 100.0
    assert m["avg_tokens_per_task"] == 15.0
    assert "p95_llm_latency_ms" in m       # 观测：LLM 调用耗时与工具耗时分开统计
    assert m["llm_retry_rate"] == 0.0 and rep["counts"]["llm_errors"] == 0


def test_eval_detects_repeated_calls_and_hallucination():
    bad = dict(_VALID, steps=["调用 POST /api/not-exist 下单"])
    rec = {
        "status": "filled", "steps": bad["steps"],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10},
        "trace": [
            {"tool": "lookup_interfaces", "args": '{"keyword": "订单"}',
             "result": "ok", "duration_ms": 10.0},
            {"tool": "lookup_interfaces", "args": '{"keyword": "订单"}',
             "result": "ok", "duration_ms": 12.0},
            {"tool": "submit_case", "args": "{}", "result": "accepted",
             "duration_ms": 5.0},
        ],
    }
    rep = evaluate([rec], _EPS)
    assert rep["metrics"]["hallucination_rate"] == 100.0
    assert rep["metrics"]["grounded_rate"] == 0.0
    assert rep["metrics"]["tool_call_efficiency"] == 0.0
    assert rep["metrics"]["p95_tool_latency_ms"] == 12.0


def test_eval_recovery_rate_counts_rejected_then_filled():
    rec = {"status": "filled", "steps": _VALID["steps"],
           "trace": [{"tool": "submit_case", "args": "{}",
                      "result": "[REJECTED] steps 必须是 1~10 条"},
                     {"tool": "submit_case", "args": "{}", "result": "accepted"}]}
    assert evaluate([rec])["metrics"]["recovery_rate"] == 100.0


def test_eval_counts_llm_retries_and_errors():
    rec = {"status": "filled", "steps": _VALID["steps"],
           "trace": [
               {"tool": "(llm_call)", "status": "error", "retry_count": 0,
                "duration_ms": 10.0},
               {"tool": "(llm_call)", "status": "success", "retry_count": 1,
                "duration_ms": 20.0},
               {"tool": "(llm_call)", "status": "success", "retry_count": 0,
                "duration_ms": 5.0},
           ]}
    rep = evaluate([rec])
    assert rep["metrics"]["llm_retry_rate"] == 100.0
    assert rep["counts"]["llm_errors"] == 1


def test_eval_empty_records_safe():
    assert evaluate([]) == {"attempted": 0, "metrics": {}}
