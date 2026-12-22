"""用例生成 Agent 的批量入口。

用法:
    python -m agent.cli --cases artifacts/req-cases.json \
        --product artifacts/requirements.json --endpoints artifacts/endpoints.json \
        [--limit 5] [--out artifacts/agent-cases.json]

行为:
    挑出 req-cases.json 中 gherkin 缺失的用例 -> 逐条跑 Agent 循环补全
    preconditions/steps/expected_results -> 原子写审计产物 agent-cases.json
    （trace + token 用量全留痕）。

provider=mock 时显式跳过（Agent 循环依赖真实 LLM），不伪造结果。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from generator.config import LLMSettings
from generator.llm import make_client
from requirements.testpoints import _classify_domain

from .permissions import PermissionPolicy
from .preflight import DOMAINS, FILTERABLE
from .runner import run_case_agent
from .session import Session
from .skills import load_skill
from .tools import build_registry, flat_endpoints, prescreen_endpoints


def _gherkin(tp: dict, payload: dict) -> str:
    """与 requirements.cases 同款 Gherkin 文本组装（风格统一，便于 golden 打分）。"""
    lines = [f"@{tp.get('id', '?')} @{tp.get('priority', '?')} @{tp.get('kind', '?')}",
             f"Scenario: {tp.get('title', '')}"]
    lines.append(f"    Given {payload['preconditions']}")
    for i, step in enumerate(payload["steps"]):
        lines.append("    " + ("When " if i == 0 else "And ") + step)
    lines.append(f"    Then {payload['expected_results']}")
    return "\n".join(lines)


def resolve_domain(tp: dict, verdict: dict | None = None) -> tuple[str, str]:
    """域判定 + 来源（可审计）：产物 domain > 预检语义 > 词表兜底。

    冲突裁决（Phase 20）：预检判 api 但词表（_classify_domain，实证收敛的强信号）
    明确判非 api 时，保守取词表——修 Phase 19 复盘 TP-058「B2B 让利金额读取」
    LLM 误判 api 导致无接口可依、max_turns 耗尽的漏判。产物已打标 domain 仍最权威。
    返回 (domain, source)，source ∈ product/preflight/wordlist_override/wordlist。
    """
    verdict = verdict or {}
    if tp.get("domain"):
        return tp["domain"], "product"
    v_domain = verdict.get("domain")
    word = _classify_domain(tp.get("title", ""))
    if v_domain == "api" and word in FILTERABLE:
        return word, "wordlist_override"
    if v_domain in DOMAINS:
        return v_domain, "preflight"
    return word, "wordlist"


def filter_api_queue(pending: list[dict], tp_by_id: dict,
                     verdicts: dict | None = None) -> tuple[list[dict], dict]:
    """域路由过滤：非 api 域（doc_spec/data_layer/ui）的 TP 不进用例生成队列。

    依据：实弹复盘 TC-001——meta TP 盲搜 19 次接口后按纪律 failed，烧 ~10.9k
    tokens 纯浪费；doc_spec 类本质是文档质量检查，不是接口测试。
    """
    verdicts = verdicts or {}
    kept, skipped = [], {"doc_spec": 0, "data_layer": 0, "ui": 0}
    for c in pending:
        tp = tp_by_id.get(c.get("tp_id"), {})
        domain, _src = resolve_domain(tp, verdicts.get(c.get("tp_id")))
        if domain == "api":
            kept.append(c)
        elif domain in skipped:
            skipped[domain] += 1
        else:
            skipped["doc_spec"] += 1        # 未知域兜底按文档类处理
    return kept, skipped


def _load(path: Path, label: str) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"[ERROR] {label} 不存在: {path}")
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"[ERROR] {label} JSON 解析失败: {e}")
        sys.exit(1)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(prog="agent.cli", description="用例生成 Agent（harness 闭环）")
    ap.add_argument("--cases", default=str(root / "artifacts" / "req-cases.json"))
    ap.add_argument("--product", default=str(root / "artifacts" / "requirements.json"))
    ap.add_argument("--endpoints", default=str(root / "artifacts" / "endpoints.json"))
    ap.add_argument("--out", default=str(root / "artifacts" / "agent-cases.json"))
    ap.add_argument("--limit", type=int, default=5, help="本轮最多处理多少条缺失用例")
    ap.add_argument("--skill", default="testcase-generation",
                    help=f"要装配的 Skill（可用: {'/'.join(['testcase-generation'])}）")
    ap.add_argument("--sessions-dir", default=str(root / "artifacts" / "sessions"),
                    help="Session 审计落盘目录（每条用例一个会话文件）")
    ap.add_argument("--preflight", action="store_true",
                    help="进队列前用廉价 LLM 语义预检域分类（路由器模式：0.3k/条 挡在 14k/条循环前）")
    ap.add_argument("--preflight-limit", type=int, default=None,
                    help="单次预检最多处理多少条未分类 TP（控实弹预算，结果缓存增量续跑）")
    ap.add_argument("--preflight-cache", default=str(root / "artifacts" / "tp-domains.json"),
                    help="预检判定缓存（含 reason，绑定内容 hash，可审计）")
    ap.add_argument("--max-turns", type=int, default=8, help="单条用例最大工具循环轮数")
    ap.add_argument("--max-retries", type=int, default=2, help="LLM 可重试异常的最大退避次数")
    ap.add_argument("--deadline", type=float, default=None,
                    help="单条用例墙钟截止时间（秒），防无限烧 token")
    ap.add_argument("--resume", action="store_true",
                    help="从 running 状态的 Session 断点续跑（按 case_id 匹配）")
    args = ap.parse_args(argv)

    cases_doc = _load(Path(args.cases), "req-cases")
    product = _load(Path(args.product), "requirements")
    endpoints = _load(Path(args.endpoints), "endpoints")

    settings = LLMSettings.from_env()
    if settings.provider == "mock":
        print("[SKIP] LLM_PROVIDER=mock：Agent 循环依赖真实 LLM，不伪造结果。"
              "配置 LLM_API_KEY（或 DEEPSEEK_API_KEY）后重跑。")
        return 0
    client = make_client(settings)
    if not hasattr(client, "chat"):
        print(f"[ERROR] provider={settings.provider} 不支持工具循环（仅 openai 兼容端点）")
        return 1

    pending = [c for c in cases_doc.get("cases", []) if not c.get("gherkin")]
    tp_by_id = {tp["id"]: tp for tp in product.get("test_points", [])}
    ac_by_id = {ac["id"]: ac for ac in product.get("criteria", [])}
    rule_by_id = {r["id"]: r for r in product.get("rules", [])}
    examples = [{"title": c.get("title", ""), "gherkin": c["gherkin"]}
                for c in cases_doc.get("cases", []) if c.get("gherkin")]

    # harness 装配：Skill（职责+授权清单） -> ToolRegistry（工具实现） -> Permission（双层权限）
    # 第一层：registry.schemas(allow=skill.tools) 只向模型暴露授权工具；
    # 第二层：PermissionPolicy 在 dispatch 前按名字+权限等级再拦一次。
    skill = load_skill(args.skill)
    registry = build_registry(product, endpoints, examples, skill_name=skill.name)
    source_version = str(product.get("product_sha256") or cases_doc.get("product_sha256") or "")
    permission = PermissionPolicy(allow=set(skill.tools), scope=source_version[:12])
    hidden = [t for t in registry.names() if t not in set(skill.tools)]
    if hidden:
        print(f"[PERMISSION] 已按 Skill 裁剪 {len(hidden)} 个未授权工具（模型不可见）: {hidden}")

    sessions_dir = Path(args.sessions_dir)

    # 域路由：doc_spec/data_layer 不进队列（省 token + 防必失败实弹）
    verdicts: dict = {}
    if args.preflight:
        from .preflight import classify as preflight_classify
        verdicts = preflight_classify(list(tp_by_id.values()), client,
                                      Path(args.preflight_cache), args.preflight_limit,
                                      source_version=source_version)
        n_judged = sum(1 for v in verdicts.values() if "预检失败" not in v.get("reason", ""))
        print(f"[PREFLIGHT] 已判定 {n_judged}/{len(tp_by_id)} 条（缓存 -> {args.preflight_cache}）")
    overrides = sum(1 for c in pending
                    if resolve_domain(tp_by_id.get(c.get("tp_id"), {}),
                                      verdicts.get(c.get("tp_id")))[1] == "wordlist_override")
    pending, skipped_by_domain = filter_api_queue(pending, tp_by_id, verdicts)
    total_skipped = sum(skipped_by_domain.values())
    if total_skipped:
        detail = ", ".join(f"{k}={v}" for k, v in skipped_by_domain.items() if v)
        extra = f"，词表纠偏 {overrides} 条" if overrides else ""
        print(f"[FILTER] 非 api 域 TP 跳过 {total_skipped} 条（{detail}{extra}）")

    all_eps = flat_endpoints(endpoints)
    batch = pending[: max(args.limit, 0)]
    if not batch:
        print("[OK] 过滤后没有待补全的用例")
        return 0
    print(f"[RUN] api 域待补全 {len(pending)} 条，本轮处理前 {len(batch)} 条（limit={args.limit}）")

    records: list[dict] = []
    n_filled = 0
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    for case in batch:
        tp = tp_by_id.get(case.get("tp_id"), {})
        ac = ac_by_id.get(case.get("ac_id"), {})
        rule_texts = [rule_by_id[r]["text"] for r in case.get("rule_ids", []) if r in rule_by_id]
        # 稳定会话文件名（case_id.json）：--resume 可加载 running 会话断点续跑
        session_path = sessions_dir / f"{case['id']}.json"
        resumed = False
        if args.resume and session_path.exists():
            candidate = Session.load(session_path)
            if candidate.is_resumable():
                session, resumed = candidate, True
                print(f"  [RESUME] {case['id']} 从 {len(session.messages)} 条消息续跑")
        if not resumed:
            session = Session(skill=skill.name, session_id=case["id"])
            session.meta.update({"case_id": case["id"], "tp_id": case.get("tp_id", "")})
        # 候选接口预筛：TP 标题+AC 文本对端点打分，top5 直接进初始上下文
        candidates = prescreen_endpoints(
            tp.get("title", "") + " " + ac.get("text", ""), all_eps)
        result = run_case_agent(tp, ac.get("text", ""), rule_texts,
                                registry, client, skill, permission=permission,
                                session=session, candidates=candidates,
                                max_turns=args.max_turns, max_retries=args.max_retries,
                                deadline_s=args.deadline)
        session.mark(result["status"], turns=result.get("turns", 0))
        session.save(session_path)
        for k in usage_total:
            usage_total[k] += result["usage"][k]
        record = {"case_id": case["id"], "tp_id": case.get("tp_id", ""), "title": case.get("title", ""),
                  **result}
        if result["status"] == "filled":
            n_filled += 1
            record["gherkin"] = _gherkin(tp, result)
            print(f"  [OK] {case['id']} turns={result['turns']} steps={len(result['steps'])}")
        else:
            print(f"  [FAIL] {case['id']} {result.get('reason', '')}")
        records.append(record)

    out_doc = {
        "schema_version": "1.0",
        "skill": skill.name,
        "source_cases_sha": cases_doc.get("product_sha256", ""),
        "agent_model": settings.model or settings.provider,
        "completed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stats": {"attempted": len(records), "filled": n_filled,
                  "failed": len(records) - n_filled},
        "usage_total": usage_total,
        "records": records,
    }
    out_path = Path(args.out)
    tmp = Path(str(out_path) + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(out_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, out_path)

    print(f"[DONE] 补全 {n_filled}/{len(records)} | tokens: {usage_total['prompt_tokens']}+"
          f"{usage_total['completion_tokens']}")
    print(f"  审计产物 -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
