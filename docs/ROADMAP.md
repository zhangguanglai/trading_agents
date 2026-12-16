# TradingAgents-AShare 迭代 Roadmap（初稿）

> 版本：v0.1（初稿，待评审）｜基线代码：0.5.0（`main`）｜维护人：产品
> 配套文档：[ENGINEERING_ITERATION_GUIDE.md](./ENGINEERING_ITERATION_GUIDE.md)（DoD / 工程质量基线）、[ARCHITECTURE_v3.md](./ARCHITECTURE_v3.md)、`guide/`（部署与运维）
> 本稿为**排期与范围建议**，不含密钥、真实行情与生产配置；所有涉及外部数据源、LLM Key、OTLP/Langfuse 平台配置的事项均按"依赖平台注入"处理。

---

## 0. 现状基线（事实，非愿景）

| 维度 | 现状（代码/CI 可验证） | 短板 |
|---|---|---|
| 分析引擎 | `tradingagents/agents/`：7 分析师 + 2 研究员 + 研究总监 + 交易员 + 3 风控 + 风控经理（共 15 个节点）；`graph/` 负责编排、意图解析、信号处理；`dataflows/providers/` 已有多源 fallback（Tushare/AKShare/BaoStock/Investoday/Alpha Vantage/yfinance） | 各文档"14/15 Agent"口径不一（README 写 14，CHANGELOG 写 15） |
| 服务端 | `api/` 约 10.4k 行，13 个 router + 15 个 service；JobStore 内存/Redis 双实现；SSE token 级流式；软/硬双超时（`TA_JOB_TIMEOUT=1800`、`TA_JOB_HARD_TIMEOUT=7200`） | `api/main.py` 仍以 re-export + `from api.schemas import *` 作为装配中枢，补丁与测试易失效 |
| 前端 | React 18 + Vite + TS，11 个页面、16 个组件；已有 `sidebarNav.test.ts` 与 vitest 依赖 | 无 `test` 脚本、无 vitest 配置、CI 未执行前端测试；无 E2E |
| 测试 | `tests/` 30 个测试文件；CI 覆盖率门禁 40（指南记录实测约 41%）；`-m "not network"` 默认排除触网 | 7 个 skip/xfail 未修复；单测因全链 import LangGraph 而慢 |
| CI | `ci-checks.yml`：ruff check/format、pytest+cov、eslint、tsc、空库 `alembic upgrade head && alembic check`、运维脚本 py_compile、split compose 配置校验 | 无 mypy、无 pre-commit、无 import 边界检查、无依赖/secret 扫描 |
| 部署 | 单体 `docker-compose.yml`；`docker-compose.split.yml`（migrate→redis→api/scheduler，mem_limit、healthcheck、不可变 digest）；GHCR 多架构发布；`scripts/vps_deploy.sh`/`vps_backup.py`/`vps_monitor.py` | 多实例受内存 JobStore + MemorySaver 限制；回滚与恢复演练未常态化 |
| 可观测 | `tradingagents/observability/`：Langfuse 兼容 OTLP 追踪，按 LangGraph 节点出 span，含 token usage、model tier、脱敏与 no-op 降级；`tests/test_observability.py` 覆盖；**出口已定为用户本地自建 Langfuse，走 OTLP** | 仅 `graph/propagation.py` 一处接入，图外 LLM 调用（意图解析、结构化抽取、VLM）无 trace；只实现 trace、无 metrics pipeline；`AGENTTEAMS_OTEL_*` / `OTEL_*` 未写入 `.env.example` 与 `guide/`；成本未计算（模型价格尚未在 Langfuse 侧配置） |
| 功能面 | 自然语言意图、短/中线、辩论可视化、研报历史、持仓导入（含 VLM 截图识别）、定时分析、跟踪看板、chip-deep、`backtest_service.py` 已存在 | 回测无前端入口与效果口径；chip-deep 未收口；无成本/延迟治理 |

**结论**：基础能力（分析主链路、部署、CI 门禁、trace 骨架）已具备，本轮迭代应围绕三个方向收敛：① **可观测从"有 trace"到"能归因、能告警"**；② **工程化从"有门禁"到"门禁可信、反馈快"**；③ **功能从"能分析"到"能验证效果、控住成本"**。

---

## 1. 版本阶段划分与目标

节奏：**2 周一个迭代，每版本 2 个迭代**；tag 与 `pyproject.toml version` 一致，按 `v0.6.0 → v0.7.0 → v0.8.0 → v1.0.0` 递进。

| 版本 | 迭代 | 主题 | 阶段目标（一句话） | 完成标志 |
|---|---|---|---|---|
| **v0.6.0** | 1–2（第 1–4 周） | 观测闭环 | 一次分析在本地自建 Langfuse（OTLP 上报）里可完整归因到任务/标的/模型/成本，异常能被告警 | 图外 LLM 调用 100% 有 trace；成本按 Langfuse 模型价格配置自动计算，可按天/按标的查看；trace 与指标均经 OTLP 进入本地 Langfuse；接入文档可交付给新环境 |
| **v0.7.0** | 3–4（第 5–8 周） | 质量门禁 | PR 反馈 <3 分钟且门禁可信，前端与契约纳入自动验证 | 覆盖率门禁 60；前端测试进 CI；E2E 冒烟在 main 跑通 |
| **v0.8.0** | 5–6（第 9–12 周） | 功能深化 | 分析建议可被回测验证，单次分析成本与耗时可控 | 回测页面可用，按方向命中率展示且 HOLD 单列；单次 LLM 成本（Langfuse 口径）下降 ≥20% |
| **v1.0.0** | 7–8（第 13–16 周） | 可发布基线 | 支持多实例与可靠发布/回滚，架构决策可追溯 | Redis JobStore 强制生效；发布与恢复演练各 1 次通过 |

> 版本间允许并行少量事项（如文档对齐贯穿全程），但**每个版本只承诺上表"完成标志"**，不夹带范围外重构。

---

## 2. 各阶段优先级事项

优先级定义：**P0** = 版本完成标志的必要条件，不达则版本不发布；**P1** = 同版本内尽力交付，可顺延一个迭代；**P2** = 排入 backlog，不占本版本承诺。

### 2.1 v0.6.0 观测闭环（迭代 1–2）

| ID | 事项 | 优先级 | 负责 | 验收标准 |
|---|---|---|---|---|
| OBS-1 | 图外 LLM 调用接入 tracing：`graph/intent_parser.py`、`services/report_service.py` 结构化抽取、`vlm_service` / `vlm_position_parser` | P0 | 后端引擎 | Langfuse 中单次分析可见 intent / 结构化抽取 / VLM span；用 in-memory exporter 加测试，断言 span 名称与层级 |
| OBS-2 | trace 语义标准化：`job_id` 作为 trace/session，附 `symbol`、`horizon`、`model_tier`、`user_hash`（哈希，禁止明文邮箱/Key） | P0 | 后端引擎 | 可按 symbol 与 session 过滤；脱敏用例覆盖邮箱、`sk-*`、`Authorization` |
| OBS-3 | LLM 用量上报与成本口径：reports 侧只落 token 用量与模型名（供本地审计），**模型价格统一在 Langfuse 侧配置**，成本由 Langfuse 按 model 价格自动计算；仓库不内置任何价格数据 | P0 | 后端 + 部署 | 附 Alembic 迁移并本地验证 upgrade/downgrade；字段只含 token/model，无价格列与价格常量；Langfuse 中按 model/天/标的可看成本；价格缺失时只显示 token，不阻断分析 |
| OBS-4 | Langfuse/OTLP 接入文档与配置样例：`guide/observability.md`、`.env.example` 增补 `AGENTTEAMS_OTEL_ENABLED`、`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`、`OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`、`OTEL_EXPORTER_OTLP_HEADERS`、`OTEL_SERVICE_NAME`、`TA_OBSERVABILITY_EXPORT_TIMEOUT_MS`；文档只写占位符（如 `http://<langfuse-host>/api/public/otel/v1/traces`），不写死实例地址与密钥 | P0 | 部署 + 测试 | 只改环境变量即可接入自建 Langfuse；未配置时为 no-op，`/readyz` 可见 `tracing=off`；仓库内检索不到实例地址与任何 Langfuse Key |
| OBS-5 | 指标经同一 OTLP 出口上报：新增 MeterProvider + OTLPMetricExporter，上报 `analysis_total{status}`、`analysis_duration_seconds`、`llm_tokens_total`、`provider_call_total{vendor,status}`、`executor_queue_depth` 到本地 Langfuse 的 OTLP metrics 端点 | P1 | 部署 + 后端 | 指标在 Langfuse 面板可查且可按 model/symbol 下钻；实例不可达时降级 no-op、不影响分析；不引入 Prometheus 依赖与 `/metrics` 端点 |
| OBS-6 | SLO 与告警闭环：成功率 <95%、`job.overtime` 突增、`/healthz` 503 → 复用现有企微/邮件通知（阈值数据取自 Langfuse 指标与本地日志） | P1 | 部署 + 测试 | 三类告警各演练 1 次并留记录；告警含 job_id 与 Langfuse 排查入口 |
| OBS-7 | 文档口径对齐：Agent 数量、迁移框架状态、`TA_JOB_TIMEOUT` 默认值等按代码为准 | P2 | 测试 + 产品 | README / ARCHITECTURE_v3 / `.env.example` 与代码一致，差异项列入 CHANGELOG |

> **Langfuse 实例口径（本版已定）**：trace 与指标统一由用户**本地自建 Langfuse** 通过 OTLP 接收，不引入 Prometheus / `/metrics`。仓库侧只描述 `OTEL_*` 环境变量与占位符端点，实例地址、公钥/私钥一律由环境注入，不入库、不写入文档示例。
> 该实例运行在用户本地（回环地址），**远程开发环境、CI 与云沙箱无法直连**：因此 OBS-1~5 的联通性验收需在用户本地完成，或以用户提供的 Langfuse 截图 / 导出数据作为证据；自动化测试一律使用 in-memory exporter，禁止在 CI 中依赖该实例。

### 2.2 v0.7.0 质量门禁（迭代 3–4）

| ID | 事项 | 优先级 | 负责 | 验收标准 |
|---|---|---|---|---|
| QA-1 | 覆盖率 40 → 60，测试分层：PR 只跑 L1+L2，L3 拆独立 job | P0 | 测试与质量 | 门禁改 60；PR 主检查 p50 <3 分钟；慢测试不阻塞合并 |
| QA-2 | 清欠 7 个 skip/xfail（`test_intent_parser`、`test_portfolio_import`、`test_scheduled_queue`） | P0 | 测试 + 后端 | 无"无理由"skip；确需保留的必须写明原因与 issue 号 |
| QA-3 | 前端测试真正进 CI：补 `test` 脚本与 vitest 配置，覆盖 `stores/analysisStore`、`utils/jobLifecycle` | P0 | 前端 | `npm test` 在 CI 执行；新增用例覆盖状态分类与恢复轮询 |
| QA-4 | Playwright E2E 冒烟：登录 → 分析（mock LLM/数据源）→ 报告 → 设置 | P1 | 前端 + 测试 | main 或预发 nightly 跑通；失败产出截图与 trace |
| QA-5 | 前后端类型契约：`openapi-typescript` 生成 `frontend/src/types/api.generated.ts` | P1 | 前端 + 后端 | 生成物入库并在 CI 校验漂移（如 `job.overtime` 字段类问题不再手写） |
| QA-6 | 架构守护：import-linter 约束 `routers → services → analysis_runner/graph → dataflows/llm_clients`，清理 `from api.main import` 直引与通配导入 | P1 | 后端引擎 | CI 违规即红；`api/main.py` 无 `import *`；冒烟测试补丁路径不再失效 |
| QA-7 | pre-commit（ruff/format/大文件/secret 扫描）+ 渐进 mypy（仅新文件 `disallow_untyped_defs`） | P2 | 测试 | 本地提交即拦截；不改历史文件也能通过 |

### 2.3 v0.8.0 功能深化（迭代 5–6）

| ID | 事项 | 优先级 | 负责 | 验收标准 |
|---|---|---|---|---|
| FEA-1 | 分析准确率回测：复用 `services/backtest_service.py`，补前端入口与口径 | P0 | 后端 + 前端 | **命中率口径已定：按方向命中**——分析给出的涨/跌方向与持有期实际涨跌一致即算命中；中性/HOLD 单列、不计入分母；平均收益改为方向调整后计算（SELL 取反向，避免与 BUY 混算）；可选标的/区间/持有天数；样本 <30 不展示结论；页面含"非投资建议"声明 |
| FEA-2 | LLM 成本治理：token 预算（仓库侧唯一可强制的口径）、单 analyst 超时、可缓存 prompt 复用；金额成本仅作观测，取自 Langfuse | P1 | 后端引擎 | 超预算时降级/截断而非整单失败；单 analyst 超时不拖垮任务；对比 v0.6 基线，单次 token 与 Langfuse 成本均 ↓≥20% |
| FEA-3 | 数据源熔断与 job 内缓存：同标的同交易日只拉一次，失败 provider 窗口内短路 | P1 | 后端引擎 | 7 个 analyst 共享一次采集；短路窗口可配；命中/回退/错误进指标 |
| FEA-4 | 报告归档与查询索引：`reports(symbol, trade_date)`、`reports(user_id, created_at)`、`scheduled_analyses(user_id)` | P1 | 后端 + 部署 | `EXPLAIN QUERY PLAN` 命中索引；归档策略写入 `guide/operations.md` |
| FEA-5 | chip-deep 收口（对齐 PRD v2）与外部平台 API 内测（仅内部/受邀，不做商业化） | P2 | 后端 + 前端 | chip-deep 页面可用且失败有明确提示；API Token 鉴权 + 限流 + 审计日志 |

### 2.4 v1.0.0 可发布基线（迭代 7–8）

| ID | 事项 | 优先级 | 负责 | 验收标准 |
|---|---|---|---|---|
| REL-1 | Job 状态外置：split 部署强制 Redis JobStore，验证多实例 SSE 不串流 | P0 | 部署 + 后端 | 2 实例并行时状态查询与 SSE 归属正确；单容器部署仍可退化运行 |
| REL-2 | 发布与回滚演练：digest 部署、前一 digest 自动回退、SQLite 备份恢复 | P0 | 部署 | 各演练 1 次并留记录；恢复后报告可读 |
| REL-3 | checkpointer 持久化：以 `langgraph-checkpoint-sqlite` 替换 MemorySaver | P1 | 后端引擎 | 进程重启后长任务可续跑或明确失败重跑；不引入状态不一致 |
| REL-4 | ADR 库与复盘机制：`docs/adr/` 记录编排/数据模型/超时决策 | P2 | 产品 + 后端 | 关键决策有编号与背景；每次线上故障 1 页复盘并转成代码/测试/告警 |
| REL-5 | 许可与上游同步评估：PolyForm Noncommercial 边界、上游 TauricResearch 差异维护方式 | P0 | 产品 | 输出一页结论；商业化相关需求在结论前不排期 |

---

## 3. 里程碑与交付节奏

| 里程碑 | 时点 | 交付物 | 退出条件 |
|---|---|---|---|
| M1 观测可用 | v0.6.0 末（第 4 周） | 经 OTLP 进入本地 Langfuse 的全链路 trace 与核心指标、按 Langfuse 价格配置的成本视图、接入文档、3 类告警 | OBS-1~4 全绿，OBS-5/6 至少一项上线；联通证据来自用户本地环境 |
| M2 门禁达标 | v0.7.0 末（第 8 周） | 覆盖率 60、前端测试进 CI、E2E 冒烟、类型契约 | PR 反馈 <3 分钟且 main 常绿 |
| M3 效果可验证 | v0.8.0 末（第 12 周） | 回测页面、成本治理、数据源熔断、索引与归档 | 方向命中率口径在页面落地并有 ≥30 样本数据；单次 token 与 Langfuse 成本均 ↓20% |
| M4 可发布基线 | v1.0.0 末（第 16 周） | 多实例、发布/恢复演练记录、ADR 库、许可结论 | REL-1/2/5 完成，演练有记录 |

节奏规则：
- **周内**：周一排期与依赖对齐，周中合并窗口，周五演示 + 复盘（15 分钟，只讲指标与阻塞）。
- **版本收口**：版本最后 2 天只做验证与文档，不接新需求；未达 P0 则版本降级为 RC 并顺延。
- **热修**：线上问题用 `git revert` 或独立 `fix/*` 分支，不混入版本范围。
- **变更**：范围或排期变更由产品先同步团队助理，再更新本文件与 CHANGELOG。

---

## 4. 角色分工

| 工作流 | 主责 | 协作 | 说明 |
|---|---|---|---|
| 分析引擎（tracing 接入、成本治理、数据源缓存/熔断、checkpointer） | 后端引擎工程师 | 部署（指标）、测试（用例） | `tradingagents/`；涉及编排改动的 PR 必须写回滚方案 |
| 服务端（API 契约、reports 字段与迁移、限流、鉴权） | 后端引擎工程师 | 前端（类型契约）、测试 | `api/`；schema 变更必须带 Alembic 迁移 |
| 控制台（回测页、成本看板入口、E2E、前端单测） | 前端工程师 | 后端（接口）、测试（E2E） | `frontend/`；先接契约生成再写页面 |
| 质量门禁（覆盖率、skip 清理、分层测试、E2E 与回归） | 测试与质量工程师 | 全体 | 门禁调整需在 PR 说明依据，不允许"为过门禁而减测" |
| 部署与可观测（Langfuse/OTLP 接入、指标与告警、多实例、发布回滚演练） | 部署与可观测性工程师 | 后端（埋点）、测试（告警演练） | 仓库不存密钥与实例地址；出口配置一律走 `OTEL_*` 环境注入 |
| 需求与验收（范围、优先级、验收标准、指标跟踪、许可确认） | 产品（本人） | 全体 | 每项 P0 在开工前给出可测验收标准 |

---

## 5. 依赖与风险

### 5.1 外部依赖

| 依赖 | 用途 | 缺失时的影响 | 应对 |
|---|---|---|---|
| 用户本地自建 Langfuse（OTLP 出口，`AGENTTEAMS_OTEL_ENABLED` + `OTEL_EXPORTER_OTLP_*` 注入） | trace、指标与成本计算（含模型价格配置） | 降级为 no-op：功能不受影响，但 OBS-1~5 无法验收，成本不可见 | 文档只给占位符端点；CI 用 in-memory exporter；联通性验收在用户本地执行 |
| Langfuse 侧模型价格配置（按 model 维护单价） | 金额成本计算 | 只能看到 token 用量，无金额成本；不影响分析与 token 预算 | 上线前由部署角色在 Langfuse 补齐所用 model 价格；缺失时降级为 token 视图 |
| LLM Key（用户页面配置或 `TA_API_KEY`） | 分析运行 | 无法执行分析 | 页面配置优先，环境变量兜底；仓库不存 Key |
| Tushare / AKShare / Investoday 等数据源 Key | 行情与资金数据 | 分析降级或失败 | 保持多源 fallback；熔断与缓存作为 FEA-3 交付 |
| SMTP、企业微信 webhook | 登录验证码、报告推送、告警 | 生产登录与告警不可用 | 生产未配置时 fail-fast；告警走可配置通道 |
| GHCR 与 VPS 主机（2C/1.6GiB，mem_limit 900m/500m） | 发布与运行 | 无法发布 | 低内存约束下新增指标/追踪需评估常驻内存 |

### 5.2 风险

| 风险 | 影响 | 概率 | 缓解 |
|---|---|---|---|
| trace/指标埋点增加内存与延迟，撞上 900m 容器上限 | API OOM 或 P95 恶化 | 中 | span 批量导出已有 2048 队列上限；新增指标先做开关与压测，超预算回退 |
| SQLite 单写 + 内存 JobStore | 多实例串流、写锁等待 | 中 | v1.0 REL-1/REL-3 前置；期间限制单实例并文档标注 |
| 覆盖率从 40 冲到 60 触发大规模补测，与重构冲突 | 版本延期 | 高 | 先做 QA-6 边界清理再补测；门禁按 40→50→60 分两个迭代上调 |
| `api/main.py` 通配导入与 re-export | 补丁失效、测试假绿 | 高 | QA-6 定为 P1 并给明确迁移规则（调用点动态解析） |
| 图外 LLM 调用补齐 trace 需改多个 service | 回归面扩大 | 中 | 统一封装一个带 tracing 的 LLM 调用入口，逐处替换并配测试 |
| 上游 PolyForm Noncommercial 许可 | 商业化/外部平台 API 合规风险 | 中 | REL-5 先出结论；chip-deep/外部 API 限定内部使用 |
| LangChain/LangGraph 大版本升级静默改行为 | 编排回归 | 中 | dependabot 升级必须过 `test_trading_graph_multi_horizon` + 一次 dry-run |
| 本地/CI Python 版本不一致（依赖在 3.13 下解析失败，CI 固定 3.12） | 本地无法复现 CI 结果 | 中 | 统一 `uv` + 3.12（容器或 `uv python pin`）；文档写明本地验证方式 |
| 观测出口是用户本地 Langfuse 实例，远程开发/CI/云沙箱不可达 | OBS 事项无法在迭代内自行联通验证，验收依赖用户本地配合 | 高 | 验收证据改为用户本地截图或导出的 span/指标；自动化只断言 span 与指标生成，不断言网络；OBS-1~3 不阻塞于联通性 |

---

## 6. 效果指标（迭代复盘用）

| 指标 | 现状 | v0.6 目标 | v0.7 目标 | v0.8 目标 |
|---|---|---|---|---|
| 分析成功率（completed / 总任务） | 未统计（仅有 SLO 文字） | Langfuse 可查 | ≥95% | ≥97% |
| P95 分析耗时 | 未统计 | Langfuse 可查 | ≤ 软超时 80% | 同比 ↓10% |
| LLM 成本 / 次分析（金额） | 不可见（Langfuse 未配模型价格） | 由 Langfuse 按价格配置计算 | 可按标的聚合 | 同比 ↓20% |
| LLM token / 次分析 | 部分可见（图内节点 span） | 全调用点上报 | 保持 | 同比 ↓20% |
| LLM 调用 trace 覆盖率 | 仅图内节点 | 100% 调用点 | 保持 100% | 保持 100% |
| 后端测试覆盖率 | ~41%（门禁 40） | ≥50% | ≥60% | ≥65% |
| PR 主检查耗时 | 未度量 | 可度量 | <3 分钟 | <3 分钟 |
| 告警闭环率（有处置记录的告警占比） | 无统计 | 建立流程 | ≥90% | ≥90% |

复盘机制：每版本收口出 1 页复盘（目标达成、偏差原因、下版调整）；指标趋势优先于绝对值。

---

## 7. 本期明确不做（Out of Scope）

- 实盘下单/券商对接、自动交易执行。
- 热榜选股、外部行情聚合等不稳定或合规风险高的数据源（历史已移除，不回归）。
- 多租户/企业版隔离、策略市场、付费订阅（涉及许可与计费，待 REL-5 结论）。
- 全仓 mypy strict、全仓前端重写、数据库从 SQLite 迁移到 Postgres（本期只做评估与索引）。
- 仓库内置模型价格/计费表：价格统一在 Langfuse 侧配置，仓库只上报 token 与 model 名。
- 任何将密钥、生产凭据、真实行情数据写入仓库的行为。

---

## 8. 待评审问题

1. 覆盖率门禁是两段上调（40→50→60）还是一次到 60，取决于 QA-6 清理节奏。

> 已完成决策：① 指标出口定为**用户本地自建 Langfuse，走 OTLP**（不再评估 Prometheus `/metrics`）；② 模型价格统一在 **Langfuse 侧配置**，仓库只上报 token 与 model 名，不内置价格数据，金额成本以 Langfuse 计算结果为准；③ 回测命中率按**方向命中**（涨跌判断正确即算命中）。
