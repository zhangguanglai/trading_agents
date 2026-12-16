# LLM 观测与 SLO 告警（v0.6.0）

本文档说明如何把 TradingAgents 的 LLM trace、token 用量与运行指标通过 OTLP 上报到**用户本地自建 Langfuse**。仓库只描述环境变量与占位符端点，不包含任何真实实例地址、公钥或私钥。

## 1. 设计口径

- trace 与指标统一走 OTLP HTTP/protobuf，由自建 Langfuse 接收；**不引入 Prometheus 依赖，也不提供 `/metrics` 端点**。
- 模型价格只在 Langfuse 侧配置。仓库与数据库只保存 token 数量与模型名（`reports.input_tokens` / `output_tokens` / `total_tokens` / `model_name`），没有价格列或价格常量；价格缺失时只显示 token，不阻断分析。
- 观测默认关闭。未配置或 Langfuse 不可达时全部降级为 no-op，分析链路不受影响；`/readyz` 的 `checks.observability.tracing` 显示 `off`。
- 敏感信息脱敏：span 内容会移除邮箱、`sk-*`、`Authorization` 等凭证片段；trace 元数据中的用户标识只使用 `user_hash`（SHA-256 截断），不写明文邮箱或 Key。

## 2. 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `AGENTTEAMS_OTEL_ENABLED` | 是 | 观测总开关，`1/true/yes/on` 开启；不设置即 no-op |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | 是（或通用端点） | trace 端点，占位示例 `http://<langfuse-host>/api/public/otel/v1/traces` |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | 是（或通用端点） | 指标端点，占位示例 `http://<langfuse-host>/api/public/otel/v1/metrics`；未设置时由 `OTEL_EXPORTER_OTLP_ENDPOINT` 自动补 `/v1/metrics` |
| `OTEL_EXPORTER_OTLP_HEADERS` | 是 | Langfuse 认证头，格式 `Authorization=Basic <base64(public-key:secret-key)>`；只通过环境注入 |
| `OTEL_SERVICE_NAME` | 否 | 服务名，默认 `tradingagents` |
| `TA_OBSERVABILITY_EXPORT_TIMEOUT_MS` | 否 | 导出超时，默认 `5000`，限制在 100–60000 |
| `TA_OBSERVABILITY_METRICS_INTERVAL_MS` | 否 | 指标导出间隔，默认 `15000` |
| `TA_OBSERVABILITY_USER_SALT` | 否 | `user_hash` 的可选盐；不设置也能工作 |
| `TA_LANGFUSE_TRACE_URL_TEMPLATE` | 否 | 告警里的排查入口模板，例如 `http://<langfuse-host>/trace/{job_id}` |

仅支持 `http/protobuf`。配置为 `grpc` 或缺少端点时观测保持 off，不会导致启动失败。

## 3. trace 语义

一次分析使用 API `job_id` 作为 Langfuse trace name 与 session id。过滤与下钻方式：

- 按 session：`session.id = <job_id>`
- 按标的：trace metadata `symbol`
- 其他元数据：`horizon`、`trade_date`、`quick_model`、`deep_model`、`user_hash`

图内节点（最多 15 个角色 Agent + 工具）由 LangGraph callback 自动展开；图外调用补齐为同一 trace 下的独立 span：

| 调用 | span 名称 | 层级 |
|---|---|---|
| 意图解析 `parse_intent` | `Intent Parser` | 根 span → 模型 generation |
| 结构化抽取 `extract_structured_data` | `Structured Extraction` | 根 span → 模型 generation |
| 持仓截图解析 `parse_position_image` | `VLM Position Parser` | 根 span → `VLM · <model>` generation |
| VLM 通用调用 `call_vlm` | `VLM · <model>` | 独立或挂在解析 span 下 |

每个 generation span 带 `langfuse.observation.model.name`、`langfuse.observation.usage_details.input/output/total` 与 `tradingagents.model_tier`（`quick` / `deep`）。

## 4. 指标

同一 OTLP 出口上报，无 Prometheus 依赖：

| 指标 | 类型 | 主要属性 |
|---|---|---|
| `analysis_total` | Counter | `status`、`symbol` |
| `analysis_duration_seconds` | Histogram | `status`、`symbol` |
| `llm_tokens_total` | Counter | `model`、`symbol`、`type`（input/output/total） |
| `provider_call_total` | Counter | `vendor`、`status`（hit/fallback/skip）、`symbol` |
| `executor_queue_depth` | ObservableGauge | 默认线程池排队任务数 |

在 Langfuse 面板按 `model`、`symbol` 与日期聚合即可下钻；成本由 Langfuse 根据模型价格自动计算，无需仓库配置价格。

## 5. 接入步骤

1. 在 Langfuse 项目设置中创建 API Key（public + secret），按官方 OTLP 文档拼出 Basic 认证头。
2. 只在本机 `.env` 或容器环境注入以下变量（不要提交到仓库）：

```bash
AGENTTEAMS_OTEL_ENABLED=1
OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://<langfuse-host>/api/public/otel/v1/traces
OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=http://<langfuse-host>/api/public/otel/v1/metrics
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic <base64(public-key:secret-key)>
OTEL_SERVICE_NAME=tradingagents
TA_OBSERVABILITY_EXPORT_TIMEOUT_MS=5000
```

3. 重启 API 与调度器，访问 `GET /readyz`，确认 `checks.observability` 为 `{"status":"ok","tracing":"on","metrics":"on"}`。
4. 触发一次分析，在 Langfuse 中按 `session.id = job_id` 检索，应能看到图节点、`Intent Parser`、`Structured Extraction` 以及 VLM span。
5. 在 Langfuse 模型价格页为目标模型配置价格，即可查看成本；未配置时只显示 token。

## 6. SLO 与告警

启用 `TA_SLO_ALERTS_ENABLED=1` 后，调度器每 `TA_SLO_CHECK_INTERVAL_SECONDS`（默认 300 秒）检查一次：

| 告警 | 触发条件 | 通知 |
|---|---|---|
| 成功率过低 | 近 1 小时成功率 <95%（样本 ≥20） | 企微 / 邮件 |
| job.overtime 突增 | 5 分钟内 ≥3 次且 ≥上一窗口 2 倍 | 企微 / 邮件 |
| /healthz 503 | 本机或 `TA_ALERT_HEALTHZ_URL` 返回 503 | 企微 / 邮件 |

告警正文包含 `job_id` 与 `TA_LANGFUSE_TRACE_URL_TEMPLATE` 生成的排查入口。通知渠道复用现有配置：企微 `TA_ALERT_WECOM_WEBHOOK`，邮件 `TA_ALERT_EMAIL_TO` + 现有 `MAIL_*`。渠道未配置时只写日志并返回 `skipped`，不影响分析。

### 本地演练（无真实通道）

```bash
uv run python scripts/observability_drill.py --record data/observability_drill/drill.json
```

脚本用真实评估与格式化逻辑演练三类告警，默认 dry-run，不访问网络；输出含每个场景的告警正文与 `delivery=dry-run`。`data/` 已被 gitignore，演练记录只留在本机。若已有测试通道，加 `--send` 才会实际发送。

### 本地演练记录（2026-12-16，dry-run）

| 场景 | 触发结果 | 告警摘要 |
|---|---|---|
| 成功率 <95% | `success_rate` | 近 3600s 成功率 90.0%（completed=18, failed=2） |
| job.overtime 突增 | `job_overtime` | 最近 300s 3 次，上一窗口 1 次 |
| /healthz 503 | `healthz_503` | `/healthz` 返回 503（executor_queued=128） |

三条告警的 `delivery` 均为 `{"wecom":"dry-run","email":"dry-run"}`，正文包含 `job_id`（`drill-success-rate` / `drill-overtime` / `drill-healthz`）与 Langfuse 排查入口占位。真实企微/SMTP 通道需在用户本地配置后使用 `--send` 复验。

## 7. 资源占用与回退

观测默认关闭。开启后常驻开销主要来自 OTel SDK 与导出线程：trace 使用 BatchSpanProcessor（队列上限 2048、批量 256、1 秒调度），指标默认每 15 秒导出一次。相对 900m 容器上限属于可控范围，但仍建议：

- 首次开启后观察 `docker stats` 与 `/healthz` 的 `executor_queued`；
- 内存吃紧时先把 `TA_OBSERVABILITY_METRICS_INTERVAL_MS` 调大，再考虑关闭指标/trace；
- 一键回退：`AGENTTEAMS_OTEL_ENABLED=0` 或删除端点，重启后即回到 no-op，分析不受影响。

## 8. 验证清单

远程/CI 环境无法连通用户本地 Langfuse，自动化测试只使用 in-memory exporter/reader，断言 span 名称、层级、脱敏与指标生成。以下项目必须由用户在本地实例上确认：

- [ ] Langfuse 中单次分析可见 `Intent Parser`、`Structured Extraction`、`VLM Position Parser` / `VLM · <model>` span。
- [ ] 按 `symbol` 与 `session.id = job_id` 可过滤到同一 trace。
- [ ] trace 元数据只有 `user_hash`，没有明文邮箱、`sk-*` 或 `Authorization`。
- [ ] `llm_tokens_total` 可按 `model` / `symbol` 下钻，Langfuse 成本按模型价格显示。
- [ ] 删除模型价格后成本隐藏但分析、token 视图正常。
- [ ] 停止 Langfuse 后分析仍成功，`/readyz` 显示 `tracing=off` 或导出告警仅出现在日志。
- [ ] 三类 SLO 告警在本地测试通道各触发一次，并记录 `job_id` 与排查入口。
