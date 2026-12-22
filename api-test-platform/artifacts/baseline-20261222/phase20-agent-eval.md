# Phase 20：预检一致性 + 契约检索降级 + 全量实弹验收（2026-12-22）

> Phase 19 复盘遗留 3 项全部收口，最终全量 api 域 9/9 满分。

## 三项升级

1. **预检一致性加固**（`agent/cli.py:resolve_domain`）：preflight 判 api 但词表
   `_classify_domain` 命中非 api 时保守取词表（修 TP-058 类漏判）；产物 domain 字段
   仍最权威；`[FILTER]` 输出「词表纠偏 N 条」可审计。本轮纠偏 6 条，api 域 15→9。
2. **契约检索降级**（`agent/tools.py:h_lookup_interfaces`）：精确子串无命中时不再
   空手返回——先给 bigram 字形相关候选，再无重叠则给全量精简契约目录 + 止损提示。
   根因：中文措辞差异（「订单金额」vs summary「下单」）造成假空，模型被迫编造/卡死。
3. **Eval 重试观测**（`agent/eval.py`）：补 `llm_retry_rate` + `llm_errors`，
   与工具耗时/LLM 耗时分开统计。

## 全量实弹对比（同一 9 条 api 域，真实 DeepSeek）

| 阶段 | filled | grounded | 幻觉 | 重复调用 | tokens(in+out) | 平均/条 |
|---|---|---|---|---|---|---|
| 纠偏后、降级前 | 5/9 | 55.6% | 0 | 4 | 98,005+15,828 | 12,648 |
| **检索降级后** | **9/9** | **100%** | 0 | 0 | **55,238+5,904** | **6,794** |

最终 Eval（`phase20-agent-eval.json`）：task_success 100%、tool_argument_validity 100%、
tool_call_efficiency 100%、hallucination 0、grounded 100%、recovery 0（无需打回即一次通过）、
p95_llm_latency 3556ms、llm_retry_rate 0。

## 结论

Phase 19 的 7/8→grounded 87.5% 瓶颈不在 Schema/权限/重试机制，而在**检索召回**：
词面精确匹配对中文措辞脆弱。降级给候选/目录后一步到位，轮数 3~4、零打回、零幻觉。
161 条单测全绿（159 原有 + 2 检索降级 + 3 词表纠偏/重试观测）。
