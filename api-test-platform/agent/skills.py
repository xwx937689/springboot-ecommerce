"""Skills——专业能力的封装单元（对标 Claude Code Skill / 业界 Agent 能力封装）。

一个 Skill = manifest（SKILL.json：职责描述/工具清单/输出契约）
           + instructions（注入 system prompt 的职责与纪律）
           + tools（授权清单，Permission 白名单的来源）
           + validator（输出校验函数，唯一结束通道的合法入口）。
Harness 按 manifest 装配注册表与权限，Skill 不感知循环实现——
"能力怎么定义"与"循环怎么跑"解耦。

目录约定：agent/skills/<skill-name>/SKILL.json（对齐业界 SKILL.md 的做法）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

_SKILL_DIR = Path(__file__).resolve().parent / "skills"

_REQUIRED_KEYS = ("name", "description", "instructions", "tools",
                  "terminal_tool", "output_validator")


@dataclass
class Skill:
    name: str
    description: str
    instructions: str          # 注入 system prompt 的职责与纪律
    tools: list[str]           # 授权工具清单（Permission 白名单来源）
    terminal_tool: str         # 唯一结束通道
    output_validator: str      # VALIDATORS 的 key


# ---------------- 输出契约校验器（集中注册，避免 skills↔runner 循环导入） ----------------

def validate_submit_payload(payload: dict) -> str | None:
    """校验 submit_case 载荷，返回错误原因或 None。"""
    pre = payload.get("preconditions")
    steps = payload.get("steps")
    exp = payload.get("expected_results")
    if not isinstance(pre, str) or not pre.strip():
        return "preconditions 不能为空"
    if not isinstance(steps, list) or not (1 <= len(steps) <= 10):
        return "steps 必须是 1~10 条"
    if not all(isinstance(s, str) and s.strip() for s in steps):
        return "steps 每条必须是非空字符串"
    if not isinstance(exp, str) or not exp.strip():
        return "expected_results 不能为空"
    return None


VALIDATORS: dict[str, Callable[[dict], str | None]] = {
    "validate_submit_payload": validate_submit_payload,
}


# ---------------- manifest 加载 ----------------

def load_skill(name: str, base_dir: Path | None = None) -> Skill:
    """从 <base>/<name>/SKILL.json 加载 Skill manifest。缺字段/校验器未注册即报错。"""
    path = (base_dir or _SKILL_DIR) / name / "SKILL.json"
    if not path.exists():
        raise FileNotFoundError(f"Skill 不存在: {path}")
    m = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in _REQUIRED_KEYS if k not in m]
    if missing:
        raise ValueError(f"SKILL.json 缺少字段 {missing}: {path}")
    if m["output_validator"] not in VALIDATORS:
        raise ValueError(f"output_validator 未注册: {m['output_validator']}")
    return Skill(
        name=str(m["name"]),
        description=str(m["description"]),
        instructions=str(m["instructions"]),
        tools=[str(t) for t in m["tools"]],
        terminal_tool=str(m["terminal_tool"]),
        output_validator=str(m["output_validator"]),
    )


def available_skills(base_dir: Path | None = None) -> list[str]:
    d = base_dir or _SKILL_DIR
    return sorted(p.parent.name for p in d.glob("*/SKILL.json"))
