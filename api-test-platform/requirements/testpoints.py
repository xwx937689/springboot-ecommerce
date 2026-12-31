"""Phase 16 - 测试点生成：AC/BR -> TestPoint。

生成策略（规则引擎，确定性，mock 可跑）：
  每条可测 AC 必产 1 个正向测试点；再按规则类型补充：

    AC 依据的 BR 含数值边界
      ├─ "至少 N"（下限）-> boundary: N-1 应拒绝
      └─ "最多/上限 N"（上限）-> boundary: N 应通过 + N+1 应拒绝
    BR/AC 含权限词（不能/禁止/仅）
      -> negative: 非法身份应被拒绝
    BR 无任何 AC 覆盖（约束类/权限类）
      -> 直接从 BR 补 1 个测试点（保证规则全覆盖，喂追溯覆盖率指标）

    模糊 AC（testable=False）不生成 -> 计入 vague_blocked，
    这部分正是 analyze.py 要报的歧义，先不编造测试点。

LLM 增强（provider != mock 时）：
  逐模块补充业务语义测试点（异常流/组合场景），输出必须引用已有 ac_id，
  引用不存在的 ac_id 直接丢弃（追溯由校验保证，不是约定）。

与后续阶段的串联（本阶段只设计，不改 generator）：
  Phase 5 generator 增加可选 --requirements 输入，
  TestCase 加 req_trace 字段（tp_id/ac_id/module_id），
  executor/analyzer 沿用它，失败即可追溯到需求源头。
"""
from __future__ import annotations

import json
import re

from generator.config import LLMSettings
from generator.llm import LLMError, extract_json_array, make_client

from . import lexicon
from .extract import _walk
from .models import (
    AcceptanceCriterion,
    BusinessRule,
    Priority,
    ReqModule,
    TestPoint,
    TestPointKind,
)

_SYSTEM_PROMPT = (
    "你是资深测试设计师，基于给出的验收标准补充业务语义测试点"
    "（异常流、状态组合、幂等/重复提交等）。只输出 JSON 数组。"
)

_TP_KINDS = {"positive", "boundary", "negative", "exception"}
_CORE_WORDS = ("支付", "订单", "登录", "注册", "库存")   # 核心业务词 -> P0

# 适用域分类（T2 需求端分流，确定性关键词，宁漏勿误：只拦高置信特征，拿不准一律 api）
# 2026-12-06 扩表（实弹证据）：Agent 冒烟 TC-001（"章节内容中…引用或指向"）盲搜
# 19 次接口后 failed，烧 ~10.9k tokens 纯浪费——"章节"覆盖 50 条 TP 且样例全部是
# 文档结构检查（零接口测试），"架构图"同理（检查高阶架构图类），双双进表。
# 二次扩表（碰撞分析过样例）：表格/术语表/图示 全为文档检查；"判定失败/判定不通过"
# 是文档核对判词语气。刻意不收："列出/记录/条目/填写"——有真 API TP 碰撞
# （如 TP-074 体检单列出项目、TP-041 账单查询交费记录），宁漏勿误。
_DOC_SPEC_MARKS = ("标题", "文档", "版本号", "迭代", "产品标识", "创建日期", "章节", "架构图",
                   "表格", "术语表", "图示", "判定失败", "判定不通过")
# 注意：不含"流转"——实证复盘发现它会误拦 API 可验证的渠道号一致性需求
# （TP-011 已被用例追溯命中却被误标 data_layer），宁可放行让死提示分析兜底
_DATA_LAYER_MARKS = ("让利金额", "支付行", "商品行", "落库", "写入", "同步至")


def _classify_domain(title: str) -> str:
    """TP 适用域：api（默认）/ doc_spec（查 PRD 自身）/ data_layer（后端数据加工）。

    实证依据：死提示分析 15/24 中 8 条 doc_spec（24 接口跑不出来）+ 13 接口全量
    复核确认 data_layer 类在整个 API 面上无出口（61 接口只多救回 2 条）。
    """
    if any(m in title for m in _DOC_SPEC_MARKS):
        return "doc_spec"
    if any(m in title for m in _DATA_LAYER_MARKS):
        return "data_layer"
    return "api"


def generate(
    modules: list[ReqModule],
    rules: list[BusinessRule],
    criteria: list[AcceptanceCriterion],
    settings: LLMSettings | None = None,
) -> tuple[list[TestPoint], dict]:
    """生成 (test_points, stats)。"""
    settings = settings or LLMSettings.from_env()
    client = make_client(settings) if settings.provider != "mock" else None

    rule_by_id = {r.id: r for r in rules}
    tps: list[TestPoint] = []

    # 1) 逐可测 AC 生成
    for ac in criteria:
        if not ac.testable:
            continue
        ref_rules = [rule_by_id[rid] for rid in ac.rule_ids if rid in rule_by_id]
        tps.extend(_tps_from_ac(ac, ref_rules))

    # 2) 没被任何 AC 覆盖的 BR 补测试点（约束/权限类才有测试价值）
    covered = {rid for ac in criteria if ac.testable for rid in ac.rule_ids}
    for r in rules:
        if r.id not in covered and r.category in ("constraint", "permission"):
            tps.append(_tp_from_rule(r))

    stats = {
        "criteria": len(criteria),
        "testable": sum(1 for c in criteria if c.testable),
        "vague_blocked": sum(1 for c in criteria if not c.testable),
        "brs_total": len(rules),
        "brs_covered": len(
            {rid for ac in criteria if ac.testable for rid in ac.rule_ids}
            | {_rule_id_of(tp) for tp in tps if _rule_id_of(tp)}
        ),
        "llm_modules_ok": 0,
        "llm_modules_failed": 0,
    }

    # 3) LLM 增强：逐模块补充业务语义测试点
    if client is not None:
        # A-1 源头预防：规则引擎已生成的 TP 按 AC 归组，注入 prompt 禁止 LLM
        # 重复或同义改写——省 token，也让签名去重主要做兜底而非主力
        existing_by_ac: dict[str, list[str]] = {}
        for tp in tps:
            if tp.ac_id:
                existing_by_ac.setdefault(tp.ac_id, []).append(tp.title)
        ac_by_module: dict[str, list[AcceptanceCriterion]] = {}
        for ac in criteria:
            if ac.testable:
                ac_by_module.setdefault(ac.module_id, []).append(ac)
        for module in _walk(modules):
            acs = ac_by_module.get(module.id)
            if not acs:
                continue
            try:
                tps.extend(_enrich_by_llm(client, module, acs, existing_by_ac))
                stats["llm_modules_ok"] += 1
            except (LLMError, json.JSONDecodeError, ValueError,
                    AttributeError, TypeError) as exc:
                stats["llm_modules_failed"] += 1
                print(f"[WARN] LLM 测试点增强失败 {module.id}: {exc}")

    # 3.4) 适用域打标（产生时盖章，集中一处，规则层/LLM 层全覆盖）：
    #      下游按域路由——doc_spec/data_layer 不进接口用例 hint 池
    for tp in tps:
        tp.domain = _classify_domain(tp.title)

    # 3.5) 去重（三元组精确键 + 语义签名，合并追溯，见 _dedupe_tps）
    tps, deduped_count = _dedupe_tps(tps)
    stats["tp_deduped"] = deduped_count
    for i, tp in enumerate(tps, 1):
        tp.id = f"TP-{i:03d}"          # 统一重排，保证连续
    stats["test_points"] = len(tps)
    stats["by_kind"] = {k: sum(1 for t in tps if t.kind == k) for k in sorted(_TP_KINDS)}
    stats["by_domain"] = {d: sum(1 for t in tps if t.domain == d)
                          for d in ("api", "doc_spec", "data_layer")}
    return tps, stats


# ---------------------------------------------------------------- 规则引擎

def _tps_from_ac(ac: AcceptanceCriterion, ref_rules: list[BusinessRule]) -> list[TestPoint]:
    """一条可测 AC -> 正向 + 边界 + 负向测试点（全部带上 rule_ids 追溯）。"""
    rule_ids = [r.id for r in ref_rules]
    out = [
        TestPoint(
            id="",
            ac_id=ac.id,
            rule_ids=rule_ids,
            module_id=ac.module_id,
            title=f"正向：{ac.text[:40]}",
            kind="positive",
            priority=_priority(ac.text, ref_rules),
            preconditions="",
            steps=[],
            expected_results=ac.text,
        )
    ]
    for r in ref_rules:
        out.extend(_boundary_tps(r, ac))
    if any(w in ac.text for w in lexicon.PERMISSION_WORDS) or any(
        w in r.text for r in ref_rules for w in lexicon.PERMISSION_WORDS
    ):
        ctx = ac.text + " " + " ".join(r.text for r in ref_rules)
        identity = any(w in ctx for w in lexicon.IDENTITY_WORDS)
        out.append(
            TestPoint(
                id="",
                ac_id=ac.id,
                rule_ids=rule_ids,
                module_id=ac.module_id,
                title=(f"负向：以未授权/非法身份执行 —— {ac.text[:34]}"
                       if identity else
                       f"负向：违反该约束执行 —— {ac.text[:34]}"),
                kind="negative",
                priority="P0",
                preconditions=("以未授权身份请求" if identity
                               else "构造违反该约束的输入/操作"),
                steps=["发起该请求"],
                expected_results="请求被系统拒绝",
                notes="依据权限类规则，验证系统拒绝",
            )
        )
    return out
def _boundary_tps(rule: BusinessRule, ac: AcceptanceCriterion) -> list[TestPoint]:
    """从规则文本抠数值边界：下限产 N-1，上限产 N 和 N+1。

    P1-8：NUMBER_UNIT.finditer 取全部数值；方向按"该数值前的就近文本段"判
    （"至少 8 位，最多 20 位"两个数各自归自己的方向）；下限 N-1<0 时该边界
    不生成（无效数据宁缺勿滥）；单规则最多取 3 个数值防 TP 爆炸。
    """
    matches = list(lexicon.NUMBER_UNIT.finditer(rule.text))[:3]
    tps: list[TestPoint] = []
    prev_end = 0
    for m in matches:
        # 方向看"上一个数值之后到当前数值之前"的文本段（就近原则），
        # 而不是整条规则全文——多数值规则各数值方向互不干扰
        segment = rule.text[prev_end:m.start()]
        prev_end = m.end()
        n, unit = int(m.group(1)), m.group(2)
        if any(w in segment for w in lexicon.LOWER_BOUND):
            if n - 1 < 0:                       # 下限 0 -> N-1=-1 无效，跳过
                continue
            tps.append(TestPoint(
                id="", ac_id=ac.id, rule_ids=[rule.id], module_id=ac.module_id,
                title=f"边界：取 {n - 1}{unit}（低于下限 {n}）应被拒绝",
                kind="boundary", priority="P1", notes=f"依据 {rule.id}",
                preconditions=f"构造 {n - 1}{unit} 的输入",
                steps=["提交该输入"],
                expected_results="请求被系统拒绝",
            ))
        elif any(w in segment for w in lexicon.UPPER_BOUND):
            tps.append(TestPoint(
                id="", ac_id=ac.id, rule_ids=[rule.id], module_id=ac.module_id,
                title=f"边界：取 {n}{unit}（恰好等于上限）应通过",
                kind="boundary", priority="P1", notes=f"依据 {rule.id}",
                preconditions=f"构造 {n}{unit} 的输入",
                steps=["提交该输入"],
                expected_results=f"取 {n}{unit} 通过",
            ))
            tps.append(TestPoint(
                id="", ac_id=ac.id, rule_ids=[rule.id], module_id=ac.module_id,
                title=f"边界：取 {n + 1}{unit}（超过上限 {n}）应被拒绝",
                kind="boundary", priority="P1", notes=f"依据 {rule.id}",
                preconditions=f"构造 {n + 1}{unit} 的输入",
                steps=["提交该输入"],
                expected_results="请求被系统拒绝",
            ))
    return tps
def _tp_from_rule(rule: BusinessRule) -> TestPoint:
    """没有 AC 覆盖的 BR 直接出测试点，用 rule_ids 建立数据级追溯。"""
    kind: TestPointKind = "negative" if rule.category == "permission" else "positive"
    return TestPoint(
        id="",
        ac_id="",                  # 该规则无 AC 覆盖
        rule_ids=[rule.id],        # 追溯直达 BR 层，不再只靠 notes 字符串
        module_id=rule.module_id,
        title=f"{'负向' if kind == 'negative' else '正向'}：{rule.text[:40]}",
        kind=kind,
        priority=_priority(rule.text, [rule]),
        preconditions="",
        steps=[],
        expected_results=rule.text,
        notes=f"来源：{rule.id}（无 AC 覆盖，建议补验收标准）",
    )


def _rule_id_of(tp: TestPoint) -> str:
    m = re.search(r"(BR-\d{3,})", tp.notes or "")
    return m.group(1) if m else ""
def _sig_key(tp: TestPoint) -> tuple | None:
    """语义签名：(ac_id, kind, 标题首个数值, 判定方向)。

    语义重复的 TP 几乎总是"同一 AC + 同类断言 + 同一边界值 + 同方向"，
    只是措辞不同（如『取 5 个通过』vs『恰好 5 条通过』）。取标题第一个
    数值做键：规则引擎标题"取 6件（超过上限 5）"首个数值是 6（测试输入），
    LLM 标题"6 条失败"首个数值也是 6——对齐。无数值返回 None 不参与。
    """
    m = re.search(r"\d+", tp.title)
    if not m:
        return None
    if any(w in tp.title for w in ("通过", "接受", "成功")):
        direction = "pass"
    elif any(w in tp.title for w in ("拒绝", "失败", "不通过")):
        direction = "reject"
    else:
        direction = "other"
    return (tp.ac_id, tp.kind, m.group(), direction)


def _merge_into(kept: TestPoint, dup: TestPoint) -> None:
    """合并追溯：rule_ids 并入首条，ac_id 缺失时补齐——去重不丢追溯。"""
    kept.rule_ids = list(dict.fromkeys(kept.rule_ids + dup.rule_ids))
    if not kept.ac_id and dup.ac_id:
        kept.ac_id = dup.ac_id
    if dup.ac_id and dup.ac_id != kept.ac_id:
        tag = f"；亦覆盖 {dup.ac_id}"
        if tag not in (kept.notes or ""):
            kept.notes = ((kept.notes or "") + tag)[:200]


def _dedupe_tps(tps: list[TestPoint]) -> tuple[list[TestPoint], int]:
    """三层去重，返回 (去重后列表, 合并条数)。

    第一层：三元组精确键 (kind, title, expected_results)——同一规则经多条
      AC 重复生成的完全相同 TP；仅标题同但预期不同=两个不同的测试，都保留。
    第二层：语义签名 _sig_key——规则层与 LLM 层对同一语义的措辞改写
      （AC-013 案例的根治）。命中签名视为重复，合并追溯。
    第三层：标题全局唯一硬约束——跨 AC/跨子模块的 LLM 重复生成（标尺
      no_duplicate_titles 的生成端镜像）；保留更完整的预期，副 AC 记入 notes。
    """
    seen_triple: dict[tuple[str, str, str], int] = {}
    seen_sig: dict[tuple, int] = {}
    out: list[TestPoint] = []
    merged = 0
    for tp in tps:
        triple = (tp.kind, tp.title, tp.expected_results)
        sig = _sig_key(tp)
        idx = seen_triple.get(triple)
        if idx is None and sig is not None:
            idx = seen_sig.get(sig)
        if idx is not None:
            _merge_into(out[idx], tp)
            merged += 1
            continue
        seen_triple[triple] = len(out)
        if sig is not None:
            seen_sig.setdefault(sig, len(out))
        out.append(tp)
    # 第三层：标题全局唯一硬约束——跨 AC/跨子模块的 LLM 重复生成
    # （标尺 no_duplicate_titles 是全局口径，生成端镜像必须同口径）。
    # 合并时保留更完整的预期，副 AC 记入 notes 保审计链。
    seen_title: dict[str, int] = {}
    out2: list[TestPoint] = []
    for tp in out:
        idx = seen_title.get(tp.title)
        if idx is not None:
            kept = out2[idx]
            if len(tp.expected_results) > len(kept.expected_results):
                kept.expected_results = tp.expected_results
            _merge_into(kept, tp)
            merged += 1
            continue
        seen_title[tp.title] = len(out2)
        out2.append(tp)
    return out2, merged


def _priority(text: str, rules: list[BusinessRule]) -> Priority:
    all_text = text + " " + " ".join(r.text for r in rules)
    return "P0" if any(w in all_text for w in _CORE_WORDS) else "P1"


# ---------------------------------------------------------------- LLM 增强

def _enrich_by_llm(
    client, module: ReqModule, acs: list[AcceptanceCriterion],
    existing_by_ac: dict[str, list[str]] | None = None,
) -> list[TestPoint]:
    reply = client.complete(_SYSTEM_PROMPT, _build_prompt(module, acs, existing_by_ac))
    raw_items = extract_json_array(reply.text)
    ac_by_id = {ac.id: ac for ac in acs}      # 只允许引用本模块的 AC
    out: list[TestPoint] = []
    for raw in raw_items:
        if not isinstance(raw, dict):      # 垃圾条目（字符串/数字/null）直接跳过
            continue
        ac_id = str(raw.get("ac_id", "")).strip()
        title = str(raw.get("title", "")).strip()
        kind = str(raw.get("kind", "")).strip().lower()
        if ac_id not in ac_by_id or not title or kind not in _TP_KINDS:
            continue                          # 追溯校验：引用不存在即丢弃
        prio = str(raw.get("priority") or "P2").strip().upper()
        if prio not in ("P0", "P1", "P2"):    # Literal 只认 P0~P2，非法降级不报废
            prio = "P2"
        #expected：LLM 给了就用（截断200）否则退回验收标准原文
        exp_raw = str(raw.get("expected_results") or "").strip()
        expected = exp_raw[:200] if exp_raw else ac_by_id[ac_id].text
        #preconditions:strip + 截断
        pre_raw = str(raw.get("preconditions") or "").strip()
        preconditions = pre_raw[:200]
        #steps: 逐条情绪i，非空才收，最多10条(防LLM塞垃圾）
        steps_raw = raw.get("steps") or []
        if isinstance(steps_raw,str): # 整串当一条步骤，防“点击提交按钮” 被拆成单字符
            steps_raw = [steps_raw]
        elif not isinstance(steps_raw,list): #数字/dict 等垃圾，当无步骤，不炸整个模块
            steps_raw = []
        steps = [s.strip() for s in steps_raw if isinstance(s,str) and s.strip()][:10]
        out.append(
            TestPoint(
                id="",
                ac_id=ac_id,
                rule_ids=list(ac_by_id[ac_id].rule_ids),   # 继承 AC 的规则追溯
                module_id=module.id,
                title=title[:80],
                kind=kind,                    # type: ignore[arg-type]
                priority=prio,                # type: ignore[arg-type]
                preconditions=preconditions,
                steps=steps,
                expected_results=expected,
                notes=(str(raw.get("notes") or "")[:200] + "（来源：llm）").strip(),
            )
        )
    return out


def _build_prompt(
    module: ReqModule, acs: list[AcceptanceCriterion],
    existing_by_ac: dict[str, list[str]] | None = None,
) -> str:
    ac_lines = "\n".join(f"- {a.id}: {a.text}" for a in acs)
    existing_block = ""
    if existing_by_ac:
        ex_lines = "\n".join(
            f"- {a.id}: {'；'.join(existing_by_ac[a.id])}"
            for a in acs if existing_by_ac.get(a.id)
        )
        if ex_lines:
            existing_block = (
                "以下测试点已由规则引擎生成，禁止重复或同义改写"
                "（换个说法也不行），只补充它们未覆盖的维度：\n"
                f"{ex_lines}\n\n"
            )
    return (
        f"章节：{module.title}（ID={module.id}）\n"
        f"已有验收标准：\n{ac_lines}\n\n"
        + existing_block
        + "为每条验收标准补充 1~2 个业务语义测试点（异常流/状态组合/重复提交等），\n"
        "每条必须引用上面已有的 ac_id。不要重复正向用例。\n\n"
        "expected 必须是【单一可断言】的结果（不要写多个期望并列）；\n"
        "steps 推不出真实操作步骤就给空数组，不要编造点击操作。\n\n"
        "输出 JSON 数组，元素结构：\n"
        + json.dumps(
            {
                "ac_id": "引用的验收标准 ID",
                "title": "测试点短名（中文）",
                "kind": "exception|boundary|negative|positive",
                "priority": "P0|P1|P2",
                "preconditions":"前置条件（数据/状态准备，可空字符串）",
                "steps": ["测试步骤（可空，推不出真实操作就给空数组）"],
                "expected_results": "预期结果（单一断言的结果） 必填，缺失将会回退到验收标准原文",
                "notes": "一句话设计依据",
            },
            ensure_ascii=False,
        )
    )
