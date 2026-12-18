# Phase 17 Agent 实弹复盘（证据重建版）

> **证据等级声明（先读这段）**：本文件重建 `agent/` 代码注释中留存的实弹复盘结论。
> 原始 Session 产物（`artifacts/sessions/*.json`）与 `agent-cases.json` **不在仓库中**
> （`artifacts/` 被 `.gitignore` 排除，只放行 `baseline-*/`），因此下列数字来自
> **代码注释的直接陈述**，不是本次新跑的实测。代码可验证的事实（当前参数值、
> 行为路径、测试覆盖）单独标注为「代码可验证」。
> 结论性改进均已落进代码并通过 64 条 agent 单测护驾；本文件的价值是把散落的
> `注释里的复盘`收拢成一份可引用的裁决记录，便于交接和后续对照。

## 1. 已知实弹结论（来源：代码注释）

| 结论 | 出处 | 数字 |
|---|---|---|
| 盲搜浪费 | `agent/tools.py:46` / `agent/cli.py:52` | TC-001（meta 类测试点）曾盲搜 **19 次** `lookup_interfaces`，按纪律 failed，烧 **~10.9k tokens** 纯浪费 |
| 成功案例压线 | `agent/runner.py:23` | 成功案例均压线 **6 轮**提交，故 `MAX_TURNS_DEFAULT` 从 6 放宽到 **8** |
| 失败可救回 | `agent/runner.py:23` | **4/5 失败**中 3 条"或可救回"（注释用词，即非结构性必失败） |
| 域错配 | `agent/cli.py:52-53` | doc_spec 类本质是文档质量检查，不是接口测试——不该进 Agent 循环 |

## 2. 由结论反推的因果链

```
TC-001（meta 测试点，无 API 出口）
  → lookup_interfaces 盲搜 19 次（无匹配）
  → 8 轮上限内未 submit_case
  → status=failed，烧 ~10.9k tokens
  → 裁决：① 域路由前置过滤（doc_spec/data_layer 不进队列）
          ② preflight 语义预检（0.3k/条 挡在 14k/条 循环前）
          ③ prescreen_endpoints 候选预筛（top5 直接进上下文，lookup 降级兜底）
          ④ MAX_TURNS 6→8（救回压线成功案例）
```

对照 T2 的 domain 标注（需求端产生时打标）：域路由优先级为
**产物 domain 字段 > preflight 判定 > 标题词表现判**（`agent/cli.py:60-61`），
与 generator hint 池的口径同源。这是"同一条规则只写一处"纪律在 Agent 侧的复用。

## 3. 当前代码可验证的事实

- `MAX_TURNS_DEFAULT=8`、`_RESULT_CUT=2000`、`_CTX_TRIGGER=40`、`_CTX_KEEP=16`（`agent/runner.py:23-26`）；
- 异常路径全部收敛：纯文本 → nudge；权限拒绝 → `[DENIED]` + 留痕；载荷非法 → `[REJECTED]` 打回；轮次耗尽 → `failed`——不炸循环、不编造；
- 上下文折叠确定性替换历史 tool 结果为占位文本，审计事实以 `Session.trace` 为准（`agent/runner.py:29-44`）；
- `agent/cli.py` 的 `--preflight` / `--preflight-limit` / `--preflight-cache` 提供按预算增量预检，缓存落 `artifacts/tp-domains.json`；
- `agent/session.py` 原子落盘（`.tmp` + `os.replace`），每条用例一个 Session 文件；
- 测试护驾：`tests/test_agent_tools.py`(18)、`test_agent_runner.py`(13)、`test_agent_infra.py`(13)、`test_agent_preflight.py`(9)、`test_agent_harness.py`(7)、`test_agent_cli.py`(4)，**共 64 条**。

## 4. 证据缺口与补齐路径

1. **原始 Session 不在库**：`artifacts/sessions/` 与 `agent-cases.json` 缺失，复盘的 token 数字（10.9k/0.3k/14k）不可逐条核对；
   - 补齐方式：下次真实 LLM 实弹（`python -m agent.cli --preflight --limit 5`）后，将脱敏摘要（case_id/status/turns/tokens，不含消息正文）提交为基线产物。
2. **"4/5 失败中 3 条可救回"是当时的判断，未经新一轮对照**：放宽 8 轮后是否真救回，需在下一轮实弹用同一批 case_id 对照。
3. **证据纪律**：本文件不伪造 session 内容。若将来补到原始日志，应以日志为准修订本文并标注修订日期。

## 5. 裁决记录（供后续引用）

> Phase 17 的改进不是"Agent 一定更好"，而是"给 Agent 装护栏并挡在错误的场景之外"：
> 域错配的 TP 在进循环前被过滤，检索靠预筛而非盲搜，轮数上限保底——
> 这与 Phase 5 双模式对照（workflow 胜出）的结论一致：
> **只在需要动态决策的场景用 Agent，且必须带预算/权限/审计三件套。**
