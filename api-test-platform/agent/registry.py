"""Tool Registry——harness 的工具层基础设施（对标业界 Agent 的 Tool/Tool Registry 概念）。

通用设计（面试可直接答"我们的工具系统怎么设计"）：
  - 工具三元组 = schema（OpenAI function calling 格式，给 LLM 看）
                + handler（真实实现，给循环调）
                + permission（权限类别：read/write/terminal）；
  - 注册制：能力由 builder 注册进注册表，循环层只面向 registry.schemas()/dispatch()，
    不感知具体工具——新增工具不改循环代码，能力可插拔；
  - dispatch 对垃圾入参（非法 JSON / 未知工具 / 非对象 / 缺必填 / 类型或约束不符 /
    未知字段）一律收敛为 [ERROR] 文本喂回模型，绝不炸循环（垃圾进、文本出）；
  - schemas(allow=...) 支持按 Skill 授权清单裁剪——模型只看得到自己有权用的工具
    （最小权限前置，执行时 PermissionPolicy 再做第二层拦截）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

PERM_READ = "read"          # 只读检索类（查契约/查参照）
PERM_WRITE = "write"        # 产生副作用类（写产物/执行请求）
PERM_TERMINAL = "terminal"  # 终止类：唯一结束通道，runner 特判其载荷
PERMISSION_LEVELS = (PERM_READ, PERM_WRITE, PERM_TERMINAL)


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict                      # JSON Schema（properties/required）
    handler: Callable[[dict], str]        # 入参为解析后的 args dict，返回给 LLM 的文本
    permission: str = PERM_READ
    skill: str = ""                       # 注册来源 Skill（追溯：这个工具为哪个能力而注册）


def _type_ok(value, expected: str) -> bool:
    """JSON Schema 类型判定（bool 不是 integer，integer 不是 float 带小数）。"""
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True     # 未知类型声明交给 handler 自行处理


def validate_args(args: dict, schema: dict, path: str = "") -> str | None:
    """按 JSON Schema 常用子集校验工具入参，返回错误原因或 None。

    覆盖：type / required / enum / minItems / minLength / additionalProperties /
    properties 递归 / items 递归。嵌套错误带完整路径（如 nested.bad），便于模型定位修正。
    零外部依赖，够用且不引入 jsonschema 重依赖。
    """
    if schema.get("type", "object") != "object":
        return "工具 schema 根节点必须是 object"
    props = schema.get("properties", {})
    required = schema.get("required", [])
    missing = [k for k in required if k not in args]
    if missing:
        return f"缺少必填参数: {', '.join(missing)}"
    extra = [k for k in args if k not in props]
    if extra and schema.get("additionalProperties") is False:
        return f"不允许的额外参数: {', '.join(sorted(extra))}"
    for key, val in args.items():
        sub = props.get(key)
        if sub is None:
            continue
        full = f"{path}.{key}" if path else key
        err = _validate_value(val, sub, full)
        if err:
            return err
    return None


def _validate_value(value, schema: dict, path: str) -> str | None:
    expected = schema.get("type")
    if expected and not _type_ok(value, expected):
        return f"参数 {path} 类型应为 {expected}，实际为 {type(value).__name__}"
    if "enum" in schema and value not in schema["enum"]:
        return f"参数 {path} 必须是 {schema['enum']} 之一"
    if isinstance(value, str) and "minLength" in schema and len(value) < schema["minLength"]:
        return f"参数 {path} 长度不能小于 {schema['minLength']}"
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            return f"参数 {path} 至少需要 {schema['minItems']} 项"
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            return f"参数 {path} 最多 {schema['maxItems']} 项"
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(value):
                err = _validate_value(item, item_schema, f"{path}[{i}]")
                if err:
                    return err
    if isinstance(value, dict) and schema.get("properties"):
        return validate_args(value, schema, path)
    return None


class ToolRegistry:
    """工具注册表：对 LLM 暴露 schemas()，对循环暴露 dispatch()，对 Skill 暴露 state。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self.state: dict = {}             # handler 可写的共享状态（如 submit 载荷暂存）

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"工具重复注册: {spec.name}")
        if spec.permission not in PERMISSION_LEVELS:
            raise ValueError(f"工具 {spec.name} 权限等级非法: {spec.permission}"
                             f"（允许: {'/'.join(PERMISSION_LEVELS)}）")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def schemas(self, allow: set[str] | None = None) -> list[dict]:
        """OpenAI function calling 格式的工具清单（喂给 client.chat 的 tools 参数）。

        allow 非空时只暴露授权工具（Skill 装配期的第一层权限，模型看不到无权工具）。
        """
        return [{"type": "function", "function": {
            "name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in self._tools.values()
            if allow is None or t.name in allow]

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
        err = validate_args(args, spec.parameters)
        if err:
            return f"[ERROR] 参数校验失败: {err}"
        try:
            return spec.handler(args)
        except Exception as exc:          # handler 兜底：任何实现层异常都不炸循环
            return f"[ERROR] 工具执行失败: {exc}"
