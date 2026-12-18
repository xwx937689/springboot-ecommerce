# 实弹分析 2026-12-18（当前代码版本 v0.2.0）

> 产物：`results.json` / `report.html`。命令：
> `python -m executor.cli --cases artifacts/testcases-full61.json --out artifacts/baseline-20261218 --workers 4`
> 数据链：测试库未 seed → 自动注册 `itest7564148826@example.com`（`login_error=None`，chain notes 5 条）。

## 1. 总览与基线对照

| 指标 | 本次 2026-12-18 | 历史基线 2026-09-30 | 差值 |
|---|---|---|---|
| 执行条数 | 456（479 中 23 条被归一化剔除，多为公开端点的 auth 类用例） | 451 | +5 |
| 通过 / 失败 | 242 / 214 | 259 / 192 | -17 / +22 |
| 通过率 | **53.1%** | 57.4% | **-4.3pp** |

按服务：

| 服务 | 本次 | 基线（实测值，非推算） | 说明 |
|---|---|---|---|
| user-service | 34/44 (77.3%) | 32/45 (71.1%) | 持平偏好 |
| payment-service | 17/21 (81.0%) | 15/23 (65.2%) | 明显提升 |
| cart-service | 28/43 (65.1%) | 32/42 (76.2%) | 明显下降 |
| product-service | 27/40 (67.5%) | 11/38 (28.9%) | 大幅提升（数据链改造见效） |
| order-service | 79/128 (61.7%) | 75/127 (59.1%) | 持平 |
| seller-service | 57/117 (48.7%) | 51/109 (46.8%) | 持平 |
| **inventory-service** | **0/42** | 28/44 (63.6%) | 环境缺口：容器无端口映射（8084 未暴露到宿主） |
| **recommendation-service** | **0/21** | 15/23 (65.2%) | 环境缺口：容器未启动 |

> 基线数字取自 `baseline-phase8-20260930/results.json` 的 `summary.by.service`；
> 初稿曾用心算从失败数反推，8 个数字全错——回顾时抓到并用实测值修正，
> 这正是"每阶段收尾必回顾"的价值。

**关键裁决：4.3pp 的回落几乎全部来自两个整服务 0%（63 条 502），不是产品回归。**
扣除环境缺口后，其余 6 个服务为 242/393 ≈ **61.6%**，与历史的可比口径相当。

## 2. 失败归因（214 条）

| 失败形态 | 条数 | 判定 |
|---|---|---|
| status=502 | 63 | **环境缺口**（inventory 42 + recommendation 21），需在 compose 暴露端口/起容器后重跑，**不计入质量债** |
| status=401 | 69 | **鉴权口径错配**：AI 生成用例对 header-auth 服务（seller 34 / order 24）按 JWT 语义期望 401，但被测端点用 `X-User-Id` 可信头，归一化已修但仍剩 69 条——下一轮从 `auth_map` 精度入手 |
| status=200 但判失败 | 28 | **期望口径错配**（AI 把"应拒绝"的端点生成了 200 的现实）：如 seller publicById 无凭证实际公开、order 有效期边界端点实际不校验、payment 重复退款实际返回 200——这批正是 analyzer 的 `EXPECTATION_ISSUE` 输入 |
| status=400 / 404 / 204 / 201 / 503 | 12 / 11 / 10 / 7 / 8 | 混合：404/400 多为 ID 替换后资源不存在（数据链覆盖不足）；201/204 为期望状态码与实现不符 |

按分类：positive 67 / boundary 47 / negative 43 / not_found 24 / conflict 19 / auth 14——
说明问题均匀散布在生成用例的各类别，不是某一类提示词整体跑偏。

## 3. 产出归属与后续动作

- ✅ **T3 目的达成**：当前代码版本（v0.2.0，含 Phase 16/17）的执行器在真实栈上完成 456 条实弹，
  拿到 214 条失败样本 + 5 条数据链 chain notes——这是失败诊断 Agent 的第一批原料；
- ⏭ **环境补齐**（非代码）：expose inventory/recommendation 端口后重跑，预计回到 57%+；
- ⏭ **analyzer 输入**：28 条 status=200 误判 + 69 条 401 口径问题交给 `python -m analyzer.cli` 归因归档；
- ⚠️ **证据纪律**：本文件只陈述实测数字；环境缺口的 63 条 502 与"真缺陷"严格分开，不把环境债算到产品质量账上。

## 4. 复现命令

```powershell
cd E:\AI-Test-Projects\springboot-ecommerce-xwx\api-test-platform
.\.venv\Scripts\python.exe -m executor.cli --cases artifacts/testcases-full61.json --out artifacts/baseline-20261218 --workers 4
```
