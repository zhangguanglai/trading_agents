# LangGraph checkpoint 持久化（Issue #33）

`TradingAgentsGraph` 原先编译在类级 `MemorySaver` 上：checkpoint 只存在于进程内存，进程重启或第二个实例都看不到，任务中断只能从头重跑（重复计费）。
现在 checkpointer 由 `tradingagents/graph/checkpointing.py` 按环境解析，落到真实存储。

## 1. 契约

| 项 | 取值 |
|---|---|
| 存储键 | `thread_id = job_id`（与 `jobs` 表主键、Langfuse trace 名一致） |
| 主路径 | `TA_CHECKPOINT_POSTGRES_URL`（未设置时复用 `postgresql://` 开头的 `DATABASE_URL`）→ `PostgresSaver` / `AsyncPostgresSaver` |
| 过渡路径 | `SqliteSaver` / `AsyncSqliteSaver` + WAL |
| 恢复入口 | `api/analysis_runner.py`：检测到该 `thread_id` 还有未执行节点时，以 `None` 输入续跑 |
| 历史节点 | `GET /v1/jobs/{job_id}/checkpoints`（按 `job_id` 列出 checkpoint 历史） |
| schema 管理 | `scripts/checkpoint_schema.py`（init / upgrade / status / drop） |

## 2. 配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `TA_CHECKPOINT_BACKEND` | `auto` | `auto` / `postgres` / `sqlite` / `memory` |
| `TA_CHECKPOINT_POSTGRES_URL` | 空 | 留空时若 `DATABASE_URL` 是 `postgresql://` 则复用 |
| `TA_CHECKPOINT_SQLITE_PATH` | `data/checkpoints.sqlite` | SQLite 必须在共享卷上才能跨容器可见 |
| `TA_CHECKPOINT_WAL` | `1` | SQLite WAL 开关；只有共享存储不支持 `-wal/-shm` 时才关闭 |

解析规则：

- `auto`：有 Postgres URL **且** `langgraph-checkpoint-postgres`（含 `psycopg`）可导入 → Postgres；没有 URL → SQLite。
- `auto` 下**配置了 Postgres URL 但缺可选包**：不再静默回落 SQLite，而是抛 `CheckpointConfigurationError` 让启动失败。原因：多主机部署下静默回落会让「多实例共享可见」失效却不报警；若确实只要单机 SQLite，请显式设置 `TA_CHECKPOINT_BACKEND=sqlite`。
- 显式 `postgres`：URL 或可选包缺失时抛 `CheckpointConfigurationError`。
- 显式 `sqlite`：路径不可写时抛错。
- `memory`：仅显式指定才会使用，日志会给出「重启即丢失」告警。

## 3. 为什么本期退回 SQLite + WAL

目标方案是 `PostgresSaver`，本仓库运行环境不满足前置条件：

- `pyproject.toml` 未声明 `langgraph-checkpoint-postgres`（连带 `psycopg`），当前环境实测 `import langgraph.checkpoint.postgres` 失败；
- 部署默认 `DATABASE_URL=sqlite:///./tradingagents.db`，没有可用的 Postgres 实例；
- 引入可选依赖需要改锁文件与部署镜像，超出 #33 的范围。

因此本期默认 `sqlite` + WAL，并保留完整的 Postgres 代码路径（懒加载）。**退回条件**：单机/单挂载卷部署，且不要求跨主机共享 checkpoint。

SQLite + WAL 已满足验收：落库、跨进程可见（同一文件）、崩溃续跑、schema 可回滚；其局限是**不能跨主机共享**（同一台机器上的多进程/多容器共享同一卷仍然可以）。

## 4. 切换到 Postgres

1. 安装可选依赖：`uv pip install langgraph-checkpoint-postgres psycopg[binary]`（或在镜像中加依赖）。
2. 配置 `TA_CHECKPOINT_POSTGRES_URL=postgresql://user:pass@host:5432/tradingagents`，并把 `TA_CHECKPOINT_BACKEND` 设为 `postgres`（或保留 `auto`）。
3. 初始化 schema：`uv run python scripts/checkpoint_schema.py init --backend postgres`。
4. 重启 API/调度器；`describe_checkpointer()` 日志中的 `backend` 应为 `postgres`。
5. 旧 SQLite checkpoint 不迁移：进行中的任务会从头再跑一次（业务状态以 `jobs`/`reports` 表为准）。

## 5. Schema 生命周期

```bash
uv run python scripts/checkpoint_schema.py status     # 表是否存在 / schema_version / checkpoint 行数
uv run python scripts/checkpoint_schema.py init       # 建表（幂等）+ 写入 checkpoint_meta
uv run python scripts/checkpoint_schema.py upgrade    # 结构升级入口（当前等同 init）
uv run python scripts/checkpoint_schema.py drop --yes # 回滚：删除 checkpoints/writes/checkpoint_meta
```

- checkpoint 表的 DDL 由 LangGraph saver 拥有（`setup()`）；脚本只负责显式初始化与回滚，避免与库内部结构漂移。
- `checkpoint_meta` 记录 `schema_version`、`backend`、`langgraph_checkpoint_version`。结构变更时提升 `CHECKPOINT_SCHEMA_VERSION`，旧版本数据仍在原表，可先 `status` 核对再决定是否 `drop`。
- 运行时首次写入也会调用 saver 的 `setup()`，因此脚本不是启动前置条件；它用于变更环境、灰度与回滚。

## 6. 续跑语义

- 写入持久性：`propagator.get_graph_args()` 统一传 `durability="sync"`，`invoke/stream` 与 `ainvoke/astream` 都在进入下一节点前把 checkpoint 落盘；LangGraph 默认的 `"async"` 会在后台写，SIGKILL 会丢掉最后一个已完成节点。
- 只有「还有未执行节点」的 thread 才会被恢复（`snapshot.next` 非空）。已完成的 thread 视为新的一轮，仍使用 `create_initial_state`。
- 恢复时以 `None` 作为图输入，LangGraph 从最后一个 checkpoint 继续：已完成的 Agent 不会重跑，正在执行时崩溃的节点会重跑（必须如此）。
- 重试已完成的同一 `job_id` 时会先清理旧 thread（`adiscard_thread`），否则 `operator.add` 类通道会重复累加上一轮结果。
- 续跑会推送 `job.resumed` SSE 事件，日志带 `[Checkpoint] ... resuming ...`，便于与 `job_events` 对齐。
- 存储读失败（例如数据库短暂不可用）按保守策略降级为「不续跑、按新任务执行」，不会让新任务启动即失败。
- Langfuse trace 不是恢复点：它用于分析调用链，业务状态真相仍是 checkpoint + `jobs` 表（见 #35）。

## 7. 降级与运维

- 配置了 Postgres URL 但缺 `langgraph-checkpoint-postgres`：启动即失败（见第 2 节），避免多主机下静默退化为单机 SQLite。
- `auto` 模式下 SQLite 路径不可写：记 error 日志并退回 `MemorySaver`，任务仍可跑但**中断不可续跑**。
- 多实例使用 SQLite 时，所有实例必须指向同一文件（共享卷）并保持 WAL 开启；跨主机请切 Postgres。
- 进程退出：API 在 lifespan shutdown 中调用 `areset_checkpointer()` 关闭 async saver；同步退出路径（测试/批处理）可调用 `reset_checkpointer()`。aiosqlite 的工作线程非 daemon，不关闭会导致进程退出挂起。
- checkpoint 会随任务累积，可按需清理：`scripts/checkpoint_schema.py drop --yes` 会清空全部历史（谨慎用于生产）。
