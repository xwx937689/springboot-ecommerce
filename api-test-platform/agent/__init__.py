"""Agent 层——轻量级 Agent harness（Phase 17）。

架构词汇对标业界 harness（Claude Code / OpenAI Agents SDK 同款分层）：

  Skill        能力封装：agent/skills/<name>/SKILL.json（职责/工具授权清单/输出契约）
  ToolRegistry 工具注册表：schema + handler + permission 三元组，注册制可插拔
  Permission   权限闸门：Skill 声明白名单，未授权调用 [DENIED] 且留痕
  AgentLoop    受限工具循环：runner.py——nudge / [REJECTED] 打回 / 超轮 failed
  Session      会话持久化：消息 + trace + usage 原子落盘，断点可恢复
  Context      上下文折叠：历史 tool 结果确定性替换为占位，审计以 trace 为准

取舍（"先轻量级"拍板）：OpenAI 原生 function calling，不引 LangGraph；
检索先用词面重叠，embedding RAG 二期再上。

不编造纪律延续到 Agent 形态：steps 必须以 lookup_interfaces 查到的真实
契约为据，submit 校验不过会被打回重写，超轮次按 failed 收场——
宁可失败，不可编造。
"""
