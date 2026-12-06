"""Agent harness 核心：受限工具循环（Agent Loop）。

对标业界的 Agent Loop（面试口径）：
  system(Skill.instructions) -> user(任务上下文) -> [assistant(tool_calls) -> tool(结果)]*
  -> terminal 工具（唯一结束通道）合法 -> 结束。
  每轮前过上下文折叠；每次工具调用前过 PermissionPolicy；每次调用进 trace。

异常路径全部收敛，不炸循环：
  - 纯文本回复（没调工具）-> nudge，引导走 terminal 工具；
  - 权限拒绝 -> [DENIED] 喂回模型 + 留痕（拒绝也是审计事件）；
  - terminal 载荷不合法 -> [REJECTED] 打回，模型可重写；
  - 轮次耗尽 -> status=failed（宁可失败，不可编造）。
"""
from __future__ import annotations

import json

from .permissions import PermissionPolicy
from .registry import ToolRegistry
from .session import Session
from .skills import VALIDATORS, Skill

MAX_TURNS_DEFAULT = 8    # 实弹复盘：成功案例均压线 6 轮提交，放宽到 8（4/5 失败中 3 条或可救回）
_RESULT_CUT = 2000       # 喂回模型的工具结果上限
_CTX_TRIGGER = 40        # 消息数超过此值触发上下文折叠
_CTX_KEEP = 16           # 折叠时保留最近的消息条数


def _compact_context(messages: list[dict]) -> list[dict]:
    """上下文折叠：历史 tool 结果替换为占位文本（确定性操作，不做模型摘要）。

    只替换 content，不增删消息——assistant(tool_calls) 与 tool(tool_call_id)
    的配对关系原样保留，协议合法；审计事实以 trace 为准，不因折叠丢失。
    """
    if len(messages) <= _CTX_TRIGGER:
        return messages
    cut = len(messages) - _CTX_KEEP
    out = [messages[0]]                       # system 保留
    for m in messages[1:cut]:
        if m.get("role") == "tool":
            out.append({**m, "content": "[compacted] 历史工具结果已折叠（审计以 trace 为准）"})
        else:
            out.append(m)
    return out + messages[cut:]


def build_user_context(tp: dict, ac_text: str, rule_texts: list[str],
                       candidates: list[dict] | None = None) -> str:
    """TP 上下文一次性给足（这些是确定数据，不需要工具往返）。

    candidates：预筛的候选接口契约（prescreen_endpoints 产出）——直接放进上下文，
    把 lookup_interfaces 从"主要检索手段"降级为"兜底补查"，砍盲搜轮次省 token。
    """
    rules = "\n".join(f"  - {r}" for r in rule_texts) or "  - （无）"
    text = (
        f"测试点 {tp.get('id', '?')}（{tp.get('kind', '?')}/{tp.get('priority', '?')}）："
        f"{tp.get('title', '')}\n"
        f"验收标准：{ac_text or '（无，依据关联规则）'}\n"
        f"关联规则：\n{rules}\n"
        f"预期结果（TP 层）：{tp.get('expected_results', '')}\n"
    )
    if candidates:
        shown = "\n".join(
            f"  - {c['method']} {c['path']}（{c['service']}，auth={c['auth']}"
            + (f"，schema={c['request_schema']}" if c.get("request_schema") else "") + "）"
            for c in candidates
        )
        text += (f"候选接口契约（已按相关性预筛，可直接引用；需要更多时用 lookup_interfaces 补查）：\n"
                 f"{shown}\n")
    return text + "请生成该测试点的业务级测试步骤。"


def run_case_agent(tp: dict, ac_text: str, rule_texts: list[str],
                   registry: ToolRegistry, client,
                   skill: Skill,
                   permission: PermissionPolicy | None = None,
                   session: Session | None = None,
                   candidates: list[dict] | None = None,
                   max_turns: int = MAX_TURNS_DEFAULT) -> dict:
    """跑一个 TP 的生成循环。返回审计记录 dict（含 status/trace/usage）。

    session 传入时：消息/trace/usage 直接挂在 session 上（增量更新），
    调用方可在循环中途/结束后原子落盘，实现断点恢复与审计归档。
    """
    if permission is None:
        permission = PermissionPolicy(allow=set(skill.tools) or None)
    validator = VALIDATORS[skill.output_validator]

    if session is not None:
        messages = session.messages          # 消息队列归属会话：增量写入，落盘才有完整现场
        if not messages:
            messages.extend([
                {"role": "system", "content": skill.instructions},
                {"role": "user", "content": build_user_context(tp, ac_text, rule_texts,
                                                               candidates)},
            ])
    else:
        messages = [
            {"role": "system", "content": skill.instructions},
            {"role": "user", "content": build_user_context(tp, ac_text, rule_texts,
                                                           candidates)},
        ]
    trace = session.trace if session is not None else []
    usage = session.usage if session is not None else {"prompt_tokens": 0,
                                                       "completion_tokens": 0}

    for turn in range(1, max_turns + 1):
        messages = _compact_context(messages)
        msg = client.chat(messages, registry.schemas())
        usage_delta = msg.get("_usage") or {}
        for k in usage:
            usage[k] += usage_delta.get(k, 0)

        # assistant 消息进队列（摘掉 _model/_usage 审计字段）。
        # 协议约束：tool_calls 空数组非法（DeepSeek/OpenAI 均 400），非空才带此键
        assistant_msg: dict = {"role": "assistant", "content": msg.get("content", "")}
        if msg.get("tool_calls"):
            assistant_msg["tool_calls"] = msg["tool_calls"]
        messages.append(assistant_msg)

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            # 没调工具：nudge 一次，不把纯文本当结论（防幻觉定稿）
            trace.append({"tool": "(no tool)", "args": "",
                          "result": (msg.get("content") or "")[:200]})
            messages.append({"role": "user",
                             "content": "请改用 submit_case 工具提交，它是唯一的结束方式。"})
            continue

        for tc in tool_calls:
            name = tc.get("function", {}).get("name", "")
            raw_args = tc.get("function", {}).get("arguments", "{}")

            # 权限闸门：未授权不执行，[DENIED] 喂回模型并留痕
            deny_reason = permission.check(name)
            if deny_reason:
                result_text = f"[DENIED] {deny_reason}"
                trace.append({"tool": name, "args": raw_args[:200], "result": result_text[:200]})
                messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                                 "content": result_text[:_RESULT_CUT]})
                continue

            result_text = registry.dispatch(name, raw_args)

            if name != skill.terminal_tool:
                trace.append({"tool": name, "args": raw_args[:200], "result": result_text[:200]})
                messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                                 "content": result_text[:_RESULT_CUT]})
                continue

            # terminal 工具：校验结论必须进 trace（审计留痕不打折），打回原因同时喂回模型
            try:
                payload = json.loads(result_text)
            except json.JSONDecodeError:
                payload = None
            err = None if isinstance(payload, dict) else "submit 载荷不是合法 JSON 对象"
            if err is None:
                err = validator(payload)
            if err:
                trace.append({"tool": name, "args": raw_args[:200], "result": f"[REJECTED] {err}"})
                messages.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                                 "content": f"[REJECTED] {err}（请修正后重新提交）"})
                continue

            trace.append({"tool": name, "args": raw_args[:200], "result": "accepted"})
            return {
                "status": "filled",
                "turns": turn,
                "preconditions": payload["preconditions"].strip(),
                "steps": [s.strip() for s in payload["steps"]],
                "expected_results": payload["expected_results"].strip(),
                "notes": str(payload.get("notes", "")).strip(),
                "trace": trace,
                "usage": usage,
                "session_id": session.id if session is not None else None,
            }

    return {
        "status": "failed",
        "reason": f"max_turns({max_turns}) 耗尽，未收到合法 submit_case",
        "turns": max_turns,
        "trace": trace,
        "usage": usage,
        "session_id": session.id if session is not None else None,
    }
