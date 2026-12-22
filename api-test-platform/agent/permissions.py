"""Permission——工具调用权限层（对标业界 harness 的 Permission/Guardrail 概念）。

最小权限 + 纵深防御：
  第一层：Skill 装配时 registry.schemas(allow=skill.tools) 只向模型暴露授权工具；
  第二层：循环层每次 dispatch 前过 PermissionPolicy.check(name, level) 再拦截一次
          （防模型幻觉出未授权工具名、防未授权权限等级被提权）。

拒绝不静默：[DENIED] 文本喂回模型并写入 trace——拒绝本身是可审计事件。
"""
from __future__ import annotations

from .registry import PERMISSION_LEVELS

DEFAULT_LEVELS = frozenset(PERMISSION_LEVELS)


class PermissionPolicy:
    """工具白名单 + 权限等级 + 资源范围（allow=None 表示全部放行，用于本地开发/单测）。

    allow_levels 默认放行全部等级，仅在显式收窄时生效（如只读任务禁用 write/terminal）。
    scope 为可选资源范围标签（如服务名/环境名），当前用于审计留痕与未来策略扩展。
    """

    def __init__(self, allow: set[str] | None = None,
                 allow_levels: set[str] | None = None,
                 scope: str = ""):
        self._allow = allow
        self._allow_levels = set(allow_levels) if allow_levels is not None else None
        self.scope = scope

    def check(self, tool_name: str, level: str | None = None) -> str | None:
        """允许返回 None；拒绝返回原因文本（由 runner 喂回模型并留痕）。"""
        if self._allow is not None and tool_name not in self._allow:
            return (f"工具 {tool_name} 不在当前 Skill 的授权清单内"
                    f"（允许: {'/'.join(sorted(self._allow))}）")
        if level is not None and self._allow_levels is not None and level not in self._allow_levels:
            return (f"工具 {tool_name} 的权限等级 {level} 未被策略允许"
                    f"（允许等级: {'/'.join(sorted(self._allow_levels))}）")
        return None
