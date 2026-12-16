# TradingAgents v0.6.0「观测闭环」独立回归报告

- 被测版本：分支 `trae/agent-67f3741225463a61`，HEAD `8e40467b9d23f5b83eed29a2c31a31dbce3366fc`（已 `git fetch` 校验；未使用补丁路径）
- 基线对照：`main` = `0795c9cdd2d91366972a61c9d5b34259507d1f33`
- 回归执行：2026-12-16，Python 3.12.14，`uv sync --frozen --group dev`
- 隔离方式：全部 span 使用 `InMemorySpanExporter`，指标使用 `InMemoryMetricReader`；**未连接任何真实 Langfuse**；未修改仓库代码

## 一、总体结论

**有条件通过（不建议直接发布）。**

- 功能面：OBS-1/3/4/5 主体通过，OBS-6 离线演练通过，OBS-7 口径基本对齐。
- 质量面：259 passed / 13 skipped / 5 xfailed，覆盖率 **44.83%**（门禁 40，预期 ≥41，达标）；无网络依赖；新增测试经变异验证非假绿。
- 发布阻断项（3 个）：**脱敏可被绕过（异常事件未脱敏）**、**Alembic 与启动期补列双轨导致迁移链断裂**、**`ruff format --check` 失败（CI 门禁红）**。
- 另有 4 个中等级问题与 3 个低等级问题，见第四节。

## 二、验证环境说明（重要，避免误判）

1. 本机 PyPI 走内网镜像（`PIP_INDEX_URL=https://mirrors.volces.com/pypi/simple/`），该镜像 `baostock` 仅有 ≤0.8.9，导致 `uv sync` / `uv lock --check` 报 `no solution ... python_full_version >= '3.13'`。**这是镜像缺陷，不是仓库缺陷**，故本地一律使用 `--frozen` 并单独补装观测依赖后执行。
2. `uv.lock` 本身缺少 `langfuse` / `opentelemetry*`（见 P2-1），`--frozen` 安装后 `tests/test_observability*.py` 会收集失败，故补装 `opentelemetry-sdk` / `opentelemetry-exporter-otlp-proto-http` / `langfuse` 后再跑。
3. 覆盖率与用例计数均在补齐依赖后测得；`ruff` 版本 0.17.6（`ruff>=0.15` 解析到的最新版，与 CI 行为一致）。

## 三、OBS-1~7 逐项核验

| 项 | 结论 | 关键证据 |
|---|---|---|
| OBS-1 图外 intent / 结构化抽取 / VLM span 名称与父子层级 | **通过** | `Intent Parser` 根 span 下挂 1 个 `generation` 子 span；`Structured Extraction` 同样成立；`VLM Position Parser`(span) → `VLM · test-vlm`(generation)，usage.total=12 落在子 span；镜像 base64 字节未进任何 span 属性 |
| OBS-2 trace 元数据 job_id / symbol / horizon / model_tier / user_hash 与脱敏 | **部分失败** | 元数据齐全（见下）；但**脱敏存在两条可复现绕过路径**（P1-1、P2-2） |
| OBS-3 reports 仅 token/model 字段、无价格列与价格常量 | **通过（表结构）/ 失败（迁移工程）** | 表列 = `input_tokens/output_tokens/total_tokens/model_name`；全仓无 `cost/unit_price/token_price/per_1m` 等价格常量；`target_price/stop_loss_price` 为分析目标价，允许；迁移问题见 P1-2 |
| OBS-4 观测接入文档、OTEL 占位符、`/readyz` 展示 tracing=off/on | **通过（1 处不一致）** | `.env.example` / `guide/observability.md` / `guide/configuration.md` 均为 `<langfuse-host>` 占位；`/readyz` 未配置时 `{"status":"ok","tracing":"off","metrics":"off"}`，配置后 `on`；通用端点行为不一致见 P2-4 |
| OBS-5 五项指标、不可达 no-op、无 Prometheus/`/metrics` | **通过** | 五项指标全部生成；8 线程×100 次并发计数精确等于 800；队列 gauge=5；采集端不可达时分析调用成功、`force_flush` 不抛、耗时 0.00s；`app.routes` 无 `/metrics`；依赖与代码无 prometheus |
| OBS-6 三类 SLO 告警 dry-run | **通过（部署范围有缺口）** | 演练脚本 exit 0，三类告警均触发且 `delivery={"wecom":"dry-run","email":"dry-run"}`；95% 边界不误报；900s 冷却生效；排查链接 `{job_id}` 正确 URL 编码；进程内计数问题见 P2-3 |
| OBS-7 文档口径 | **基本通过** | README 改为 15 角色 / 7 分析师（代码实际 7 分析师 + 2 研究员 + 2 经理 + 3 辩手 + 1 交易 = 15，一致）；`ARCHITECTURE_v3.md` `TA_JOB_TIMEOUT` 1800 与代码 `os.getenv("TA_JOB_TIMEOUT","1800")` 一致，并注明 Alembic；`frontend/package.json` 版本未跟进（P3-1） |

已独立验证通过的细节（自建脚本，非采信开发侧用例）：

- 图内 trace 元数据：`langfuse.trace.name` / `session.id` = job_id，`symbol`、`horizon`、`window`、`trade_date`、`user_hash`、`model_tier`、`deep_model` 均落到根 span 与子 span。
- `model_tier` 依赖 LLM 上报 model：`ChatOpenAI`/`ChatAnthropic` 的 `invocation_params` 含 model，实测得到 `quick`/`deep`；`FakeListChatModel` 不含 model 时缺失（属测试替身限制，非生产缺陷）。
- 配置边界：`grpc`、`OTEL_SDK_DISABLED=1`、缺端点均降级为 off；超时 clamp 100–60000、指标间隔 clamp 1000–300000；`TracingConfig`/`MetricsConfig` 的 `repr` 隐藏 headers。
- 队列指标来源在 lifespan 注册/注销，`scheduler` 进程无来源时 gauge 无数据点（与文档"默认线程池"口径一致）。
- `alembic upgrade head` / `alembic check` 在空库通过；`downgrade -1` 后 token 列移除、业务行保留（token 值不可恢复），`downgrade base` 干净。

## 四、问题清单（按严重级别）

### P1-1（高·安全）span 异常事件未脱敏，API Key / 邮箱 / Bearer Token 原文进入 trace

- 位置：[calls.py](file:///workspace/trading_agents-a50igdek/tradingagents/observability/calls.py#L128-L136)、[langfuse_callback.py](file:///workspace/trading_agents-a50igdek/tradingagents/observability/langfuse_callback.py#L538-L547)
- 原因：两条错误路径都先 `redact()` 写入 `langfuse.observation.status_message`，随后调用 `span.record_exception(error)`；OTel SDK 会自行写入 `exception.message` 与 `exception.stacktrace`，**不经过 `redact`**。
- 复现（in-memory exporter，无网络）：
  1. 构造 `LangfuseCallbackHandler`（trace_name=`job-err`），`on_chain_start` 建根 span；
  2. `on_chain_error(RuntimeError("401 Incorrect API key provided: sk-proj-abcdefgh12345678. Authorization: Bearer eyJsecretvalue user@corp.com"))`；
  3. 读取导出 span 的 events。
- 实际：`status_message` 已脱敏，但 `exception.message` / `exception.stacktrace` 为原文：
  `{"exception.type":"RuntimeError","exception.message":"401 Incorrect API key provided: sk-proj-abcdefgh12345678. Authorization: Bearer eyJsecretvalue user@corp.com"}`
- 预期：事件属性同样脱敏（或改用不含凭证的 `record_exception(..., attributes=...)` 并关闭 stacktrace 原文）。
- 影响：OBS-2 "span 内容会移除 sk-*、Authorization、邮箱" 不成立；真实 LLM 401/403 报错常回显 Key 片段，属可触发路径。开发侧用例只测 `redact()` 纯函数，未覆盖 span 事件。

### P1-2（高·迁移）Alembic 与启动期补列双轨，默认部署迁移链不可用

- 位置：[database.py](file:///workspace/trading_agents-a50igdek/api/database.py#L105-L142)、[c7d9e1f2a3b4_add_llm_usage_fields.py](file:///workspace/trading_agents-a50igdek/migrations/versions/c7d9e1f2a3b4_add_llm_usage_fields.py)、[docker-compose.yml](file:///workspace/trading_agents-a50igdek/docker-compose.yml#L10-L22)（无 migrate 服务）
- 复现 A（新库单容器路径，即 README 一键部署）：
  1. `DATABASE_URL=sqlite:////tmp/a.db python -c "from api.database import init_db; init_db()"`
  2. `DATABASE_URL=sqlite:////tmp/a.db alembic upgrade head`
  3. 实际：`sqlite3.OperationalError: table email_verification_codes already exists`；`alembic current` 为空。
- 复现 B（v0.5.x 存量库升级）：
  1. `alembic upgrade b135b0e1c9f4`（v0.5 基线）
  2. 启动 v0.6.0 服务 → `_ensure_report_schema` 补出 4 列，但**不回写 `alembic_version`**（仍为 `b135b0e1c9f4`）
  3. `alembic upgrade head` → 实际：`sqlite3.OperationalError: duplicate column name: input_tokens`
- 预期：任一入口完成后数据库处于可继续迁移的一致状态（自动 `stamp`，或迁移与补列互斥）。
- 影响：`docker-compose.yml`（默认一键部署）永远不执行 Alembic，后续任何版本迁移都需人工 `stamp`；`docker-compose.split.yml` 仅在新建库时可用。这与 CHANGELOG "因 OBS-3 迁移需求重新引入 Alembic" 的目标冲突。CI 只在**空库**跑 `upgrade head` + `check`，覆盖不到该路径。
- 补充：`_ensure_report_schema` 捕获所有异常仅记日志，会掩盖上述冲突。

### P1-3（高·CI 门禁）`ruff format --check .` 失败，5 个文件需重排

- 复现：`uv run --frozen ruff format --check .`（ruff 0.17.6）→ `5 files would be reformatted, 181 files already formatted`
- 文件：`api/analysis_runner.py:402`、`api/services/observability_alert_service.py:205`、`api/services/vlm_service.py:109`、`tests/test_observability_v06.py:93`、`tradingagents/graph/trading_graph.py:263`
- 其中 `trading_graph.py` 为**混合换行**：全文件 505 处 CRLF，本次新增的 `"window"` / `"horizon"` 两行为裸 LF（`sed -n '255,268p' ... | cat -A` 可见 `^M$` 与 `$` 混排），该项与 ruff 版本无关。
- 影响：`.github/workflows/ci-checks.yml` 的 `ruff format --check` 步骤会失败；`ruff check` 本身通过。

### P2-1（中·依赖）`uv.lock` 未包含 `langfuse` / `opentelemetry*`

- 证据：`grep -c opentelemetry uv.lock` → 0；`grep -c langfuse uv.lock` → 0；而 `pyproject.toml` 声明了 `langfuse>=3.0.0`、`opentelemetry-sdk>=1.25.0`、`opentelemetry-exporter-otlp-proto-http>=1.25.0`。本次提交只把 `uv.lock` 里 tradingagents 版本号 0.5.0→0.6.0。
- 复现：`uv sync --frozen --group dev` 后运行 `pytest tests/test_observability_v06.py` → `ModuleNotFoundError: No module named 'opentelemetry'`，全量收集直接 `Interrupted: 2 errors`。
- 影响：锁文件安装（离线机、`--frozen`、部分缓存命中场景）无法运行 OBS 测试；联网执行 `uv sync` 会静默重写锁文件，可复现性受损。属**基线遗留**（main 同样缺失），但 v0.6.0 让观测测试成为强制门禁后必须先修。

### P2-2（中·安全）`Authorization: Bearer/Basic <凭证>` 只脱敏方案词，凭证原文残留

- 位置：[langfuse_tracing.py](file:///workspace/trading_agents-a50igdek/tradingagents/observability/langfuse_tracing.py#L48-L57)（`(authorization\s*[:=]\s*)\S+`）
- 复现：`redact("Authorization: Basic dXNlcjpwYXNz")` → `'Authorization: <redacted> dXNlcjpwYXNz'`；`redact("Authorization: Bearer eyJhbGciOi.payload.sig")` → `'Authorization: <redacted> eyJhbGciOi.payload.sig'`。
- 影响：文档规定的认证头格式正是 `Authorization=Basic <base64(public-key:secret-key)>`，一旦该字符串进入 span 内容或错误消息，Langfuse 公私钥以 base64 形式泄漏。开发侧用例 `"Authorization=Bearer token"` 恰好因无空格未被覆盖到（断言 `"Bearer token" not in redacted` 仍成立，属**漏测**）。

### P2-3（中·功能）SLO 计数器为进程内单例，分容器部署下成功率/overtime 告警失真

- 位置：[observability_alert_service.py](file:///workspace/trading_agents-a50igdek/api/services/observability_alert_service.py#L97-L123)、[scheduler/main.py](file:///workspace/trading_agents-a50igdek/scheduler/main.py#L268-L300)、[analysis_runner.py](file:///workspace/trading_agents-a50igdek/api/analysis_runner.py#L1203-L1206)
- 机制：`record_job_outcome()` 在 **API 进程** 记录；`_run_slo_checks()` 在 **调度器进程** 读取 `get_slo_monitor()`，两者内存不共享（`docker-compose.split.yml` 与单容器 entrypoint 都是两个 OS 进程）。
- 复现：不启动分析、只启动调度器并设置 `TA_SLO_ALERTS_ENABLED=1`，触发多次手动分析后观察日志——调度器侧 `snapshot().total` 始终为 0，`success_rate` 与 `job_overtime` 永不触发（仅 `healthz_503` 可用）。
- 影响：OBS-6 前两类告警在真实部署中只覆盖"调度器进程内执行的任务"，手动分析完全不计入；`TA_REQUIRE_SCHEDULER=1` 的 split 部署下最明显。文档未说明该统计边界。

### P2-4（中·配置）只配通用端点时 trace 不补 `/v1/traces`，与文档"或通用端点"不一致

- 位置：[langfuse_tracing.py](file:///workspace/trading_agents-a50igdek/tradingagents/observability/langfuse_tracing.py#L129) 直接使用 `OTEL_EXPORTER_OTLP_ENDPOINT`；[metrics.py](file:///workspace/trading_agents-a50igdek/tradingagents/observability/metrics.py#L84-L89) 会补 `/v1/metrics`。
- 证据：`AGENTTEAMS_OTEL_ENABLED=1` + 仅 `OTEL_EXPORTER_OTLP_ENDPOINT=http://collector.example:4318` 时，trace exporter endpoint = `http://collector.example:4318`，metrics endpoint = `http://collector.example:4318/v1/metrics`。
- 影响：按 `guide/observability.md` 表格"是（或通用端点）"只配通用端点的用户，trace 会被推到根路径并 404，且批量导出失败只在日志层面体现，`/readyz` 仍显示 `tracing=on`，属静默丢数据。

### P3-1（低·口径）`frontend/package.json` 仍为 0.5.0

- [frontend/package.json](file:///workspace/trading_agents-a50igdek/frontend/package.json#L4) `"version": "0.5.0"`，与 CHANGELOG "版本号统一至 0.6.0" 不符（`pyproject.toml` 已是 0.6.0，`_get_version()` 取包元数据）。

### P3-2（低·一致性）无 job 上下文时 VLM 父子 span 的 trace/session 名称不一致且无 job_id

- 位置：[portfolio.py](file:///workspace/trading_agents-a50igdek/api/routers/portfolio.py#L75) 调用 `parse_position_image(image_bytes, content_type)` 未传 `trace_name`/`metadata`；[calls.py](file:///workspace/trading_agents-a50igdek/tradingagents/observability/calls.py#L107) 回退为 `resolved_name or name`。
- 实测：父 span `langfuse.trace.name='VLM Position Parser'`、子 span `'VLM · m'`，两者 `session.id` 不同且 `metadata.job_id` 为空。
- 影响：持仓截图导入流在 Langfuse 中可能被拆成两个 trace/会话；不影响分析主链路（分析链路已正确传 job_id）。

### P3-3（低·测试质量）

- `tests/test_observability_v06.py:127` 的 `test_structured_extraction_span` 只断言 span 名称存在，未断言"根 span → generation"层级（本次已独立补验为通过，但用例本身留有回归盲区）。
- 用例名 `test_metrics_records_all_v05_instruments` 与 v0.6 口径不符（仅命名问题）。
- `tests/test_observability_v06.py:14` 使用 `pytest.importorskip("langchain_core"/"langgraph")`，在依赖缺失时会静默 skip 而非失败（当前环境下均存在，未触发）。

## 五、测试与门禁执行结果

| 项 | 结果 |
|---|---|
| `pytest tests/ -m "not network"` | **259 passed, 13 skipped, 5 xfailed**（基线 main：246 passed / 13 skipped / 5 xfailed；新增 13 个用例，skip/xfail 无增加） |
| 覆盖率 | **44.83%**，`--cov-fail-under=40` 通过（满足"实测不低于 41"）；基线 main 约 43% |
| skip 明细 | 11 个 `test_job_store_redis.py`（本机无 Redis）+ 2 个 `test_scheduled_queue.py`（上游 main.py 拆分后遗留），均与 v0.6 无关、数量未变 |
| 网络依赖 | 用 sitecustomize 拦截所有非回环 `connect/connect_ex/create_connection` 后全量重跑，仍 **259 passed**，证明非 network 用例不访问外部网络 |
| `ruff check .` | 通过 |
| `ruff format --check .` | **失败**（5 files，见 P1-3） |
| 假绿验证（变异测试） | 在临时 worktree 中把 `span_name="Intent Parser"` 改名 + 把 `redact()` 改为直通，`tests/test_observability_v06.py` 立刻 2 failed（span 名称断言、脱敏断言），说明用例非空跑；worktree 已删除，仓库代码未改动 |
| 独立反例 | 脱敏绕过（P1-1/P2-2）、价格泄漏（无价格列/常量，通过）、未配置 OTEL（off/no-op，通过）、Langfuse 不可达（降级正常，通过）、`/readyz`+`/healthz`（通过）、迁移回滚（空库通过，双轨失败 P1-2）、队列与并发指标（800 次并发计数精确，通过） |

## 六、与验收标准的差距

1. **OBS-2 脱敏**：验收要求"span 内容会移除邮箱、`sk-*`、`Authorization` 等凭证片段"——异常事件通道未覆盖（P1-1），Bearer/Basic 凭证未覆盖（P2-2）。**不满足**。
2. **OBS-3 迁移**：表结构符合"仅 token/model、无价格列"，但 Alembic 在默认部署路径下不可用、存量库升级后无法继续迁移（P1-2）。**工程验收不满足**。
3. **OBS-4 接入**：环境变量、占位符、`/readyz` 达标；通用端点语义与文档不一致（P2-4）。**基本满足**。
4. **OBS-6 SLO**：评估/格式化/dry-run 达标；跨进程统计边界未定义（P2-3）。**离线验收满足，部署验收有缺口**。
5. **CI 质量门禁**：测试与覆盖率绿、ruff lint 绿、ruff format 红（P1-3）、锁文件不一致（P2-1）。**门禁未全绿**。

## 七、仍需用户在本地确认（远端无法代验）

1. 真实 Langfuse 实例：单次分析是否可见 `Intent Parser`、`Structured Extraction`、`VLM Position Parser` / `VLM · <model>`，且按 `session.id = job_id`、`symbol` 可过滤为同一 trace。
2. 在 Langfuse 面板实际检查 trace metadata 无明文邮箱/Key —— 注意 P1-1/P2-2 修复后需重验 `exception.*` 事件。
3. `llm_tokens_total` 按 `model`/`symbol` 下钻、删除模型价格后成本隐藏但 token 正常（价格完全依赖 Langfuse 侧配置）。
4. `TA_SLO_ALERTS_ENABLED=1` 下用真实企微/SMTP 通道（`--send`）各触发一次三类告警，并核对 P2-3 的统计范围是否符合预期。
5. 用生产库副本执行一次 `alembic upgrade head`（P1-2 修复后），确认 `alembic_version` 与列状态一致；确认是否需要一次性 `alembic stamp`。
6. Redis 路径（11 个 skip）与 `test_scheduled_queue.py`（2 个 skip）需在具备 Redis 的环境另跑。
7. `AGENTTEAMS_OTEL_ENABLED=0` 回退与容器内存（900m 上限）表现需在真实容器观察 `docker stats` 与 `/healthz.executor_queued`。

## 八、修复建议（按优先级）

1. P1-1：`record_exception` 前对 `str(error)` 统一 `redact`，或改为显式 `span.add_event("exception", {...redacted...})` 且不写 stacktrace 原文；补一条覆盖异常事件的脱敏用例。
2. P1-2：在 `init_db()` 中检测并 `stamp` 当前 head，或让 `_ensure_report_schema` 与 Alembic 互斥（有 `alembic_version` 才补列）；`docker-compose.yml` 增加 `migrate` 一次性服务；补一条"init_db 后 alembic upgrade"的 CI 用例。
3. P1-3：`ruff format` 统一 5 个文件，并把 `trading_graph.py` 换行归一（避免混合 CRLF/LF）。
4. P2-1：重新生成 `uv.lock`（含 `langfuse`/`opentelemetry*`），并在 CI 增加 `uv lock --check`。
5. P2-2：脱敏规则改为覆盖到行尾/引号边界（如 `(?i)(authorization\s*[:=]\s*)(?:basic|bearer)?\s*\S+`），并补 Bearer/Basic 用例。
6. P2-3：SLO 计数落 Redis/DB（按 job 结果持久化后聚合），或明确文档"仅统计调度器进程任务"。
7. P2-4：trace 端点缺省时同样补 `/v1/traces`，与 metrics 对齐。
