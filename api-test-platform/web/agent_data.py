"""Phase 22 - Agent 工作台数据聚合：把后端 agent/ 能力映射为前端可消费的 JSON。

只读、纯函数（除文件读取外无副作用），便于单测与 Web 层直接调用。
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from agent.eval import evaluate
from agent.permissions import PermissionPolicy
from agent.preflight import CLASSIFIER_VERSION, DOMAINS, FILTERABLE
from agent.skills import load_skill
from agent.tools import build_registry

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = ROOT / "artifacts"


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def overview() -> dict:
    """Agent 全景：预检域分布、Eval 指标、产出记录、Skill/Tool/Permission 元信息、需求质量。"""
    domains = _load(ARTIFACTS / "tp-domains.json", {})
    dist = Counter(v.get("domain") for v in domains.values() if isinstance(v, dict))
    agent_doc = _load(ARTIFACTS / "agent-cases.json", {})
    records = agent_doc.get("records", [])
    endpoints = _load(ARTIFACTS / "endpoints.json", {})
    eval_rep = evaluate(records, endpoints) if records else None

    skill = load_skill("testcase-generation")
    reg = build_registry({}, endpoints, [])
    schemas = reg.schemas()
    permission = PermissionPolicy(allow=set(skill.tools))

    req = _load(ARTIFACTS / "requirements.json", {})
    stats = req.get("stats", {})
    findings = req.get("findings", [])

    sessions = sorted(p.name for p in (ARTIFACTS / "sessions").glob("*.json")) \
        if (ARTIFACTS / "sessions").exists() else []

    return {
        "preflight": {
            "classifier_version": CLASSIFIER_VERSION,
            "total": len(domains),
            "domains": {d: dist.get(d, 0) for d in DOMAINS},
            "filterable": sorted(FILTERABLE),
            "cache_path": "artifacts/tp-domains.json",
        },
        "eval": eval_rep,
        "agent": {
            "model": agent_doc.get("agent_model"),
            "skill": agent_doc.get("skill"),
            "completed_at": agent_doc.get("completed_at"),
            "stats": agent_doc.get("stats", {}),
            "usage_total": agent_doc.get("usage_total", {}),
            "records": [
                {"case_id": r.get("case_id"), "tp_id": r.get("tp_id"),
                 "title": r.get("title"), "status": r.get("status"),
                 "turns": r.get("turns"), "usage": r.get("usage"),
                 "trace_count": len(r.get("trace", []))}
                for r in records
            ],
            "sessions": sessions,
        },
        "harness": {
            "skill": {"name": skill.name, "description": skill.description,
                      "instructions": skill.instructions,
                      "tools": list(skill.tools), "terminal_tool": skill.terminal_tool},
            "tool_schemas": schemas,
            "permission": {
                "allow": sorted(skill.tools),
                "scope_check_sample": permission.check("submit_case") is None,
                "denied_sample": permission.check("__unknown__"),
            },
        },
        "requirements": {
            "source_name": req.get("source_name"),
            "analyzed_at": req.get("analyzed_at"),
            "modules": stats.get("modules", 0),
            "rules": stats.get("rules", 0),
            "criteria": stats.get("criteria", 0),
            "test_points": stats.get("test_points", 0),
            "findings": len(findings),
            "findings_by_severity": dict(Counter(f.get("severity") for f in findings)),
            "metrics": stats.get("metrics", {}),
        },
    }


def domain_details() -> list[dict]:
    domains = _load(ARTIFACTS / "tp-domains.json", {})
    tps = {t["id"]: t for t in _load(ARTIFACTS / "requirements.json", {}).get("test_points", [])}
    out = []
    for v in domains.values():
        if isinstance(v, dict):
            tp = tps.get(v.get("tp_id"), {})
            out.append({"tp_id": v.get("tp_id"), "domain": v.get("domain"),
                        "reason": v.get("reason"), "title": tp.get("title", ""),
                        "kind": tp.get("kind", ""), "priority": tp.get("priority", "")})
    return sorted(out, key=lambda x: str(x["tp_id"]))


def session_detail(case_id: str) -> dict | None:
    """读取单条用例的结构化 Trace（含 llm_call / tool / retry / REJECTED）。"""
    if not case_id or "/" in case_id or "\\" in case_id or ".." in case_id:
        return None
    path = ARTIFACTS / "sessions" / f"{case_id}.json"
    if not path.is_file():
        return None
    d = _load(path, {})
    return {
        "id": d.get("id"), "status": d.get("status"),
        "created_at": d.get("created_at"), "usage": d.get("usage"),
        "meta": d.get("meta", {}),
        "trace": d.get("trace", []),
    }


def requirement_findings(limit: int = 100) -> list[dict]:
    findings = _load(ARTIFACTS / "requirements.json", {}).get("findings", [])
    return findings[:limit]
