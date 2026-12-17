# PR #58 独立质量验证报告（Issue #32 任务状态持久化）

- 仓库：`zhangguanglai/trading_agents`
- PR：`#58` 分支 `ai/issue-32-task-persistence`，head `fd9a336908d3f4b0f63974c6293d3aeb4f5bc4d8`（2 个提交，base `0795c9c`）
- 验证方式：独立检出分支 + 全量 diff 审读 + 后端/前端质量门禁 + 真实 uvicorn 进程实测 + 确定性竞态复现脚本
- 验证时间：2026-12-17

## 一、结论

**不通过。** 存在 2 个 blocker，其中「手动重试 API 真实路径返回 500」已在真实 uvicorn 进程中复现并导致任务进入不可自愈的 `running` 幽灵态；「CAS 抢占失败方被当作成功」使 PR 自述的「多 worker 不双跑」保证不成立。

| 验收标准 | 结论 | 摘要 |
|---|---|---|
| 1. 全生命周期落库，API 可按 job_id 查状态与失败原因 | 基本通过（附 1 个 major） | `GET /v1/jobs/{id}` 已返回 `status/phase/progress/error_code/error_message/retry_*`；但跨进程取消后报告可被迟到的完成写回覆盖 |
| 2. kill 后重启可由队列重新拾起且不产生重复副作用 | **不通过** | 恢复链路实测可用，但存在双跑窗口（blocker-2）与「无租约 running 行永不回收」（minor-1）；重试 500 会留下同进程永不回收的 `running` 行 |
| 3. 超时/失败有明确状态与错误信息，前端可见 | 基本通过（附 1 个 major） | 硬超时会写 `failed + TIMEOUT`，前端有错误横幅与进度条；但可重试失败会让前端停在 `failed` 终态（major-2） |
| 4. 支持手动重试且不重复写入结果 | **不通过** | `POST /v1/jobs/{id}/retry` 真实路径 500（blocker-1）；报告 upsert（复用 `report_id=job_id`）本身是幂等的 |
| 5. 单测覆盖状态机迁移与非法迁移拒绝 | 通过 | `tests/test_job_state.py` 全矩阵 + 8 组非法迁移；`api/job_state.py` 覆盖率 98% |

阻塞项：**2 个 blocker / 3 个 major / 12 个 minor**（明细见第四节）。

## 二、环境与执行说明（含偏差）

| 项目 | 结果 |
|---|---|
| Python | 镜像仅自带 3.13，`uv sync --group dev` 在 3.13/3.12 均因 `baostock>=0.9.1` 对 `python_full_version >= '3.13'` 的 universal 解析失败。**该失败在 `origin/main` 上同样复现（已用 worktree 验证），与 PR 无关。** |
| 替代安装 | `uv venv --python 3.12.14` + `uv pip install -r requirements.txt` + dev 依赖（`pytest/pytest-cov/pytest-timeout/ruff`）+ `alembic/redis/python-multipart`，与 CI 的 Python 3.12 对齐；未改动仓库依赖文件 |
| Node | v22.23.4 / npm 10.9.9（CI 为 Node 24），`npm ci` 成功 |

## 三、执行结果与验收证据

### 3.1 后端门禁

```
$ uv run ruff check .
All checks passed!                     # exit 0
$ uv run ruff format --check .
185 files already formatted            # exit 0
```

```
$ uv run pytest tests/test_job_state.py tests/test_job_persistence.py tests/test_jobs_api.py -q -m "not network"
47 passed, 10 warnings in 13.95s
```

```
$ uv run pytest tests/ -q -m "not network"
293 passed, 13 skipped, 5 xfailed in 24.06s

$ DATABASE_URL=sqlite:///./data/test_tradingagents.db TA_APP_SECRET_KEY=ci-test-secret-key-not-for-production \
  uv run pytest tests/ -q --cov --cov-report=term --cov-fail-under=40 -m "not network"
Required test coverage of 40% reached. Total coverage: 45.16%
293 passed, 13 skipped, 5 xfailed
```

基线对比（`origin/main` worktree，同一 venv）：`246 passed, 13 skipped, 5 xfailed` → PR 新增 47 个测试，无删除、无回归。

新增模块覆盖率（`--cov=api --cov-report=term-missing`）：

| 模块 | 覆盖率 | 主要未覆盖 |
|---|---|---|
| `api/job_state.py` | 98% | 94-95 |
| `api/task_service.py` | 83% | 412-421、489-507、619-637 等 |
| `api/job_repository.py` | 77% | 161、186-188 |
| `api/job_queue.py` | 52% | 145-158（`_loop` 主循环）、34-35、41-42 |

### 3.2 迁移

```
$ DATABASE_URL=sqlite:////tmp/tmp.Gc72gbVwKK/alembic_test.db uv run alembic upgrade head
INFO  Running upgrade  -> b135b0e1c9f4, baseline
INFO  Running upgrade b135b0e1c9f4 -> cee357bfa1ed, add job persistence tables   # exit 0
$ uv run alembic current
cee357bfa1ed (head)
$ uv run alembic check
No new upgrade operations detected.                                              # exit 0
```
空库迁移与模型无漂移；`jobs`、`job_events`（含 `uq_job_events_job_dedupe`）均正确创建，`init_db()` 的 `create_all` 路径同样覆盖新表（测试全绿即为证据）。

### 3.3 前端门禁

```
$ npm ci                        # added 350 packages, exit 0
$ npm run lint                  # 0 errors, 30 warnings, exit 0
$ npx tsc --noEmit              # exit 0
$ npx vitest --run              # 4 files / 26 tests passed, exit 0
```
30 条 lint 警告均为 `react-hooks/*` 既有模式（`ChatCopilotPanel.tsx` 仅 1 条 `react-hooks/refs`），非 error，不阻塞。

### 3.4 逐条验收证据

**AC1 全生命周期落库 + API 查询**
- `api/database.py` 新增 `JobDB`/`JobEventDB`（`jobs.version`、`lease_*`、`params` 快照、`job_events.dedupe_key` 唯一约束）。
- `GET /v1/jobs/{job_id}` → `_status_response`（[api/routers/jobs.py](file:///workspace/trading_agents-w0rp9i06/api/routers/jobs.py#L33-L67)）返回 `status/phase/progress/error_code/error_message/retryable/retry_count/next_retry_at/can_retry`。
- 实测（真实 uvicorn）：`GET /v1/jobs/<id>` → 200，`status:"failed"`, `error:"Connection error: reset by peer"`, `error_code:"NETWORK_ERROR"`。
- 断库后仍可查询：`tests/test_job_persistence.py::test_status_is_persisted_for_api_queries_after_store_loss`（清空 store 后 `_get_job` 回落到 DB）。
- 例外：跨进程取消 → 报告被迟到完成覆盖（major-1）。

**AC2 崩溃恢复、无重复副作用**
- 恢复链路实测（确定性脚本，单写者）：

```
after proc-A claim: running
B requeue (lease valid): []                 # 租约未过期，不抢占
B requeue (lease expired): ['recover-job']  # 租约过期后被 B 重新入队
queue ticks (dispatched counts): (1, 0)     # 同一 tick 与后续 tick 均不重复分派
events: ['job.created','job.running','job.requeued','job.running']
```
- 真实进程恢复：种子 `pending` 任务 + 启动 uvicorn（poll=2s）→ 队列在 2 秒内拾起并执行，最终 `failed` + `error_code=INTERNAL_ERROR`（本机无 LLM Key），`job_events = created/running/failed`。
- 但双跑窗口存在（blocker-2），且 `lease_expires_at IS NULL` 的 `running` 行永不回收（minor-1）。

**AC3 超时/失败状态与错误信息前端可见**
- 硬超时写入结构化错误：[api/analysis_runner.py](file:///workspace/trading_agents-w0rp9i06/api/analysis_runner.py#L253-L294) `status="failed", error_code="TIMEOUT"`；软超时保持 `running + overtime`。
- 前端展示：[ChatCopilotPanel.tsx](file:///workspace/trading_agents-w0rp9i06/frontend/src/components/ChatCopilotPanel.tsx#L957-L1016) 进度条（`phase`+`progress`）与 `role="alert"` 错误/取消横幅（`formatJobError` 输出 `CODE: message`），含 `retry_count/max_retries` 与重试按钮。
- 缺口：可重试失败时前端落 `failed` 终态且不再收到后续 `job.retry`（major-2）。

**AC4 手动重试且不重复结果**
- 幂等性成立：重试复用同一 `job_id` → 报告 `report_id=job_id` upsert（[report_service.py](file:///workspace/trading_agents-w0rp9i06/api/services/report_service.py#L397-L412)），实测两次 `create_report` 仅 1 行；`job_events` 以 `event:version` 去重。
- **API 不可用**：真实 uvicorn 下 `POST /v1/jobs/{id}/retry` → **500**（blocker-1）。

**AC5 状态机单测**
- [tests/test_job_state.py](file:///workspace/trading_agents-w0rp9i06/tests/test_job_state.py#L23-L71)：独立期望表 + 全矩阵断言 + 8 组非法迁移（`pending→completed`、`completed→running`、`cancelled→completed` 等）+ 未知状态拒绝；`job_state.py` 覆盖率 98%。
- 服务层另覆盖：`test_pending_job_cannot_jump_straight_to_completed`、`test_completed_job_cannot_restart`、`test_cancel_is_terminal`。
- 不足：状态机之外的关键并发语义（双跑、重试真实分派）没有测试（见 major-3）。

## 四、缺陷明细

### Blocker

**B1 `POST /v1/jobs/{id}/retry` 真实路径 500（手动重试 API 不可用）**
- 位置：[api/routers/jobs.py#L111-L129](file:///workspace/trading_agents-w0rp9i06/api/routers/jobs.py#L111-L129)（`def retry_job` 为同步路由）→ [api/job_runtime.py#L121-L131](file:///workspace/trading_agents-w0rp9i06/api/job_runtime.py#L121-L131) → [#L86-L118](file:///workspace/trading_agents-w0rp9i06/api/job_runtime.py#L86-L118) → [#L161-L173](file:///workspace/trading_agents-w0rp9i06/api/job_runtime.py#L161-L173) `asyncio.create_task`。
- 复现（真实 uvicorn，非 TestClient 假象）：

```
$ curl -X POST -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8899/v1/jobs/$JOB/retry
500 Internal Server Error
# uvicorn log:
#   api/routers/jobs.py:127 in retry_job
#   api/job_runtime.py:131 in dispatch_job
#   api/job_runtime.py:116 in _dispatch_persisted_job
#   api/job_runtime.py:164 in _create_tracked_task
#   RuntimeError: no running event loop
```
- 期望：200 + `status=pending|running`，任务被重新分派。
- 实际：500；且 `request_retry`→`dispatch_job` 已完成 `claim_job`（pending→running + 写租约），协程从未执行 → 数据库留下 `running` 且无执行体的幽灵行：

```
DB: ('<job>', 'running', 'queued', 0, '20680-839cbad4', '2026-12-17 02:41:34', 1, None)
events: created, running, failed, retry_scheduled, retry, running
```
- 次生影响：`requeue_stale_running` 跳过「自己的租约」（[api/task_service.py#L684-L686](file:///workspace/trading_agents-w0rp9i06/api/task_service.py#L684-L686)），单进程部署（默认 docker 单 worker）下该任务永不回收，且 `GET /v1/jobs/{id}` 因 store 镜像陈旧返回 `pending`，与 DB 的 `running` 不一致。
- 建议：`retry_job` 改为 `async def` 并 `await` 调度；或把「claim + 建 task」放回事件循环线程（`loop.call_soon_threadsafe` / 后台任务）；同时当 `_create_tracked_task` 失败时必须回滚 claim（退回 `pending` 或标 `failed`），不能留下带租约的空跑状态。

**B2 CAS 抢占失败方被当作抢占成功 → 同一任务可双跑**
- 位置：[api/task_service.py#L281-L288](file:///workspace/trading_agents-w0rp9i06/api/task_service.py#L281-L288)：`update_job_cas` 返回 0 后，若 `current.status == target` 直接 `return serialize_job(current)`（视为幂等成功、不抛异常）；[`claim_job`](file:///workspace/trading_agents-w0rp9i06/api/task_service.py#L474-L507) 只看是否抛异常，忽略该返回值 → 返回 `True`。`job_queue.tick` 的 `begin_retry`+`claim_job`（[api/job_queue.py#L112-L136](file:///workspace/trading_agents-w0rp9i06/api/job_queue.py#L112-L136)）与 `POST /retry` 的 `dispatch_job` 都走这条路径。
- 复现（确定性交错，两个 session 先各自读到 `pending,v1` 再依次 CAS）：

```
both read: pending 1 | pending 1
worker-a transition -> running version 2
worker-b transition -> NO EXCEPTION, returns status running version 2
  claim_job treats this as SUCCESS -> two runners start for the same job
final row: running lease_owner worker-a version 2
```
- 期望：抢占失败方得到「未抢到」，不得启动 runner。
- 实际：两个 worker 都为同一 `job_id` 启动 runner → 双份 LLM 费用、双写报告/事件、状态抖动；且 worker-b 的 runner 不带租约，其自身进程在租约到期后会把 worker-a 正在跑的任务再次置为 `pending`，可放大为第三次执行。这直接否证 `api/job_queue.py` 文档字符串的「multiple API workers … without double-running a job」。
- 建议：`update_job_cas`/`_apply_transition` 返回「是否本写入获胜」的显式结果；`claim_job` 仅在获胜时返回 True（严格 CAS：`WHERE status='pending' AND version=:v`，0 行即失败）。补一条并发单测。

### Major

**M1 `cancelled` 不是真终态：迟到的完成写回会覆盖取消结果**
- 位置：取消时 `_mark_report_cancelled` 把报告置 `failed`（[api/task_service.py#L602-L614](file:///workspace/trading_agents-w0rp9i06/api/task_service.py#L602-L614)、[#L752-L760](file:///workspace/trading_agents-w0rp9i06/api/task_service.py#L752-L760)）；但 runner 先写报告再改状态（[api/analysis_runner.py#L792-L840](file:///workspace/trading_agents-w0rp9i06/api/analysis_runner.py#L792-L840)），`create_report` 会把已有报告强行改回 `completed`（[report_service.py#L404-L412](file:///workspace/trading_agents-w0rp9i06/api/services/report_service.py#L404-L412)），而随后的 `status=completed` 转换被拒（`cancelled→completed` 非法）。
- 复现：

```
after cancel: failed
after late completion: completed | error: None | decision: BUY
```
- 期望：取消后不再产生任何写入副作用；报告保持 `failed`。
- 实际：`jobs.status=cancelled` 与 `reports.status=completed` 并存，报告会出现在历史列表里（跨 worker 取消必然触发；同进程取消在「报告已写、状态未写」的窗口内也会触发）。
- 建议：runner 在写报告前检查 `status == running`（或携带 lease/attempt 令牌做条件写），报告写入与状态转换放在同一事务语义内。

**M2 可重试失败让前端停在 `failed` 终态，且服务端已关闭 SSE**
- 位置：服务端 `_stream_job_events` 在 `job.failed` 之后无条件 `done` 并返回（[api/job_runtime.py#L649-L672](file:///workspace/trading_agents-w0rp9i06/api/job_runtime.py#L649-L672)）；前端 `done` 直接关流并 `setIsAnalyzing(false)`（[useSSE.ts#L293-L301](file:///workspace/trading_agents-w0rp9i06/frontend/src/hooks/useSSE.ts#L293-L301)）；`getJobLifecycleUpdate('job.failed')` 对可重试失败仍返回 `runState:'failed'`（[jobLifecycle.ts#L122-L140](file:///workspace/trading_agents-w0rp9i06/frontend/src/utils/jobLifecycle.ts#L122-L140)），且 `handleEvent` 在 switch 之前就已写入 store（`useSSE.ts#L59-L65`）。
- 期望：`retryable=true` 时保持「重试中」并可继续跟踪 `job.retry` / `job.retry_scheduled`。
- 实际：横幅显示「分析失败 + 重试按钮」，SSE 已断开收不到 `job.retry`；用户点重试会命中 409（`pending/running` 不允许重试）或 B1 的 500。`ChatCopilotPanel` 新加的轮询 effect 仅在 `isAnalyzing` 为真时才建 interval，此状态下只刷新一次。
- 建议：服务端仅在「非可重试终态」时 `done`；前端 `retryable` 时保持 `runState='running'` 并对 `next_retry_at` 做倒计时轮询。

**M3 单测把出问题的函数打桩，掩盖 B1**
- 位置：[tests/test_jobs_api.py#L66](file:///workspace/trading_agents-w0rp9i06/tests/test_jobs_api.py#L66) 与 [#L83](file:///workspace/trading_agents-w0rp9i06/tests/test_jobs_api.py#L83) 均 `monkeypatch.setattr("api.routers.jobs.dispatch_job", lambda job_id: True)`，`retry` 端点的真实分派路径（`dispatch_job → _dispatch_persisted_job → create_task`）零覆盖。
- 期望：端点测试至少覆盖一次真实调度（可用事件循环内 TestClient 或断言 task 被创建）。
- 实际：门禁全绿但功能 500，测试给出了错误的信心。

### Minor

1. `running` 行若 `lease_expires_at IS NULL` 永远无法恢复也无法被 claim（`requeue_stale_running` 直接 `continue`，`claim_job` 对 `running` 返回 False）。已复现：`apply_update("stuck-job", status="running")` 后即便过一天 `requeue=[]`、`claim_job=False`。建议把 NULL 租约视为已过期。
2. `apply_update` 对不存在的行且 `fields` 含 `created_at` 时，`create_job_row(**fields)` 与显式 `created_at=now` 冲突 → `TypeError: JobDB() got multiple values for keyword argument 'created_at'`（[task_service.py#L411-L421](file:///workspace/trading_agents-w0rp9i06/api/task_service.py#L411-L421) + [job_repository.py#L112-L131](file:///workspace/trading_agents-w0rp9i06/api/job_repository.py#L112-L131)）；异常被吞并降级为 store-only，任务静默不落库。当前调用方未触发，属埋雷。
3. 重复 `cancel` 会写第二条 `job.cancelled`（实测 `['job.created','job.running','job.cancelled','job.cancelled']`），与 `test_cancel_is_terminal` 注释「idempotent」及模块「事件幂等」声明不符：`_apply_transition` 对同状态不做短路，仍 `version+1` 并写新 dedupe key。
4. 重试/恢复后 `phase/progress` 未重置（`_apply_transition` 取 `row.phase`），在新 runner 写 `initializing/5` 之前 UI 会短暂回显上一轮的 90% 等。
5. `_stream_job_events` 只在 `job.completed/job.failed` 收尾，`job.cancelled` 不发 `done` → 服务端生成器与 EventSource 悬挂（前端 `job.cancelled` 分支也不 close）。
6. `classify_error` 未覆盖「Missing credentials」，实测被归类为 `INTERNAL_ERROR`（[api/job_state.py#L154-L183](file:///workspace/trading_agents-w0rp9i06/api/job_state.py#L154-L183)）；这类配置问题应是 `AUTH_INVALID`，UI 上无法区分配置错误。
7. `can_retry` 只看状态不看 `params`（[job_repository.py#L103](file:///workspace/trading_agents-w0rp9i06/api/job_repository.py#L103)、[routers/jobs.py#L60](file:///workspace/trading_agents-w0rp9i06/api/routers/jobs.py#L60)）：无快照的失败任务前端显示「可重试」，点击得到 409。
8. 新增 env（`TA_JOB_LEASE_SECONDS`、`TA_JOB_MAX_RETRIES`、`TA_JOB_RETRY_BASE_SECONDS/MAX`、`TA_JOB_QUEUE_POLL_SECONDS/BATCH_SIZE`、`TA_JOB_OWNER`）未写入 `guide/configuration.md` 与 `.env.example`；其中 `TA_JOB_OWNER` 若在多容器里配成相同值，会让互相的租约永不回收（无文档提醒）。
9. `params` 原样保存整个 `AnalyzeRequest`（含客户端可任意填写的 `config_overrides`），虽然 `_build_runtime_config` 有 allowlist，但落库快照没有归一化/脱敏，客户端塞入 `api_key` 会被明文持久化。建议快照阶段就按 allowlist 裁剪。
10. 前端没有 cancel 调用点（`api.ts` 只加了 `retryJob`），`job.cancelled`/`cancelled` 的 UI 分支实际只能由外部 API 触发。
11. 迁移未为队列热路径 `(status, next_retry_at)` 建复合索引；`jobs` 主键又建了 `ix_jobs_id` 冗余索引。
12. `AnalyzeResponse.status` 与 `BatchScheduledTriggerJob.status` 的 `Literal` 仍不含 `"cancelled"`（[api/schemas.py#L61](file:///workspace/trading_agents-w0rp9i06/api/schemas.py#L61)、[#L70](file:///workspace/trading_agents-w0rp9i06/api/schemas.py#L70)），与 `JobStatusResponse` 已扩展的状态集合（#L86）不一致（dry_run 被取消时会 500）。

## 五、范围与安全

- **范围**：改动集中在 job 持久化（`job_state/job_repository/task_service/job_queue/job_runtime`、`routers/jobs.py`、`schemas.py`、`database.py`、迁移、3 个测试文件）与前端生命周期展示；`routers/analyze.py`、`routers/scheduled.py`、`analysis_runner.py` 的改动都是「改为走 task_service + 复用 job_id 快照」的适配。**未涉及 #40 多租户配额、#41 定时任务语义、分布式 Worker**，无越界功能。
- **密钥/敏感信息**：diff 中无任何真实密钥（全量 `git diff` 正则扫描仅命中测试内 `create_access_token` 局部变量）；`.env`、`data/`、`uploads/` 未改动。唯一相关风险是 minor-9 的「快照未脱敏」。
- 未修改任何代码、未合并 PR、未改 Issue 标签；本地仅在 `review/issue-32` 分支上只读验证（工作区 `git status` 干净）。

## 六、建议修复顺序

1. B1：`retry_job` 走事件循环调度 + 调度失败必须回滚 claim（否则幽灵 `running`）。
2. B2：把 CAS 结果显式暴露给 `claim_job`/`begin_retry`，严格失败即放弃；补并发测试。
3. M3：为 `POST /retry`、`POST /cancel` 增加不打桩 `dispatch_job` 的集成测试。
4. M1：报告写入加「状态/尝试令牌」条件，取消后禁止任何写回。
5. M2：SSE 终止条件改为「真正终态」，前端 `retryable` 保持 running 并轮询 `next_retry_at`。
6. Minor 1/3/6/7 属于低成本高收益（NULL 租约视为过期、同状态短路、错误码补 `Missing credentials`、`can_retry` 结合 `params`）。

## 七、PR 评论正文（环境变量 `TEAM_MCP_...` 不存在、`gh` 未登录，未能代发，请协调方粘贴）

> ## 独立质量验证结论：**不通过**（2 blocker / 3 major / 12 minor）
>
> 已检出 `ai/issue-32-task-persistence`（`fd9a336`）逐文件审读，并在本地跑完 ruff、pytest（含 coverage 门禁）、alembic、npm lint/tsc/vitest，另用真实 uvicorn 进程与确定性竞态脚本做了补充验证。状态机设计、事件去重、报告 upsert、崩溃恢复主链路都做得不错，但有两个必须修复的问题。
>
> ### Blockers
> 1. **`POST /v1/jobs/{id}/retry` 真实路径 500。** `retry_job` 是同步路由（`api/routers/jobs.py#L111`），经 `dispatch_job → _dispatch_persisted_job → _create_tracked_task` 在 Starlette 线程池里调用 `asyncio.create_task`，抛 `RuntimeError: no running event loop`。真实 uvicorn 上实测 500，且 `claim_job` 已把任务改成 `running` 并写入租约，协程从未启动 → 幽灵 `running` 行；`requeue_stale_running` 又跳过「自己的租约」，单进程部署下永不回收（实测 DB: `status=running, lease_owner=<本进程>`，`GET` 却返回 `pending`）。`tests/test_jobs_api.py#L66/L83` 把 `dispatch_job` 打桩，正好绕过了这条路径。
> 2. **CAS 抢占失败方被当作成功，同一任务可双跑。** `_apply_transition`（`api/task_service.py#L281-L288`）在 CAS 影响 0 行且当前状态恰为目标状态时直接返回成功视图而不抛异常，`claim_job` 忽略该返回并 `return True`。确定性交错复现：两个 worker 同时读到 `pending,v1`，A 获胜，B 也返回「成功」并各自启动 runner。这与 `job_queue.py` 文档里「多 worker 不双跑」的承诺冲突，也不满足 Issue #32「不产生重复副作用」。建议让 `update_job_cas` 返回胜负、`claim_job` 严格 `WHERE status='pending' AND version=:v`，0 行即放弃，并补并发测试。
>
> ### Major
> 3. **`cancelled` 不是真终态。** 跨进程取消后，另一个 worker 先写报告再改状态：`create_report` 会把已标记 `failed` 的报告改回 `completed`（实测 `after cancel: failed` → `after late completion: completed`），而 `cancelled→completed` 的转换被拒，结果 `jobs.status=cancelled` 与 `reports.status=completed` 并存。报告写入应带状态/尝试令牌做条件写。
> 4. **可重试失败会让前端停在 failed。** 服务端在 `job.failed` 后无条件发 `done` 并关闭 SSE（`api/job_runtime.py#L660`），前端 `done` 关流且 `job.failed` 的 lifecycle update 恒为 `runState:'failed'`，于是自动重试期间显示「分析失败 + 重试」，收不到 `job.retry`，用户点重试还会 409。
> 5. **测试给不出信号**：`retry` 端点把唯一出问题的函数打桩，建议补不打桩的集成测试。
>
> ### Minor（摘要，可按需展开）
> NULL 租约的 `running` 行永不恢复/永不 claim；`apply_update` 传 `created_at` 会 `TypeError` 并静默降级为 store-only；重复 cancel 写两条 `job.cancelled`（与「事件幂等」声明不符）；重试后 phase/progress 未重置；`job.cancelled` 不发 `done` 导致连接悬挂；`Missing credentials` 被归为 `INTERNAL_ERROR`；`can_retry` 未结合 `params`（无快照也显示可重试）；新增 `TA_JOB_*` env 未进 `guide/configuration.md`/`.env.example`；`params` 快照未按 allowlist 脱敏；前端无 cancel 调用点；`(status,next_retry_at)` 缺索引；`AnalyzeResponse.status`/`BatchScheduledTriggerJob.status` 未含 `cancelled`。
>
> ### 门禁与环境说明
> `ruff check`/`ruff format --check` 通过；`pytest tests/ -q -m "not network"` 293 passed（main 基线 246，无回归），覆盖率 45.16% ≥ 40%；临时 sqlite 上 `alembic upgrade head` + `alembic check` 通过（`cee357bfa1ed`）；前端 `npm run lint` 0 error、`tsc --noEmit` 通过、`vitest` 26 passed。注意：本机 `uv sync --group dev` 因 `baostock>=0.9.1` 在 `python>=3.13` 的 universal 解析失败，`origin/main` 同样复现，与本 PR 无关，已改用 Python 3.12 + `uv pip install` 等价环境。
>
> 另：范围核对通过，未夹带 #40/#41/分布式 Worker 改动，diff 中无密钥。
