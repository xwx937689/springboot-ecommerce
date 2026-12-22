# Phase 19：真实 LLM Agent 实弹 Eval 基线复盘（2026-12-22）

> 用真实 DeepSeek（deepseek-chat）跑 `agent.cli` 补全用例，暴露并修复 Phase 18 之前
> 从未验证过的真实模型行为问题。样本量 = 8 条/轮（`--limit 8`），非全量，数据同口径可比。

## 输入与口径

- 输入：`requirements.json`（73 TP）→ `requirements.cases` 投影 73 条 `req-cases.json`（gherkin 全缺）
- 接口库：`endpoints.json` 61 个端点 / 49 个唯一路径
- 预检：`--preflight`（`agent/preflight.py` 语义域分类，缓存 `tp-domains.json`）
- 评测：`python -m agent.eval --records artifacts/agent-cases.json --endpoints artifacts/endpoints.json`

## 四轮实弹结果（同 limit=8）

| 轮次 | 修复内容 | 预检过滤 | filled | turns | tokens(in+out) | grounded |
|---|---|---|---|---|---|---|
| R0 基线 | 无（Phase 18 状态） | 11/73 | **1/8** | 7~8 耗尽×7 | 99,454+5,182 | — |
| R1 | 判据 v3（PRD 元数据→doc_spec）；lookup 空命中止损提示；Skill 纪律 5 | 28/73 | 8/8 | 2~4 | 20,909+5,346 | 未度量 |
| R2 | 判据 v4（OMS/渠道/对账→data_layer）；Eval 加 grounded_rate | 53/73 | 8/8 | 2~4 | 21,986+4,403 | **12.5%** |
| R3 | 判据 v5（UI 样式→ui 域）；接地校验（steps 必须引用契约内路径） | 58/73 | **7/8** | 4~8 | 80,806+11,718 | **87.5%** |

R3 最终 Eval（`agent-cases.json`）：

```json
{
  "task_success_rate": 87.5, "tool_argument_validity": 100.0,
  "tool_call_efficiency": 87.5, "hallucination_rate": 0.0,
  "grounded_rate": 87.5, "recovery_rate": 87.5,
  "avg_tokens_per_task": 11565.5,
  "p95_tool_latency_ms": 0.3, "p95_llm_latency_ms": 3340.9
}
```

## 根因与修复（逐轮）

### R0 基线：7/8 盲搜循环 + 5 条误判 doc_spec
- 表现：模型在 8 轮内狂调 `lookup_interfaces`（关键词「版本号/审核人/渠道清单」全部无命中），
  从未达到 `submit_case`；冻结 99k prompt tokens。
- 根因 1：preflight 把 PRD 元数据 TP（版本号/创建日期/审核人/修改时间/变更内容）判成 api
  （理由硬凑"接口响应字段校验"）→ 5 条本不该进 Agent 队列。
- 根因 2：lookup 无命中只返回"没有匹配"，没有停止检索的引导；Skill instructions 也没写止损纪律。
- 修复：`agent/preflight.py` 判据 v3 + `CLASSIFIER_VERSION` 进缓存键（改判据旧缓存自动失效）；
  `agent/tools.py` 空命中返回附止损引导；`SKILL.json` 加纪律 5。

### R1 后：8/8 filled 但产出不接地（grounded 首次度量 12.5% R2 才加指标）
- 表现：TC-010~017 全为 OMS 渠道号流转/渠道清单/支付行对账 TP，接口库无对应接口；
  模型在 notes 里如实写"无匹配接口按纪律止损"，但仍用占位描述（"调用渠道清单查询接口"）提交，
  steps 中 0 个真实 `/api/...` 路径。
- 根因 1：preflight 判据缺 data_layer 外部系统判据（把"可映射"当"有出口"）。
- 根因 2：`agent.eval` 的 hallucination_rate 只查"已引用路径是否在契约内"，
  cited=0 时恒为 0 → 观测盲区。
- 修复：判据 v4（OMS/渠道/对账/支付行→data_layer）；Eval 加 `grounded_rate`（至少引用 1 个
  契约内路径的用例占比）。

### R2 后：grounded 12.5% → 再修 UI 域与接地强制
- 表现：8/8 filled，但 7/8 steps 不写路径（TC-022 是"页面红字样式"UI 测试点，TC-023 写
  "提交支付请求"无路径）；产出对下游执行器不可消费。
- 修复：
  - `agent/preflight.py` 加 `ui` 域（DOMAINS/FILTERABLE），判据 v5；
  - `agent/tools.py` `build_registry` 注入 `state["interface_paths"]`；
  - `agent/runner.py` `_check_grounding`：steps 必须至少引用 1 个契约内路径，
    禁止占位描述名/契约外路径，打回 `[REJECTED]` 喂回模型重写。
- R3 结果：grounded 87.5%、recovery 87.5%（7 条经 REJECTED 打回后修好），
  TC-058 因无匹配接口被反复打回→ max_turns failed（**符合"宁可失败，不可编造"**）。

## 残留问题（待下一阶段）

1. **预检分类器不稳定**：TP-058（"售后订单部分退款状态下 B2B 让利金额读取"）v5 仍判 api，
   而 Phase 16 词表 `_classify_domain` 命中「让利金额/支付行」→ data_layer。
   可选修法：verdict=api 且词表非 api 时保守取词表（需评估误杀）；或 v6 判据补示例。
2. 样本量 8 条/轮、单模型（deepseek-chat）、未覆盖大批量长尾；全量 73 条尚未跑。
3. 接地校验依赖 `registry.state` 注入，通用 Skill（非接口类）需在 `build_registry` 层
   不注入该键以跳过校验（现行为：无该键即跳过，已兼容通用测试）。
4. `p95_llm_latency_ms` 仅覆盖正常 rounds；重试/异常轮的耗时含在 `(llm_call)` 事件中，
   未单列重试率指标（trace 已有 retry_count 可扩展）。

## 结论

Phase 18 的 Runtime/Tool 工程化（Schema 校验、双层权限、异常重试、结构化 Trace、Eval）
在真实模型上**全部命中**（R3 的 arg_error 打回修复、recovery_rate 87.5% 是直接证据），
但真实质量瓶颈不在"机制"而在**任务路由（域分类）与产出接地契约**——这两层已在本阶段补上。
