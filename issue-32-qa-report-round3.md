# PR #59 第三轮聚焦验证（调度器路径阻塞项修复）

- 仓库：`zhangguanglai/trading_agents`，PR #59，分支 `ai/issue-32-fix-persistence`
- 本轮新增提交：`9393110` fix(scheduler): stop API queue reclaiming live scheduled jobs (#32)（父 `64068fd`）
- base：`ecffc8c`（= main）
- 验证时间：2026-12-17
- 变更文件（本提交）：`.env.example`、`api/job_queue.py`、`api/task_service.py`、`guide/configuration.md`、`scheduler/main.py`、`tests/test_job_persistence.py`、`tests/test_jobs_api.py`

## 一、结论

**通过。** 调度器任务被 API 持久队列回收的阻塞项已修复（真实调度器入口 + 真实队列 tick 跨进程复现前后对比）；长租约、`claim_job(lease_ttl)`、`apply_update` 自举写租约未引入 blocker/major；2 blocker / 3 major 无回归。

新增发现：1 条**既有**测试隔离缺陷（非本 PR 引入，影响本地重复跑，不影响 CI 单次运行）+ 4 条 minor 观察。

## 二、调度器修复：修复前 / 修复后实测对比

实验设计：两个**独立进程**（各自的 `_PROCESS_OWNER`）共享同一个 sqlite；进程 1 跑调度器入口，进程 2 跑真实的 `PersistentJobQueue.tick()`（`_dispatch` 使用生产实现 `job_runtime._dispatch_persisted_job`）。

### 修复前（`64068fd`，worktree 独立检出，模拟旧调度器路径：不 create/claim，直接 `_set_job(status="running")`）

```
[scheduler] live job 037b61f2... marked running (no lease, no params)
row after scheduler start: {'status': 'running', 'lease_owner': None, 'lease_expires_at': None, 'params': None}

---- 另一个进程执行真实队列 tick ----
[JobQueue] Requeued stale jobs: ['037b61f2...']
[queue] before: {'status': 'running', 'lease_owner': None, 'error_code': None}
[queue] dispatched: 0
[queue] after: {'status': 'failed', 'lease_owner': None,
                'error_code': 'MISSING_SNAPSHOT',
                'error_message': '任务缺少可用的参数快照，无法重新分派，请重新提交分析。'}
[queue] events: ['job.running', 'job.requeued', 'job.running', 'job.failed']
```

即：**调度器仍在执行的任务被 API 队列当孤儿回收并置为 failed(MISSING_SNAPSHOT)**，阻塞项复现。另一次以 lambda 作为 dispatch 的对照跑显示被直接二次分派（`DISPATCHED <job>`，owner 被改写为 `api-proc-*`），即双跑。

### 修复后（`9393110`，真实 `scheduler.main._run_scheduled_job` 入口）

```
[scheduler] job 4412f457... status=running lease_owner=22848-97f64a98
           expires=2026-12-17T05:43:10.986918+00:00 params.kind=scheduled
[scheduler] report write OK -> completed          # 走真实 _assert_job_running_sync + create_report
[scheduler] is_job_running(owner=self): True
row after scheduler run: {'status': 'running', 'lease_owner': '22848-97f64a98', ...}
scheduler process owner: 22848-97f64a98
lease_seconds()=120  scheduler_lease_seconds()=7800

---- 另一个进程执行真实队列 tick（真实 dispatcher） ----
[queue] before: {'status': 'running', 'lease_owner': '22848-97f64a98', 'error_code': None}
[queue] dispatched: 0
[queue] after: {'status': 'running', 'lease_owner': '22848-97f64a98', 'error_code': None, 'error_message': None}
[queue] events: ['job.created', 'job.running']
```

结论：任务落库（`params.kind=scheduled`）、由调度器自己 claim 并持有 7800s 长租约、真实队列 tick 不回收、`is_job_running` 为真、报告经守卫正常写入并 finalize 为 `completed`，事件只有 `job.created/job.running`（无 `job.requeued`/`job.failed`）。

## 三、长租约 / claim_ttl / 自举租约 语义评估（实测）

| 检查点 | 实测结果 | 判断 |
|---|---|---|
| `scheduler_lease_seconds()` = `max(lease_seconds(), TA_JOB_HARD_TIMEOUT+600)` | `max(120, 7200+600)=7800`；`TA_JOB_HARD_TIMEOUT<=0` 时回落 `24*3600+600` | 符合设计；硬超时关闭时回收时延变大（见 N2） |
| 调度器 claim 后 API 心跳是否误改 | `heartbeat(owner=api-proc)` 命中 0 行，调度器租约**未变化**；`requeue_stale_running(owner=api-proc)` 返回 `[]` | 正确（两进程 owner 不同） |
| 部署拓扑是否会让调度器与 API 共 owner | `docker-entrypoint.py` 以两个独立进程启动（`tradingagents-api` / `tradingagents-scheduler`），split compose 亦为两个容器；心跳只覆盖自身 owner | 无「心跳把 7800s 降为 120s」风险 |
| `claim_job(lease_ttl=...)` 语义 | `lease_ttl if lease_ttl else lease_seconds()`；调度器传 7800；其余调用方不传 → 仍 120s | API/手动/重试路径租约语义不变 |
| `apply_update` 自举（行不存在 + status=running）写租约 | 自举租约 = 7799s、`lease_owner=process_owner()`；**紧接一次 API 心跳后降为 119s** | 自举行在首个 tick（≤5s）即归一化为 120s，崩溃回收时延基本不变；仅「自举后 ≤5s 内进程死亡」才会等 7800s（见 N1） |
| 与其他 owner 竞争 | 6 线程并发 `claim_job` 仍 1 winner（B2 未回归） | 正常 |

## 四、2 blocker / 3 major 回归复验

| 项 | 结果 | 本轮证据 |
|---|---|---|
| B1 retry 500/幽灵 running | 未回归 | 真实 uvicorn：`POST /v1/jobs/{id}/retry` → **HTTP 200 `running`**，6s 后 `failed + AUTH_INVALID`（本机无 LLM Key），`no running event loop` 出现 0 次 |
| B2 CAS 双跑 | 未回归 | 6 线程并发 `claim_job("race-2")` → winners **1/6**（`claim_job` 新增 `lease_ttl` 参数未改变排他逻辑） |
| M1 cancelled 终态 | 未回归 | 取消后 `_assert_job_running_sync` 抛 `_JobNoLongerRunning`，报告保持 `failed` |
| M2 可重试失败 SSE/前端 | 未回归 | 本轮未改 `job_runtime._is_terminal_stream_event` / `job_store*` / 前端 lifecycle；对应单测随全量 suite 通过 |
| M3 真实分派测试 | 未回归且更稳 | `test_retry_endpoint_dispatches_on_a_real_event_loop` 仍在，且改为「只断言目标任务」以消除顺序依赖 |

## 五、新增回归测试有效性

- `test_scheduler_entrypoint_creates_claimed_leased_job`：调用**真实** `scheduler.main._run_scheduled_job`（仅替换分析协程），断言行存在、`lease_owner==process_owner()`、租约未过期、`params.kind=="scheduled"`，随后真实 `PersistentJobQueue(owner="api-container").tick()` 返回 0 且状态仍 `running`。该测试在修复前的代码上无法通过（旧代码不创建行）。
- `test_scheduler_job_survives_real_queue_tick_and_writes_report`：真实 tick + 真实报告守卫，断言无 `job.requeued`/`job.failed`、报告 `completed`。
- `test_bootstrap_running_row_is_leased_and_survives_queue_tick`：自举行必须有租约且不被回收。
- `test_running_without_lease_is_recoverable` 已同步更新（先自举、再把租约显式置 NULL），仍覆盖 NULL 租约恢复，未被新逻辑架空。
- 与我的跨进程实测结论一致，测试**真实有效**（非表面覆盖）。

## 六、门禁结果

```
$ uv run ruff check .            -> All checks passed!                       (exit 0)
$ uv run ruff format --check .   -> 186 files already formatted              (exit 0)

# 干净测试库（与 CI 首次运行等价）
$ rm -f data/test_tradingagents.db
$ DATABASE_URL=sqlite:///./data/test_tradingagents.db TA_APP_SECRET_KEY=... \
  uv run pytest tests/ -q --cov --cov-fail-under=40 -m "not network"
Required test coverage of 40% reached. Total coverage: 46.53%
315 passed, 13 skipped, 5 xfailed in 26.27s        # 上轮 312 → +3，无回归

# 三文件顺序依赖（每种顺序均使用独立新库）
order state→persistence→api : 69 passed
order api→state→persistence : 69 passed
order persistence→api→state : 69 passed
单文件独跑                   : 25 / 39 / 5 passed
=> 顺序依赖已消除（第二轮对 test_jobs_api 的断言收窄生效）

$ alembic upgrade head  -> b135b0e1c9f4 → cee357bfa1ed → dd563e476e5b   (exit 0)
$ alembic current       -> dd563e476e5b (head)
$ alembic check         -> No new upgrade operations detected.           (exit 0)
（本轮未新增迁移）

$ cd frontend && npm run lint   -> 0 errors, 30 warnings (既有)
$ npx tsc --noEmit              -> exit 0
$ npx vitest --run              -> 4 files / 28 tests passed
```

## 七、新发现问题

### P1（minor，**既有**，非本 PR 引入）`tests/test_job_lifecycle.py` 测试隔离缺陷
- 位置：`tests/test_job_lifecycle.py#L15-L51`（固定 `job_id="job-1"`，走真实 `main._run_job` → 落库）。
- 现象：**同一个 `DATABASE_URL` 下第二次运行套件时**该用例必失败：

```
run 1 (清理测试库): 315 passed
run 2 (复用同一库): 1 failed, 314 passed
  FAILED tests/test_job_lifecycle.py::test_soft_timeout_emits_overtime_then_allows_completion
  AssertionError: soft deadline must not release the wrapper/scheduler slot
```
- 根因：首跑把 `jobs.id='job-1'` 写成 `completed`（已核对 DB：`('job-1','completed')`），次跑 `_set_job(status="running")` 触发 `completed→running` 非法迁移，wrapper 提前结束。
- 归属验证：在 base `ecffc8c` worktree 连跑 3 次同样失败（3/3）；`64068fd` 2/3；`9393110` 2/3 → **与本轮提交无关，是 PR #58 引入持久化后暴露的既有测试隔离问题**。CI 每次全新 checkout + `mkdir data`，单次运行不受影响；但本地/重复执行会红。
- 建议：该用例改用唯一 job_id 或在 fixture 中清理 `jobs/job_events` 表。

### N1（minor）自举租约 7800s 的极窄窗口
- 位置：`api/task_service.py#L504-L516`（bootstrap 用 `scheduler_lease_seconds()`），`api/task_service.py#L818-L830`（心跳按 `lease_seconds()` 刷新）。
- 现象：自举后租约 7799s，**一次 API 心跳（≤5s）后降为 119s**；仅当进程在首个心跳前崩溃（或队列循环未运行时），该任务需等约 2h10m 才被回收。属可接受的取舍，建议注释说明或对 API 自举改用普通租约、仅调度器用长租约。

### N2（minor）调度器崩溃后的回收时延
- `scheduler_lease_seconds()` 以 `TA_JOB_HARD_TIMEOUT` 为上界：默认 7800s；若把 `TA_JOB_HARD_TIMEOUT` 设为 0（关闭硬超时），租约回落到 `24h+600s`，调度器崩溃后任务最长约 1 天才会被回收重跑。建议在 `guide/configuration.md` 中补充该联动（当前仅说明「+600s 长租约」）。

### N3（minor）scheduler `create_job → claim_job` 之间的竞争窗口
- 位置：`scheduler/main.py#L260-L283`（两次独立事务，中间无 await）。
- 现象：若 API 队列 tick 恰好在这几毫秒内把 `pending` 行抢占，调度器打印 `already claimed; skipping` 并直接返回，任务改由 API 的 `_run_manual_trigger` 执行；后者只写 `record_manual_test_result`，**不会** `mark_run_success`（`last_run_at` 可能不更新）。任务不会双跑，仅调度台账不一致。建议 `create_job` 支持「创建即带租约的 running 行」以消除窗口。

### N4（观察，非缺陷）`TA_JOB_QUEUE_BATCH_SIZE` 默认 20→5
- `api/job_queue.py#L61` + `.env.example`/`guide` 同步说明「重启惊群」。属有意的运维安全调整，已文档化；若有依赖 20 的部署需知会。

## 八、范围与安全

- 累计（`ecffc8c...9393110`）改动仍限于 Issue #32 任务持久化：`api/*`、`scheduler/main.py`、迁移 `dd563e476e5b`、测试、前端生命周期展示、两处配置文档。
- **未涉及 #40 多租户配额、#41 定时任务语义变更、分布式 Worker**：`scheduler/main.py` 仅新增「落库 + claim + 长租约」，未改调度触发/并发/台账逻辑（`mark_run_success` 等保持原样）。
- 新增行密钥扫描（`sk-/ghp_/AKIA/PRIVATE KEY`）无命中；`params` 快照仍经 allowlist+剥离。
- 未修改代码、未合并、未动 Issue 标签；本地在 `review/issue-32-fix3` 分支只读验证，工作区仅本报告文件未跟踪。

## 九、PR 评论正文（`TEAM_MCP_...` 不存在、`gh` 未登录，未能代发，请协调方粘贴）

> ## 第三轮聚焦验证（调度器路径）：**通过** ✅
>
> 已在 `9393110` 上以「两个独立进程 + 共享 sqlite」复现并验证调度器阻塞项，另复验了前两轮的 2 blocker / 3 major 与门禁。
>
> ### 修复前后对比（真实调度器入口 + 真实 `PersistentJobQueue.tick()`）
> - **修复前（64068fd）**：调度器直接 `_set_job(status="running")` → 行 `running` 无租约无快照；另一进程的队列 tick 打印 `Requeued stale jobs`，随即把任务置为 `failed / MISSING_SNAPSHOT`（另一种 dispatch 配置下则直接二次分派 `DISPATCHED`，owner 被改写）——调度器仍在跑的任务被回收，即线上阻塞项。
> - **修复后（9393110）**：真实 `scheduler.main._run_scheduled_job` → 行 `running`、`lease_owner=<scheduler pid>`、`lease_expires_at=+7800s`、`params.kind=scheduled`；经真实 `_assert_job_running_sync` 写报告成功（`completed`），`is_job_running(owner=self)=True`；另一进程真实队列 tick `dispatched=0`、状态与 owner 不变、事件仅 `job.created/job.running`。
>
> ### 租约语义检查（均实测）
> `scheduler_lease_seconds()=max(120, 7200+600)=7800`；API 心跳命中调度器行 **0** 行、租约不变；`requeue_stale_running(api)` 返回 `[]`。API/手动/重试路径因不传 `lease_ttl` 仍为 120s，语义未变。`apply_update` 自举租约 7799s，但一次心跳（≤5s）后即降为 119s，崩溃回收时延基本不变。部署侧调度器与 API 为两个独立进程，`_PROCESS_OWNER` 天然不同，不存在心跳降租风险（文档已提醒 split Compose 不要共享 `TA_JOB_OWNER`）。
>
> ### 回归与门禁
> B1 真实 uvicorn retry → 200 `running`（0 次 `no running event loop`）；B2 6 线程并发 claim → 1/6 winner；M1 取消后守卫仍拦截报告写入；M2 相关代码本轮未改、单测随套件通过；M3 真实分派测试保留并把断言收窄为目标任务。`ruff` 通过；**干净测试库全量 315 passed**（上轮 312，+3），coverage 46.53%；三文件三种顺序均 69 passed（顺序依赖已消除）；`alembic upgrade head → dd563e476e5b` 且 `alembic check` 无漂移；前端 lint 0 error / tsc / vitest 28 passed。
>
> ### 新发现（均为 minor，不阻塞）
> P1 **既有**测试隔离缺陷（非本 PR 引入）：`tests/test_job_lifecycle.py` 固定 `job_id="job-1"` 且走真实持久化，同一 `DATABASE_URL` 二次运行套件必失败（首跑留下 `completed` 行，次跑 `completed→running` 非法）；在 base `ecffc8c` worktree 上 3/3 复现，CI 单次全新库不受影响，建议改用唯一 job_id 或清理 `jobs`。N1 自举租约 7800s 的极窄窗口（首个心跳前崩溃 → 回收约 2h10m）；N2 `TA_JOB_HARD_TIMEOUT=0` 时调度器崩溃回收延到约 1 天，建议在文档补充联动；N3 scheduler `create_job→claim_job` 几毫秒竞争窗口，若被队列抢占则由 `_run_manual_trigger` 执行且不写 `mark_run_success`（不双跑，台账可能不一致）；N4 `TA_JOB_QUEUE_BATCH_SIZE` 默认 20→5 为有意的惊群保护，已文档化。
>
> ### 范围
> 仍只涉及 Issue #32；未触及 #40/#41/分布式 Worker；新增行无密钥。
