# API Test Platform (AI-powered)

企业级「AI 接口自动化测试平台」作品，按 Phase 0~21 路线图实现。
被测系统：本仓库的 13 微服务电商后端（通过 `localhost:8080` 网关访问）。

## 路线图进度

| Phase | 内容 | 状态 |
|---|---|---|
| 0 | 环境准备 | ✅ |
| 1 | 启动真实电商系统 | ✅ (Eureka 13 服务全 UP) |
| 2 | 理解企业架构 | ✅ |
| 3 | 找到 OpenAPI / Swagger | ✅ (override 暴露端口 + 抓取 JSON) |
| 4 | OpenAPI 接入 Parser | ✅ (61 接口, 角色感知鉴权推断) |
| 5 | AI 生成测试用例 | ✅ (DeepSeek/mock 可插拔) |
| 6 | 真实接口执行 | ✅ (httpx 并发执行器) |
| 7 | Token/数据关联/前置依赖 | ✅ (Saga 数据链供给 + ID 替换) |
| 8 | 全量接口自动化 | ✅ (459 条, 修复版 77.1%) |
| 9 | AI Failure Analyzer | ✅ (真实缺陷/数据态/期望口径三类归因) |
| 10 | AI Repair + Regression | ✅ (每轮重锚定, expected_original 审计留痕) |
| 11 | Git + CI | ✅ |
| 12 | CI/CD 自动部署 | ✅ (api-tests.yml 全环入 CI) |
| 13 | 版本发布→全量回归 | ✅ (v0.1.1 Release, 门禁把关) |
| 14 | 故障注入+复杂场景 | ✅ (chaos/ 包, S1 降级 PASS, S2/S3 抓到 cart 跨服务缺陷) |
| 15 | 性能/稳定性/可观测性 | ✅ (perf/ 基线入 CI, 四层观测合一 Job Summary) |
| 16 | 需求质量闭环 | ✅ (PRD→规则/AC/问题/测试点全链追溯；review 状态机 + approved-only 消费；三层去重 + golden 评测 + mutation 变异验证；需求端 domain 标注分流) |
| 17 | 轻量级 Agent harness | ✅ (`agent/` Skill/ToolRegistry/Permission/AgentLoop/Session 五层；词面重叠检索 + preflight 缓存 + 域路由过滤；64 条专属测试) |
| 18 | Agent Runtime / Tool 工程化 | ✅ (完整 JSON Schema 校验 + 双层权限 + LLM 异常分类重试/deadline + 多 Tool Call 协议 + 结构化 Trace + 内容 hash 缓存 + Session 断点恢复 + Agent Eval；148 条全绿) |
| 19 | 真实 LLM Agent 实弹 Eval 基线 | ✅ (四轮实弹迭代：1/8 → 8/8 → grounded 12.5% → 87.5%；域分类 v5 加 doc_spec/data_layer/ui 判据 + 盲搜止损 + steps 接地校验；156 条全绿；复盘见 `artifacts/baseline-20261222/phase19-agent-eval.md`) |
| 20 | 预检一致性 + 检索降级 + 全量实弹 | ✅ (词表纠偏预检漏判 + lookup 精确 miss 降级相关候选/契约目录 + Eval 重试观测；全量 api 域 9/9、grounded 100%、幻觉 0、平均 6.8k tokens/条；161 条全绿；复盘见 `artifacts/baseline-20261222/phase20-agent-eval.md`) |
| 21 | Web 页面一键流水线 + 执行器 host 修复 | ✅ (`web/` 零新依赖标准库 HTTP + 原生前端：上传需求文档 → 生成用例 → 执行 → 报告；子进程隔离四阶段；执行器 host 统一 `TEST_HOST` 默认 `127.0.0.1`；169 条全绿；启动 `python -m web.server`) |
| 22 | AI Agent 工作台前端可视化 | ✅ (Web 新增「AI Agent 工作台」Tab：Agent 循环控制台[run/preflight/eval] + 实时 Eval 10 指标 + 预检域分布/明细 + 需求质量分析/findings + 用例产出与 Session Trace 逐轮下钻 + Skill/Tool/Permission 元信息；171 条全绿) |
| 23 | 大文档 ID 校验修复 + Web 可观测性 | ✅ (实测 17.8k 字符 docx 生成 1076 条 TP 触发 `^TP-\d{3}$` 崩溃致流水线停摆 → 放宽 `\d{3,}` + `_run_cmd` 流式实时日志 + 超时 1800s + 历史运行状态/日志入口 + 安全子路径服务；173 条全绿) |

> **为什么 Phase 17 用 workflow 为主、Agent 为备选**：20 接口双模式对照实证
> （`generator/agent.py` 历史实验）：prompt 单发 20/20 成功、trace 0.30；
> agent 工具循环 18/20 成功、trace 0.36、token 持平略高。结论——上下文可预取
> 的场景用 workflow，只有需要看中间结果才能决策的场景才上 Agent。
> `generator/agent.py` 与 `--mode agent` 保留为该结论的**可复现对照基线**，
> 正式 Agent harness 是 `agent/`（Phase 17，带 Skill 契约与权限闸门）。

## 快速开始

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
cp .env.example .env                                 # 填入 LLM_API_KEY
python -m parser.cli --contracts ../openapi-contracts --out artifacts/endpoints.json
```

## 目录约定

- `parser/`          OpenAPI -> 统一接口模型 (Phase 4)
- `requirements/`    PRD -> 规则/AC/问题/测试点 + eval/review/tps (Phase 16)
- `generator/`       LLM 生成用例 (Phase 5；`agent.py` 为历史对照实验，见上)
- `agent/`           轻量级 Agent harness (Phase 17，正式)
- `executor/`        httpx 执行 + token 注入 + 数据链供给 (Phase 6/7)
- `analyzer/`        失败分析 + 自愈 (Phase 9/10)
- `reporter/`        报告 (HTML / Allure)
- `chaos/`           故障注入 + 并发竞态 (Phase 14)
- `perf/`            性能基线 (Phase 15)
- `tools/`           死提示分析 / mutation 变异验证 (Phase 16 质量工具)
- `web/`             Phase 21-22 Web UI（零新依赖，一键流水线 + AI Agent 工作台）
- `tests/`           全量单测（173 条，覆盖各 Phase）
- `ci/`              GitHub Actions (Phase 11)
