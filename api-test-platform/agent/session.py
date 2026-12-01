"""Session——会话持久化与恢复（对标业界 harness 的 Session/Resume 概念）。

一次 Agent 运行的消息队列、trace、token 用量集中在一个可序列化对象里，
原子落盘；恢复 = 读回 JSON 继续。trace 全量保留——审计留痕不打折，
这正是会话文件存在的首要意义（其次才是断点续跑）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path


class Session:
    def __init__(self, skill: str, session_id: str | None = None):
        self.id = session_id or (
            datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + (skill or "session")
        )
        self.skill = skill
        self.created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.messages: list[dict] = []      # 协议消息队列（无 _model/_usage 审计字段）
        self.trace: list[dict] = []         # 全量审计：每次工具调用的 args/result
        self.usage: dict = {"prompt_tokens": 0, "completion_tokens": 0}

    def add_usage(self, delta: dict | None) -> None:
        for k in self.usage:
            self.usage[k] += (delta or {}).get(k, 0)

    def to_dict(self) -> dict:
        return {"schema_version": "1.0", "id": self.id, "skill": self.skill,
                "created_at": self.created_at, "messages": self.messages,
                "trace": self.trace, "usage": self.usage}

    def save(self, path: Path) -> None:
        """原子落盘（.tmp + os.replace），与项目其他产物的落盘纪律一致。"""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path) -> "Session":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        s = cls(skill=str(d.get("skill", "")), session_id=d.get("id"))
        s.created_at = str(d.get("created_at", s.created_at))
        s.messages = list(d.get("messages", []))
        s.trace = list(d.get("trace", []))
        s.usage = dict(d.get("usage", s.usage))
        return s
