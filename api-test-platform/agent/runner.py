"""Agent harness 核心：受限工具循环（Agent Loop）。

对标业界的 Agent Loop（面试口径）：
  system(Skill.instructions) -> user(任务上下文) -> [assistant(tool_calls) -> tool(结果)]*
  -> terminal 工具（唯一结束通道）合法 -> 结束。
  每轮前过上下文折叠；每次工具调用前过 PermissionPolicy；每次调用进 trace。

异常路径全部收敛，不炸循环：
  - LLM 网络异常 / 429 / 5xx -> 分类后指数退避重试，耗尽返回 status=error；
  - 任务级 deadline 超时 -> status=failed（不无限烧 token）；
  - 纯文本回复（没调工具）-> nudge，引导走 terminal 工具；
  - 权限拒绝 -> [DENIED] 喂回模型 + 留痕（拒绝也是审计事件）；
  - terminal 载荷不合法 -> [REJECTED] 打回，模型可重写；
  - 轮次耗尽 -> status=failed（宁可失败，不可编造）。

协议约束：同一批 tool_calls 全部产生对应 tool 消息后才允许 terminal 结束，
绝不出现 assistant(tool_calls) 与 tool(tool_call_id) 不配对（OpenAI/DeepSeek 严格 400）。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from .permissions import PermissionPolicy
from .registry import ToolRegistry
from .session import Session
from .skills import VALIDATORS, Skill

MAX_TURNS_DEFAULT = 8    # 实弹复盘：成功案例均压线 6 轮提交，放宽到 8（4/5 失败中 3 条或可救回）
MAX_RETRIES_DEFAULT = 2  # LLM 网络/限流异常重试次数（指数退避）
RETRY_BASE_S = 0.5       # 退避基数：0.5s -> 1.0s -> 2.0s
_RESULT_CUT = 2000       # 喂回模型的工具结果上限
_CTX_TRIGGER = 40        # 消息数超过此值触发上下文折叠
_CTX_KEEP = 16           # 折叠时保留最近的消息条数

_RETRYABLE_MARKS = (
    "429", "rate limit", "timeout", "timed out", "connection",
    "500", "502", "503", "504", "remoteprotocolerror", "temporarily",
    "overloaded", "service unavailable",
)
_PATH_RE = re.compile(r"/(?:api|v\d)/[A-Za-z0-9_/{}\-]+")


def _check_grounding(payload: dict, registry: ToolRegistry) -> str | None:
    """接地校验：steps 必须至少引用 1 个契约内真实接口路径，禁止占位描述/编造路径。

    registry.state["interface_paths"] 由 build_registry 注入；无该键（通用测试场景）跳过。
    """
    known = registry.state.get("interface_paths")
    if not known:
        return None
    cited = set(_PATH_RE.findall(" ".join(str(s) for s in payload.get("steps", []))))
    if not cited:
        return ("steps 必须写出至少一个真实接口路径（如 GET /api/orders），"
                "不能只写「调用订单查询接口」这类描述名")
    unknown = sorted(cited - set(known))
    if unknown:
        return f"steps 引用了契约中不存在的接口路径: {', '.join(unknown)}"
    return None


def _classify_llm_error(exc: Exception) -> str:
    """LLM 异常粗分类：retryable（网络/超时/限流/5xx）vs fatal（鉴权/参数/上下文超限）。"""
    text = f"{type(exc).__name__} {exc}".lower()
    if any(m in text for m in _RETRYABLE_MARKS):
        return "retryable"
    return "fatal"


def _trace_event(tool: str, args: str, result: str,
                 status: str = "success", duration_ms: float = 0.0,
                 retry_count: int = 0, model: str = "") -> dict:
    """结构化审计事件：保留 tool/args/result 兼容旧消费方，补充观测字段。"""
    return {
        "tool": tool, "args": args[:200], "result": result[:200],
        "status": status, "duration_ms": round(duration_ms, 1),
        "retry_count": retry_count,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "model": model,
    }


def _call_llm(client, messages: list[dict], tools: list[dict],
              trace: list[dict], max_retries: int,
              sleep_fn) -> dict:
    """LLM 调用 + 分类重试。可重试异常指数退避，耗尽或致命异常返回 None 并留痕。"""
    for attempt in range(max_retries + 1):
        t0 = time.monotonic()
        try:
            msg = client.chat(messages, tools)
            trace.append(_trace_event(
                "(llm_call)", "", "ok", status="success",
                duration_ms=(time.monotonic() - t0) * 1000,
                retry_count=attempt, model=str(msg.get("_model", "")),
            ))
            return msg
        except Exception as exc:
            cls = _classify_llm_error(exc)
            elapsed = (time.monotonic() - t0) * 1000
            trace.append(_trace_event(
                "(llm_call)", "", f"[{cls.upper()}] {type(exc).__name__}: {exc}",
                status="error", duration_ms=elapsed, retry_count=attempt,
            ))
            if cls == "retryable" and attempt < max_retries:
                sleep_fn(RETRY_BASE_S * (2 ** attempt))
                continue
            return None
    return None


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
                   max_turns: int = MAX_TURNS_DEFAULT,
                   max_retries: int = MAX_RETRIES_DEFAULT,
                   deadline_s: float | None = None,
                   sleep_fn=time.sleep) -> dict:
    """跑一个 TP 的生成循环。返回审计记录 dict（含 status/trace/usage）。

    session 传入时：消息/trace/usage 直接挂在 session 上（增量更新），
    调用方可在循环中途/结束后原子落盘，实现断点恢复与审计归档。
    deadline_s：任务级墙钟截止时间（秒），防止单条用例无限烧 token。
    """
    if permission is None:
        permission = PermissionPolicy(allow=set(skill.tools) or None)
    validator = VALIDATORS[skill.output_validator]
    # 第一层权限：Skill 装配期裁剪工具清单，模型看不到未授权工具
    schemas = registry.schemas(allow=set(skill.tools) if skill.tools else None)
    started = time.monotonic()
    sid = session.id if session is not None else None

    def _finish(status: str, **extra) -> dict:
        return {"status": status, "trace": trace, "usage": usage,
                "session_id": sid, **extra}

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
        if deadline_s is not None and (time.monotonic() - started) > deadline_s:
            return _finish("failed", reason=f"deadline({deadline_s}s) 超时", turns=turn - 1)
        messages = _compact_context(messages)
        msg = _call_llm(client, messages, schemas, trace, max_retries, sleep_fn)
        if msg is None:
            return _finish("error", reason="LLM 调用失败（重试耗尽或不可恢复异常）", turns=turn)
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
            trace.append(_trace_event("(no tool)", "", msg.get("content") or ""))
            messages.append({"role": "user",
                             "content": "请改用 submit_case 工具提交，它是唯一的结束方式。"})
            continue

        # 完整处理本批全部 tool_calls：每个都产生对应 tool 消息后才允许 terminal 结束，
        # 保证 assistant(tool_calls) 与 tool(tool_call_id) 严格一一配对。
        accepted: dict | None = None
        for tc in tool_calls:
            name = tc.get("function", {}).get("name", "")
            raw_args = tc.get("function", {}).get("arguments", "{}")
            tc_id = tc.get("id", "")
            t0 = time.monotonic()
            spec = registry.get(name)

            # 第二层权限：名字白名单 + 权限等级（执行时再校验一次）
            deny_reason = permission.check(name, spec.permission if spec else None)
            if deny_reason:
                result_text = f"[DENIED] {deny_reason}"
                trace.append(_trace_event(name, raw_args, result_text, status="denied",
                                          duration_ms=(time.monotonic() - t0) * 1000))
                messages.append({"role": "tool", "tool_call_id": tc_id,
                                 "content": result_text[:_RESULT_CUT]})
                continue

            result_text = registry.dispatch(name, raw_args)
            status = "error" if result_text.startswith("[ERROR]") else "success"

            if name != skill.terminal_tool:
                trace.append(_trace_event(name, raw_args, result_text, status=status,
                                          duration_ms=(time.monotonic() - t0) * 1000))
                messages.append({"role": "tool", "tool_call_id": tc_id,
                                 "content": result_text[:_RESULT_CUT]})
                continue

            # terminal 工具：校验结论必须进 trace（审计留痕不打折），打回原因同时喂回模型。
            # dispatch 的 Schema 校验错误是 [ERROR] 文本（非 JSON），必须原样透传给模型，
            # 否则 json.loads 会把它吞成笼统的"载荷不是合法 JSON 对象"，模型失去修正依据。
            if result_text.startswith("[ERROR]"):
                payload, err = None, result_text.removeprefix("[ERROR] ").strip()
            else:
                try:
                    payload = json.loads(result_text)
                except json.JSONDecodeError:
                    payload = None
                err = None if isinstance(payload, dict) else "submit 载荷不是合法 JSON 对象"
                if err is None:
                    err = validator(payload)
                if err is None:
                    err = _check_grounding(payload, registry)
            if accepted is not None:
                err = err or "本批已有合法 submit_case，忽略重复提交"
            if err:
                trace.append(_trace_event(name, raw_args, f"[REJECTED] {err}", status="rejected",
                                          duration_ms=(time.monotonic() - t0) * 1000))
                messages.append({"role": "tool", "tool_call_id": tc_id,
                                 "content": f"[REJECTED] {err}（请修正后重新提交）"})
                continue

            trace.append(_trace_event(name, raw_args, "accepted",
                                      duration_ms=(time.monotonic() - t0) * 1000))
            messages.append({"role": "tool", "tool_call_id": tc_id,
                             "content": "accepted"})
            accepted = payload

        if accepted is not None:
            return _finish(
                "filled", turns=turn,
                preconditions=accepted["preconditions"].strip(),
                steps=[s.strip() for s in accepted["steps"]],
                expected_results=accepted["expected_results"].strip(),
                notes=str(accepted.get("notes", "")).strip(),
            )

    return _finish("failed", reason=f"max_turns({max_turns}) 耗尽，未收到合法 submit_case",
                   turns=max_turns)
