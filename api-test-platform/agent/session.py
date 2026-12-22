"""Session——会话持久化与恢复（对标业界 harness 的 Session/Resume 概念）。

一次 Agent 运行的消息队列、trace、token 用量集中在一个可序列化对象里，
原子落盘；恢复 = 读回 JSON 继续。trace 全量保留——审计留痕不打折，
这正是会话文件存在的首要意义（其次才是断点续跑）。

状态机：running -> filled / failed / error。
只有 running 且有消息的会话可恢复（is_resumable），避免把已完成会话重跑一遍。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

RESUMABLE_STATUS = "running"
TERMINAL_STATUSES = ("filled", "failed", "error")


class Session:
    def __init__(self, skill: str, session_id: str | None = None):
        self.id = session_id or (
            datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + (skill or "session")
        )
        self.skill = skill
        self.created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.status: str = RESUMABLE_STATUS
        self.messages: list[dict] = []      # 协议消息队列（无 _model/_usage 审计字段）
        self.trace: list[dict] = []         # 全量审计：每次工具调用/LLM 请求的事件
        self.usage: dict = {"prompt_tokens": 0, "completion_tokens": 0}
        self.meta: dict = {}                # 断点恢复/审计附加信息（case_id/tp_id 等）

    def add_usage(self, delta: dict | None) -> None:
        for k in self.usage:
            self.usage[k] += (delta or {}).get(k, 0)

    def mark(self, status: str, **meta) -> None:
        """标记终态并合并审计元数据，落盘后即不可再恢复。"""
        self.status = status
        self.meta.update(meta)

    def is_resumable(self) -> bool:
        return self.status == RESUMABLE_STATUS and bool(self.messages)

    def to_dict(self) -> dict:
        return {"schema_version": "1.1", "id": self.id, "skill": self.skill,
                "created_at": self.created_at, "status": self.status,
                "messages": self.messages, "trace": self.trace,
                "usage": self.usage, "meta": self.meta}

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
        s.status = str(d.get("status", RESUMABLE_STATUS))
        s.messages = list(d.get("messages", []))
        s.trace = list(d.get("trace", []))
        s.usage = dict(d.get("usage", s.usage))
        s.meta = dict(d.get("meta", {}))
        return s
