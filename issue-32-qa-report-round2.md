# PR #59 第二轮独立质量验证（Issue #32 修复轮）

- 仓库：`zhangguanglai/trading_agents`
- PR：`#59` 分支 `ai/issue-32-fix-persistence`，head `64068fd1f6a7bfdb5e00de40b63c9fc782490372`
- 提交：`36ffba0` fix(jobs)（B1/B2/M1/M2/M3 + minor）、`64068fd` fix(frontend)（M2 前端 + 取消入口）
- base：`ecffc8c`（= 当前 main，含已合并的 PR #58）
- 上一轮报告：`/trae/shared/agv2_e64e495079a7e2074ce23d27daab414b742d411e/issue32/qa-report.md`（2 blocker / 3 major / 12 minor）
- 验证时间：2026-12-17

## 一、结论

**通过（5/5 阻塞与主要项已真实修复，12/12 minor 已处理）。** 未发现新的 blocker / major；新增 6 条 minor 级遗留项（均为并发窗口、日志与维护性问题，不阻塞合并）。

| 项 | 复验结论 | 手段 |
|---|---|---|
| B1 retry 500 / 幽灵 running | **已修复** | 真实 uvicorn：`POST /v1/jobs/{id}/retry` → **200**，任务真实执行、无幽灵态 |
| B2 CAS 双跑 | **已修复** | 确定性交错 + 6 线程真实并发：仅 1 个 winner，1 条 `job.running` |
| M1 cancelled 被迟到完成覆盖 | **已修复** | 取消后守卫抛 `_JobNoLongerRunning`，报告保持 `failed`，迟到 completed 被拒 |
| M2 可重试失败前端终态/SSE 关闭 | **已修复** | 判定函数 + 存储订阅 + 前端 lifecycle 三处一致，重试期间流不关闭 |
| M3 测试打桩掩盖真实路径 | **已修复** | 新增不打桩 `dispatch_job` 的端点测试 |

## 二、门禁结果（全部通过）

```
$ uv run ruff check .
All checks passed!                                   # exit 0
$ uv run ruff format --check .
186 files already formatted                          # exit 0

$ DATABASE_URL=sqlite:///./data/test_tradingagents.db TA_APP_SECRET_KEY=... \
  uv run pytest tests/ -q --cov --cov-report=term --cov-fail-under=40 -m "not network"
Required test coverage of 40% reached. Total coverage: 46.54%
312 passed, 13 skipped, 5 xfailed in 42.51s        # 上轮 293 passed（+19），无回归

$ uv run pytest tests/test_job_state.py tests/test_job_persistence.py tests/test_jobs_api.py -q -m "not network"
66 passed                                            # 上轮 47（+19）

$ DATABASE_URL=sqlite:///<tmp>/alembic.db uv run alembic upgrade head
  -> b135b0e1c9f4 baseline -> cee357bfa1ed add job persistence tables -> dd563e476e5b index jobs status next_retry_at   # exit 0
$ uv run alembic current      -> dd563e476e5b (head)
$ uv run alembic check        -> No new upgrade operations detected.                                                 # exit 0
索引核对: ['ix_jobs_status_next_retry_at','ix_jobs_user_id','ix_jobs_status','ix_jobs_lease_owner', pk]；ix_jobs_id 已删除

$ cd frontend && npm ci        # OK
$ npm run lint                 # 0 errors, 30 warnings (既有 react-hooks 模式), exit 0
$ npx tsc --noEmit             # exit 0
$ npx vitest --run             # 4 files / 28 tests passed (上轮 26，+2), exit 0
$ npm run build                # ✓ built in 877ms, exit 0（仅有既有 chunk >500kB 提示）
```

环境说明：本沙箱初始无 `.venv`，`uv sync --group dev` 仍因 `baostock>=0.9.1` 对 `python>=3.13` 的 universal 解析失败（`origin/main` 同样复现，与 PR 无关），已用 CPython 3.12.14 + `uv pip install -r requirements.txt` + dev 依赖搭建等价环境（与 CI Python 3.12 一致）。本轮 diff 未改 `pyproject.toml`/`uv.lock`。

## 三、B1 复验：手动重试端点

修复点：`api/routers/jobs.py#L111-L150` 改为 `async def retry_job`；`api/job_runtime.py#L58-L76` 新增 `_schedule_coro`（无事件循环时返回 False 不抛）；`#L85-L99`、`#L137-L160` 在调度失败时 `task_service.release_claim()`（`api/task_service.py#L831-L865`）把行退回 `pending`；`claim_job` 异常改为 fail-closed 返回 False（`api/task_service.py#L575-L600`）。

真实 uvicorn（8897 端口，独立 sqlite）实测：

```
$ curl -X POST -H "Authorization: Bearer <token>" http://127.0.0.1:8897/v1/jobs/<job>/retry
HTTP 200
{"job_id":"18d38a9f...","status":"running","started_at":"2026-12-17T03:11:46.665579+00:00",...}

6 秒后 GET /v1/jobs/<job>：
{'status': 'failed', 'error_code': 'AUTH_INVALID', 'error_message': 'OpenAIError: Missing credentials...',
 'retry_count': 1, 'phase': 'initializing', 'progress': 5}

uvicorn 日志中 RuntimeError / no running event loop 出现次数：0
DB 检查：无带租约的空跑行（任务真实执行到初始化后因缺 Key 失败）
```

对照上轮同一测试：`HTTP 500` + DB 留下 `running` 幽灵行（`lease_owner=20680-...`）。本轮已消除。

加强验证（快速轮询制造与队列竞争，10 次重试）：`TA_JOB_QUEUE_POLL_SECONDS=0.05`，10 个 failed 任务逐一重试 → **10/10 返回 200 `running`**，日志无 `database is locked`、无 `no running event loop`。

## 四、B2 复验：CAS 排他 / 不双跑

修复点：`_apply_transition` 返回 `(view, won)`（`api/task_service.py#L283-L300`，同状态短路 `#L296-L299`；CAS 落败且当前状态已是目标 → `won=False` `#L360-L368`）；`claim_job` 以 `won` 为唯一判据（`#L575-L600`），`begin_retry`/`request_retry`/`cancel_job`/`requeue_stale_running` 均处理 `won`。

复现脚本（与上轮同一确定性交错）：

```
=== B2a: deterministic stale-read interleaving ===
won_a: True | won_b: False
lease_owner: worker-a
job.running events: 1

=== B2b: real concurrent claim_job from 6 threads ===
claims: [(0, True), (1, False), (2, False), (3, False), (4, False), (5, False)]
winner count: 1
final owner: w0
job.running events: 1
```

对照上轮：`worker-b transition -> NO EXCEPTION ... two runners start for the same job`。本轮 6 线程真实并发只产生 1 个 winner、1 条 `job.running` 事件，双跑窗口关闭。新增单测：`tests/test_job_persistence.py::test_cas_transition_reports_single_winner`、`::test_claim_job_is_exclusive_per_pending_row`。

## 五、M1 复验：cancelled 终态不可被迟到完成覆盖

修复点：`api/analysis_runner.py#L341-L360` 新增 `_JobNoLongerRunning` 与 `_assert_job_running_sync`（状态必须为 `running` 且 `lease_owner ∈ (None, 本进程)`，即把租约当 attempt token）；`#L825-L830`、`#L1111-L1116` 在写报告前判定；`_save_report_or_raise` 透传该异常而不误判为保存失败；完成状态转换 `#L1151-L1165` 捕获 `InvalidJobTransition` 丢弃迟到完成。

实测（独立脚本）：

```
job: cancelled
report after cancel: failed
guard raised: _JobNoLongerRunning -> job late-job is cancelled; skipping report write
late completed rejected: cannot transition job late-job from 'cancelled' to 'completed'
report after late completion attempt: failed
is_job_running(cancelled): False

=== M1b: lease taken over by another worker ===
guard raised: job takeover-job was taken over by proc-B; skipping report write
is_job_running(owner=proc-A): False
```

对照上轮：`after cancel: failed` → `after late completion: completed`。本轮报告不再被复活，且被其他进程接管的 runner 也无法写入。新增单测：`test_cancel_blocks_late_report_write`、`test_save_report_guard_propagates_aborted_write`。

## 六、M2 复验：可重试失败的 SSE / 前端状态

修复点（三处一致）：

- 服务端终止判定：`api/job_runtime.py#L684-L700` `_is_terminal_stream_event`（`job.completed`/`job.cancelled` 终止；`job.failed` 仅在 `retryable` 为假时终止，缺省回落到持久化行），`#L703-L714` 改用该判定。
- store 层：`api/job_store.py#L18-L38` `_is_terminal_job_event`/`_is_terminal_job_state`（可重试失败仍可流式），`InMemoryJobStore.subscribe` 与 `RedisJobStore.subscribe`（`api/job_store_redis.py#L17-L33`、`#L157-L170`）复用同一判定；`cancelled` 已纳入终态。
- 前端：`frontend/src/utils/jobLifecycle.ts#L138-L152` 可重试失败 → `{isAnalyzing: true, runState: 'running'}`，非可重试 → `failed`；`useSSE.ts#L141-L152` 记录 `retryPendingRef`，`#L305-L315` 若仍收到 `done` 则重连而非判死；`ChatCopilotPanel.tsx` 增加重试倒计时（`retryDeadline` + 每秒刷新）与 `displayedOvertimeNotice`。

实测：

```
predicate job.failed retryable=True  -> False   (流保持)
predicate job.failed retryable=False -> True
predicate job.cancelled              -> True
store subscribe: job.failed → ping（保持） → job.cancelled → StopAsyncIteration（关闭）
```

前端单测新增并通过：`keeps a retryable failure running and waits for the automatic retry`、`still terminates a non-retryable failure`（vitest 28 passed）。

## 七、M3 复验：测试不再掩盖真实路径

新增 `tests/test_jobs_api.py::test_retry_endpoint_dispatches_on_a_real_event_loop`（`#L102-L128`）：只替换 `api.main._run_job` 协程，`dispatch_job`/`enqueue_job` 走生产实现，断言 `HTTP 200`、`status=running`、runner 实际被调用且最终 `completed`。原来的打桩用例保留但不再是唯一覆盖。

## 八、12 个 minor 处理情况（12/12 已处理）

| # | 上轮问题 | 本轮处理 | 复验证据 |
|---|---|---|---|
| 1 | NULL 租约 running 行永不恢复 | `requeue_stale_running` 把 NULL 视为过期（`api/task_service.py#L779-L788`） | `test_running_without_lease_is_recoverable`；行被成功 requeue |
| 2 | `apply_update` + `created_at` 触发 TypeError | 先 `pop("created_at")` 再传（`#L488-L500`） | `test_apply_update_bootstrap_accepts_created_at` |
| 3 | 重复 cancel 写两条事件 | 同状态短路 + `cancel_job` 提前返回（`#L296-L299`、`#L700-L712`） | 实测：`versions 3 3`、`job.cancelled events: 1`；`test_repeated_cancel_writes_one_event` |
| 4 | 重试后 phase/progress 未重置 | PENDING 转换重置为 `queued/0`（`#L348-L355`） | 实测：`before {failed, risk_assessment, 90}` → `after {pending, queued, 0}`；`test_retry_resets_phase_and_progress` |
| 5 | `job.cancelled` 不发 done / 连接悬挂 | 终止判定含 `job.cancelled`（runtime + 内存/Redis store） | 订阅探测：cancel 后 `StopAsyncIteration` |
| 6 | `Missing credentials` 归为 INTERNAL_ERROR | 判定表加入该模式（`api/job_state.py#L159`） | 真实 uvicorn 实测 `error_code=AUTH_INVALID` |
| 7 | `can_retry` 未结合 params | `serialize_job` 要求 `params` 非空（`api/job_repository.py#L103-L104`），路由不再强制 True（`api/routers/jobs.py#L60`） | 实测无快照失败任务 `can_retry: False`；`test_can_retry_requires_parameter_snapshot` |
| 8 | 新 env 未文档化 | `.env.example` + `guide/configuration.md` 新增 7 个 `TA_JOB_*`（含 `TA_JOB_OWNER` 说明） | diff 已核对 |
| 9 | params 快照未脱敏 | 新增 `sanitize_job_params`（allowlist + 递归剥离 secret 键，`api/task_service.py#L169-L235`） | 实测存储为 `{'request': {'symbol': 'X', 'config_overrides': {'llm_provider': 'openai'}}}`，`api_key`/`token` 均被剥离；`test_parameter_snapshot_is_allowlisted_and_scrubbed` |
| 10 | 前端无取消入口 | `handleCancelJob` + 确认弹窗 + `api.cancelJob`（`frontend/src/services/api.ts#L85-L89`） | 前端 diff + build/vitest 通过 |
| 11 | 缺 `(status,next_retry_at)` 索引、`ix_jobs_id` 冗余 | 模型加复合索引并移除 `id` 索引；迁移 `dd563e476e5b` | `alembic upgrade/check` + `pragma index_list` + `test_jobs_table_indexes` |
| 12 | `AnalyzeResponse`/`BatchScheduledTriggerJob` 缺 `cancelled` | 两个 Literal 补齐（`api/schemas.py#L58-L71`） | `test_schema_literals_accept_cancelled` |

## 九、新增/遗留缺陷（均为 minor，无 blocker/major）

**N1（minor）retry 端点与持久队列竞争时可能返回误报 409**
- 位置：`api/routers/jobs.py#L130-L136` + `api/job_runtime.py#L162-L169`。
- 机制：`request_retry` 提交 `pending` 后、`dispatch_job` 抢占前，若持久队列 tick（默认 5s，可配置更小）先 `claim` 成功，则 `dispatch_job` 的 `claim_job` 返回 False → 端点返回 `409 任务重新分派失败`，但任务实际上已在运行。
- 复现：理论上按上述时序；本轮以 `TA_JOB_QUEUE_POLL_SECONDS=0.05` 连续 10 次重试**未复现**（10/10 均 200）。
- 期望：分派失败后回读状态，`running/pending` 时返回 200；仅真正的快照缺失/状态非法才 409。实际：直接 409。

**N2（minor）M1 守卫是 check-then-write，仍存在微秒级窗口**
- 位置：`api/analysis_runner.py#L341-L360`（`_assert_job_running_sync`）与 `#L1119-L1144`（随后 `create_report` + `commit`）。
- 机制：取消在「守卫读取 running」与「报告 commit」之间提交时，报告仍可能被写成 `completed`；另 `#L409` 的 `update_report_partial(status="running")` 若与取消几乎同时发生，可把已置 `failed` 的报告短暂改回 `running`（依赖 `recover_stale_active_reports` 兜底）。
- 期望：把「状态校验 + 报告写入」合并为单事务条件写（`UPDATE ... WHERE status='running'`）或行锁。实际：两段式，窗口已从「整个分析时长」缩到微秒级。

**N3（minor）被取消时的日志误报**
- 位置：`api/analysis_runner.py#L1139-L1150`：`_JobNoLongerRunning` 先被通用 `except Exception` 记为 `Failed to finalize report (DB save error)` 并 re-raise，随后 `#L1183-L1185` 再记一次正常日志。功能无误，但排障时会误读为数据库错误。建议先 `except _JobNoLongerRunning: raise`。

**N4（minor）数据库不可用时降级路径不再执行任务**
- 位置：`api/job_runtime.py#L78-L99`（`enqueue_job` 捕获异常 → `claimed=False`）+ `api/task_service.py#L596-L600`（`claim_job` fail-closed）。
- 实测：DB 抛错时 `create_job` 仍以 store-only 返回 `pending`，但 `enqueue_job -> False`，任务永不执行，接口仍返回 200 `pending`（上轮该路径会直接跑）。
- 评估：fail-closed 对 B2 是正确的取舍，但既然 `create_job` 保留了 store-only 降级，建议在「行不存在/DB 不可用」与「CAS 失败」之间区分，或返回 503，避免用户看到永远 pending 的任务。

**N5（minor，可维护性）快照 allowlist 与 `AnalyzeRequest` 字段清单重复**
- 位置：`api/task_service.py#L169-L205`。当前 18 个字段与 `AnalyzeRequest` 完全一致（已逐项核对），但未来新增请求字段会被静默丢弃，重试时用默认值重建。建议加一条「集合相等」单测（`set(_REQUEST_SNAPSHOT_KEYS) == set(AnalyzeRequest.model_fields)`）。

**N6（minor）前端未处理 `job.requeued`**
- `release_claim`/崩溃恢复会 `publish_event("job.requeued")`，但 `useSSE.ts#L272-L290` 的事件白名单与 `getJobLifecycleUpdate` 均未包含它，用户侧无「任务已重新排队」提示（仅日志）。低影响。

**观察（未计入缺陷）**：多任务探测中 `begin_retry` 曾返回一次 `None`；随后 20 次连续循环均返回正常（0/20 失败），且即便发生，行仍为 `failed` 且 `next_retry_at` 已到期，下一 tick 会自愈，未按缺陷计。

## 十、范围与安全

- 变更文件 21 个：`api/*`（task_service/job_runtime/job_repository/job_state/routers/jobs/schemas/database/analysis_runner/job_store/job_store_redis）、`migrations/versions/dd563e476e5b_*`、3 个测试文件、`frontend/src/{components,hooks,services,utils}`、`.env.example`、`guide/configuration.md`。
- **未涉及 #40 多租户配额、#41 定时任务语义、分布式 Worker**；`job_store_redis.py` 的改动仅为 SSE 终止语义与内存实现保持一致，无新增队列/Worker 架构。
- 新增代码中无密钥：对全部新增行做 `sk-/ghp_/AKIA/PRIVATE KEY` 扫描无命中；敏感快照改为 allowlist + 递归剥离（minor-9 的修复本身即为安全增强）。
- 未修改代码、未合并 PR、未改动 Issue 标签；本地在 `review/issue-32-fix` 分支只读验证，工作区 `git status` 干净（仅本报告文件）。

## 十一、PR 评论正文（`TEAM_MCP_...` 不存在、`gh` 未登录，未能代发，请协调方粘贴）

> ## 第二轮独立质量验证：**通过** ✅
>
> 已在 `ai/issue-32-fix-persistence`（`64068fd`）上重新验证 PR #58 遗留的 2 blocker / 3 major / 12 minor，全部真实修复（不只看代码），未发现新的 blocker/major。
>
> ### 阻塞与主要项复验
> 1. **B1 retry 500 / 幽灵 running（已修复）**：`retry_job` 改为 `async def`，并新增 `_schedule_coro` + `release_claim`。真实 uvicorn 实测 `POST /v1/jobs/{id}/retry` → **200 `running`**，任务真实执行（本机无 Key，最终 `failed` + `error_code=AUTH_INVALID`），日志 0 次 `no running event loop`，DB 无带租约的空跑行。在 `TA_JOB_QUEUE_POLL_SECONDS=0.05` 下连续 10 次重试 10/10 返回 200，无 SQLite 锁错误。
> 2. **B2 CAS 双跑（已修复）**：`_apply_transition` 返回 `(view, won)`，`claim_job` 以 `won` 为准并 fail-closed。同一确定性交错复现：`won_a=True / won_b=False`；6 线程真实并发 `claim_job` 仅 1 个 winner、1 条 `job.running`。
> 3. **M1 cancelled 被迟到完成覆盖（已修复）**：新增 `_JobNoLongerRunning` 守卫（状态必须 running 且租约属于本进程）。实测取消后守卫抛错、报告保持 `failed`、迟到 `completed` 被 `cancelled→completed` 非法转换拒绝；租约被其他进程接管时同样拒绝写入。
> 4. **M2 可重试失败的 SSE/前端（已修复）**：服务端 `_is_terminal_stream_event`、内存/Redis store 判定、前端 `jobLifecycle` 三处一致——`retryable=true` 时不终止流、前端保持 `runState='running'` 并显示倒计时，`done` 到达时若仍在等待重试则重连。
> 5. **M3 测试打桩掩盖问题（已修复）**：新增 `test_retry_endpoint_dispatches_on_a_real_event_loop`，只替换分析协程，`dispatch_job` 走生产实现。
>
> ### 12 个 minor
> 全部已处理并逐项复验：NULL 租约可回收、`created_at` 引导、重复 cancel 单事件（实测 version 不变、事件 1 条）、重试重置 `phase/progress`（`queued/0`）、取消事件收尾、`Missing credentials → AUTH_INVALID`（真实进程实测）、`can_retry` 依赖快照、新增 7 个 `TA_JOB_*` 文档、快照 allowlist + 密钥剥离（实测 `api_key`/`token` 不落库）、前端取消入口、复合索引迁移 `dd563e476e5b`、两个响应模型补 `cancelled`。
>
> ### 门禁
> `ruff check` / `ruff format --check` 通过；`pytest tests/ -q --cov --cov-fail-under=40 -m "not network"` **312 passed**（上轮 293，+19，无回归），覆盖率 **46.54%**；三个 job 测试文件 66 passed；临时 sqlite `alembic upgrade head` → `dd563e476e5b` 且 `alembic check` 无漂移；前端 `npm ci`/`lint`（0 error）/`tsc --noEmit`/`vitest`（28 passed）/`npm run build` 全部通过。
>
> ### 新增 minor（不阻塞合并，建议后续跟进）
> N1 retry 与队列竞争时可能返回误报 409（本轮 10 次未复现，建议分派失败后回读状态再决定 200/409）；N2 M1 守卫为 check-then-write，仍有微秒级窗口，建议合并为条件写/行锁；N3 取消时日志会误报为 DB 保存失败；N4 DB 不可用降级路径现在不再执行任务（fail-closed 取舍，建议区分 CAS 失败与 DB 故障，或返回 503）；N5 快照 allowlist 与 `AnalyzeRequest` 字段清单重复，建议加集合相等单测；N6 前端未处理 `job.requeued` 事件。
>
> ### 范围与安全
> 未涉及 #40/#41/分布式 Worker；`job_store_redis` 改动仅为 SSE 终止语义对齐；新增行密钥扫描无命中；未改动 Issue 标签。
