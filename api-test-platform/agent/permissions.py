"""Permission——工具调用权限层（对标业界 harness 的 Permission/Guardrail 概念）。

最小权限原则：Skill 声明它需要哪些工具（manifest 的 tools 字段），循环层
在每次 dispatch 前统一过权限检查。未授权调用【不执行】，以 [DENIED] 文本
喂回模型并写入 trace——拒绝本身也是可审计的事件，不是静默失败。
"""
from __future__ import annotations


class PermissionPolicy:
    """名字白名单制。allow=None 表示全部放行（本地开发/单测模式）。"""

    def __init__(self, allow: set[str] | None = None):
        self._allow = allow

    def check(self, tool_name: str) -> str | None:
        """允许返回 None；拒绝返回原因文本（由 runner 喂回模型并留痕）。"""
        if self._allow is None or tool_name in self._allow:
            return None
        return (f"工具 {tool_name} 不在当前 Skill 的授权清单内"
                f"（允许: {'/'.join(sorted(self._allow))}）")
