"""Tool Registry——harness 的工具层基础设施（对标业界 Agent 的 Tool/Tool Registry 概念）。

通用设计（面试可直接答"我们的工具系统怎么设计"）：
  - 工具三元组 = schema（OpenAI function calling 格式，给 LLM 看）
                + handler（真实实现，给循环调）
                + permission（权限类别：read/write/terminal）；
  - 注册制：能力由 builder 注册进注册表，循环层只面向 registry.schemas()/dispatch()，
    不感知具体工具——新增工具不改循环代码，能力可插拔；
  - dispatch 对垃圾入参（非法 JSON / 未知工具 / 非对象 / 缺必填）一律收敛为
    [ERROR] 文本喂回模型，绝不炸循环（垃圾进、文本出）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

PERM_READ = "read"          # 只读检索类（查契约/查参照）
PERM_WRITE = "write"        # 产生副作用类（写产物/执行请求）
PERM_TERMINAL = "terminal"  # 终止类：唯一结束通道，runner 特判其载荷


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict                      # JSON Schema（properties/required）
    handler: Callable[[dict], str]        # 入参为解析后的 args dict，返回给 LLM 的文本
    permission: str = PERM_READ
    skill: str = ""                       # 注册来源 Skill（追溯：这个工具为哪个能力而注册）


class ToolRegistry:
    """工具注册表：对 LLM 暴露 schemas()，对循环暴露 dispatch()，对 Skill 暴露 state。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self.state: dict = {}             # handler 可写的共享状态（如 submit 载荷暂存）

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"工具重复注册: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self) -> list[dict]:
        """OpenAI function calling 格式的工具清单（喂给 client.chat 的 tools 参数）。"""
        return [{"type": "function", "function": {
            "name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in self._tools.values()]

    def dispatch(self, name: str, args_json: str) -> str:
        """执行一个工具调用，返回给 LLM 的文本。任何异常收敛为 [ERROR] 文本。"""
        spec = self._tools.get(name)
        if spec is None:
            return f"[ERROR] 未知工具 {name}（可用: {'/'.join(self.names())}）"
        try:
            args = json.loads(args_json or "{}")
        except json.JSONDecodeError:
            return "[ERROR] 工具参数不是合法 JSON"
        if not isinstance(args, dict):
            return "[ERROR] 工具参数必须是 JSON 对象"
        missing = [k for k in spec.parameters.get("required", []) if k not in args]
        if missing:
            return f"[ERROR] 缺少必填参数: {', '.join(missing)}"
        try:
            return spec.handler(args)
        except Exception as exc:          # handler 兜底：任何实现层异常都不炸循环
            return f"[ERROR] 工具执行失败: {exc}"
