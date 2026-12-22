"""Phase 18 Agent Eval——从"单测通过"到"Agent 行为可量化"。

与 tests/ 的 FakeClient 单测互补：单测验证程序分支，Eval 衡量 Agent 的真实行为质量。
输入统一为审计 records（run_case_agent 返回 / agent-cases.json 的 records），
既能离线给 FakeClient 场景打分，也能给真实 LLM 实弹产物打分，不依赖在线调用。

指标（对齐业界 Agent Eval 维度）：
  task_success_rate       filled / attempted
  tool_argument_validity  无参数校验错误的工具调用占比
  tool_call_efficiency    无"同工具同参数重复调用"的用例占比（防盲搜空转）
  hallucination_rate      输出 steps 引用了契约中不存在的 /api/... 路径的用例占比
  recovery_rate           经历 [REJECTED]/[ERROR] 后仍 filled 的用例占比
  cost_per_task           平均 token 消耗
  p95_latency_ms          工具调用耗时 P95（来自结构化 trace）
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .tools import flat_endpoints

_PATH_RE = re.compile(r"/(?:api|v\d)/[A-Za-z0-9_/{}\-]+")


def _tool_events(record: dict) -> list[dict]:
    return [t for t in record.get("trace", []) if not str(t.get("tool", "")).startswith("(")]


def _extract_paths(record: dict) -> set[str]:
    text = " ".join(record.get("steps", []) or [])
    return set(_PATH_RE.findall(text))


def evaluate(records: list[dict], endpoints: dict | None = None) -> dict:
    """对一批 Agent 运行记录打分，返回结构化评测报告。"""
    n = len(records)
    if n == 0:
        return {"attempted": 0, "metrics": {}}
    valid_paths = set()
    if endpoints:
        valid_paths = {ep.get("path", "") for ep in flat_endpoints(endpoints)}

    filled = arg_ok = eff_ok = halluc = recovered = grounded = 0
    tokens = 0
    retried_tasks = llm_errors = 0
    latencies: list[float] = []
    llm_latencies: list[float] = []
    for r in records:
        if r.get("status") == "filled":
            filled += 1
        events = _tool_events(r)
        bad_args = sum(1 for e in events
                       if "参数校验失败" in str(e.get("result", ""))
                       or "[ERROR]" in str(e.get("result", "")))
        arg_ok += int(bad_args == 0)
        pairs = [(e.get("tool"), e.get("args")) for e in events]
        eff_ok += int(len(pairs) == len(set(pairs)))
        if valid_paths:
            cited = _extract_paths(r)
            halluc += int(bool(cited - valid_paths))
            # grounded = 步骤至少引用 1 个真实契约路径且无幻觉（堵"零引用→幻觉率0"盲区）
            grounded += int(bool(cited) and not (cited - valid_paths))
        had_error = any(mark in str(e.get("result", ""))
                        for e in events for mark in ("[REJECTED]", "[ERROR]"))
        recovered += int(had_error and r.get("status") == "filled")
        usage = r.get("usage") or {}
        tokens += int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
        latencies.extend(float(e.get("duration_ms", 0.0)) for e in events
                         if e.get("duration_ms"))
        llm_events = [t for t in r.get("trace", []) if t.get("tool") == "(llm_call)"]
        llm_latencies.extend(float(t.get("duration_ms", 0.0)) for t in llm_events
                             if t.get("duration_ms"))
        retried_tasks += int(any(int(t.get("retry_count", 0)) > 0 for t in llm_events))
        llm_errors += sum(1 for t in llm_events if t.get("status") == "error")

    def _p95(vals: list[float]) -> float:
        vals = sorted(vals)
        return vals[min(len(vals) - 1, int(len(vals) * 0.95))] if vals else 0.0

    pct = lambda k: round(k / n * 100, 1)
    return {
        "attempted": n,
        "metrics": {
            "task_success_rate": pct(filled),
            "tool_argument_validity": pct(arg_ok),
            "tool_call_efficiency": pct(eff_ok),
            "hallucination_rate": pct(halluc) if valid_paths else None,
            "grounded_rate": pct(grounded) if valid_paths else None,
            "recovery_rate": pct(recovered),
            "avg_tokens_per_task": round(tokens / n, 1),
            "p95_tool_latency_ms": round(_p95(latencies), 1),
            "p95_llm_latency_ms": round(_p95(llm_latencies), 1),
            "llm_retry_rate": pct(retried_tasks),
        },
        "counts": {"filled": filled, "failed": n - filled,
                   "arg_errors": n - arg_ok, "repeated_calls": n - eff_ok,
                   "hallucinated": halluc, "recovered": recovered,
                   "ungrounded": (n - grounded) if valid_paths else None,
                   "llm_errors": llm_errors},
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="agent.eval", description="Agent 行为质量离线评测")
    ap.add_argument("--records", required=True, help="agent-cases.json 或含 records 的审计产物")
    ap.add_argument("--endpoints", default=None, help="契约文件（用于幻觉率检测）")
    args = ap.parse_args(argv)
    doc = json.loads(Path(args.records).read_text(encoding="utf-8"))
    records = doc.get("records", []) if isinstance(doc, dict) else doc
    if not records:
        print("[WARN] 未找到 records 字段：需要 agent-cases.json 或 run_case_agent 的审计记录，"
              "而不是执行器 results.json")
    eps = json.loads(Path(args.endpoints).read_text(encoding="utf-8")) if args.endpoints else None
    report = evaluate(records, eps)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
