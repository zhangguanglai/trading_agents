"""Persistence, retry, recovery and queue tests for Issue #32."""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from api import analysis_runner, job_repository, job_runtime, task_service
from api.database import Base, JobDB
from api.job_queue import PersistentJobQueue
from api.job_state import (
    InvalidJobTransition,
    JobErrorCode,
    JobStatus,
    MissingJobSnapshotError,
)
from api.job_store import InMemoryJobStore
from api.services import report_service

PARAMS = {"kind": "analyze", "request": {"symbol": "600519.SH", "trade_date": "2026-01-05", "dry_run": False}}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@pytest.fixture
def env(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'jobs.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def _ctx():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    store = InMemoryJobStore()
    monkeypatch.setattr(task_service, "_resolve_db_ctx", lambda: _ctx)
    monkeypatch.setattr(job_runtime, "_job_store_instance", store)
    return SimpleNamespace(session=session_factory, ctx=_ctx, store=store, engine=engine)


def _create(env, job_id: str = "job-persist-1", **kwargs: Any) -> Dict[str, Any]:
    kwargs.setdefault("user_id", "user-1")
    kwargs.setdefault("symbol", "600519.SH")
    kwargs.setdefault("trade_date", "2026-01-05")
    kwargs.setdefault("params", PARAMS)
    return task_service.create_job(job_id, **kwargs)


def _row(env, job_id: str) -> JobDB:
    with env.ctx() as db:
        row = db.query(JobDB).filter(JobDB.id == job_id).first()
        assert row is not None
        return row


# ── Persistence & transitions ────────────────────────────────────────────────


def test_create_claim_complete_persists_full_lifecycle(env):
    view = _create(env)
    assert view["status"] == "pending"
    assert view["phase"] == "queued"
    assert view["progress"] == 0
    assert env.store.get_job("job-persist-1")["status"] == "pending"

    assert task_service.claim_job("job-persist-1") is True
    row = _row(env, "job-persist-1")
    assert row.status == "running"
    assert row.lease_owner == task_service.process_owner()
    assert row.lease_expires_at is not None
    assert row.started_at is not None

    task_service.apply_update("job-persist-1", status="running", phase="market_analysis", progress=20)
    row = _row(env, "job-persist-1")
    assert row.phase == "market_analysis"
    assert row.progress == 20

    view = task_service.apply_update("job-persist-1", status="completed", result={"decision": "BUY"}, decision="BUY")
    assert view["status"] == "completed"
    assert view["progress"] == 100
    assert view["phase"] == "done"
    row = _row(env, "job-persist-1")
    assert row.finished_at is not None
    assert row.lease_owner is None

    events = [e["event"] for e in task_service.list_job_events("job-persist-1")]
    assert events == ["job.created", "job.running", "job.completed"]


def test_pending_job_cannot_jump_straight_to_completed(env):
    _create(env, "job-illegal")
    with pytest.raises(InvalidJobTransition):
        task_service.apply_update("job-illegal", status="completed")
    assert _row(env, "job-illegal").status == "pending"


def test_completed_job_cannot_restart(env):
    _create(env, "job-terminal")
    task_service.claim_job("job-terminal")
    task_service.apply_update("job-terminal", status="completed")
    with pytest.raises(InvalidJobTransition):
        task_service.apply_update("job-terminal", status="running")
    assert _row(env, "job-terminal").status == "completed"


def test_repeated_terminal_write_is_idempotent_and_event_is_not_duplicated(env):
    _create(env, "job-idem")
    task_service.claim_job("job-idem")
    first = task_service.apply_update("job-idem", status="completed", decision="HOLD")
    second = task_service.apply_update("job-idem", status="completed", decision="HOLD")
    assert first["status"] == second["status"] == "completed"
    events = [e["event"] for e in task_service.list_job_events("job-idem")]
    assert events.count("job.completed") == 1


def test_status_is_persisted_for_api_queries_after_store_loss(env):
    _create(env, "job-query")
    task_service.claim_job("job-query")
    task_service.apply_update("job-query", status="failed", error="Connection error: timeout")
    env.store.clear()  # simulate a process restart wiping the in-memory store

    view = task_service.load_job_view("job-query")
    assert view is not None
    assert view["status"] == "failed"
    assert view["error_code"] == JobErrorCode.NETWORK_ERROR.value
    assert "Connection error" in view["error"]
    assert view["can_retry"] is True

    # job_runtime._get_job falls back to the persisted row too.
    assert job_runtime._get_job("job-query")["status"] == "failed"


# ── Retry policy ─────────────────────────────────────────────────────────────


def test_retryable_failure_schedules_exponential_retry(env):
    _create(env, "job-retry")
    task_service.claim_job("job-retry")
    view = task_service.apply_update("job-retry", status="failed", error="Error code: 429 rate limit")
    assert view["status"] == "failed"
    assert view["error_code"] == JobErrorCode.RATE_LIMITED.value
    assert view["retryable"] is True
    assert view["next_retry_at"] is not None
    assert view["retry_count"] == 0

    events = [e["event"] for e in task_service.list_job_events("job-retry")]
    assert "job.retry_scheduled" in events


def test_non_retryable_failure_is_not_retried(env):
    _create(env, "job-budget")
    task_service.claim_job("job-budget")
    view = task_service.apply_update("job-budget", status="failed", error="Error code: 402 Insufficient Balance")
    assert view["error_code"] == JobErrorCode.BUDGET_EXHAUSTED.value
    assert view["retryable"] is False
    assert view["next_retry_at"] is None
    assert "job.retry_scheduled" not in [e["event"] for e in task_service.list_job_events("job-budget")]


def test_auto_retry_stops_at_max_retries(env, monkeypatch):
    monkeypatch.setenv("TA_JOB_MAX_RETRIES", "1")
    _create(env, "job-max")
    task_service.claim_job("job-max")
    task_service.apply_update("job-max", status="failed", error="Connection error: reset")
    assert task_service.begin_retry("job-max")["retry_count"] == 1
    assert task_service.claim_job("job-max") is True

    view = task_service.apply_update("job-max", status="failed", error="Connection error: reset")
    assert view["retry_count"] == 1
    assert view["next_retry_at"] is None
    assert view["status"] == "failed"


def test_manual_retry_requires_failed_state_and_snapshot(env):
    _create(env, "job-manual")
    task_service.claim_job("job-manual")
    task_service.apply_update("job-manual", status="completed")
    with pytest.raises(InvalidJobTransition):
        task_service.request_retry("job-manual")

    _create(env, "job-running")
    task_service.claim_job("job-running")
    with pytest.raises(InvalidJobTransition):
        task_service.request_retry("job-running")

    _create(env, "job-no-snapshot", params=None)
    task_service.apply_update("job-no-snapshot", status="failed", error="boom")
    with pytest.raises(MissingJobSnapshotError):
        task_service.request_retry("job-no-snapshot")


def test_manual_retry_requeues_failed_job(env):
    _create(env, "job-manual-ok")
    task_service.claim_job("job-manual-ok")
    task_service.apply_update("job-manual-ok", status="failed", error="Error code: 500 overloaded")
    view = task_service.request_retry("job-manual-ok")
    assert view["status"] == "pending"
    assert view["retry_count"] == 1
    assert view["error_code"] is None
    assert view["next_retry_at"] is None
    assert task_service.claim_job("job-manual-ok") is True


# ── Crash recovery ───────────────────────────────────────────────────────────


def test_requeue_only_expired_leases_of_other_workers(env):
    _create(env, "job-crash")
    assert task_service.claim_job("job-crash", owner="worker-a") is True

    # Lease still valid -> untouched.
    assert task_service.requeue_stale_running(owner="worker-b") == []

    future = _utcnow() + timedelta(seconds=task_service.lease_seconds() + 5)
    requeued = task_service.requeue_stale_running(owner="worker-b", now=future)
    assert requeued == ["job-crash"]
    row = _row(env, "job-crash")
    assert row.status == "pending"
    assert row.lease_owner is None
    events = [e["event"] for e in task_service.list_job_events("job-crash")]
    assert "job.requeued" in events

    # Requeue is idempotent: nothing running any more.
    assert task_service.requeue_stale_running(owner="worker-b", now=future) == []


def test_worker_never_requeues_its_own_running_job(env):
    _create(env, "job-own")
    assert task_service.claim_job("job-own", owner="worker-a") is True
    future = _utcnow() + timedelta(seconds=task_service.lease_seconds() + 5)
    assert task_service.requeue_stale_running(owner="worker-a", now=future) == []
    assert _row(env, "job-own").status == "running"


def test_heartbeat_extends_lease(env):
    _create(env, "job-heartbeat")
    task_service.claim_job("job-heartbeat", owner="worker-a")
    before = _row(env, "job-heartbeat").lease_expires_at
    task_service.heartbeat(owner="worker-a", now=_utcnow() + timedelta(seconds=60))
    after = _row(env, "job-heartbeat").lease_expires_at
    assert after > before


# ── Persistent queue ────────────────────────────────────────────────────────


def test_queue_dispatches_pending_job_exactly_once(env):
    _create(env, "job-queue")
    dispatched: List[str] = []

    queue = PersistentJobQueue(lambda job_id: dispatched.append(job_id) or True, owner="queue-1")

    async def scenario():
        first = await queue.tick()
        second = await queue.tick()
        return first, second

    assert asyncio.run(scenario()) == (1, 0)
    assert dispatched == ["job-queue"]
    assert _row(env, "job-queue").status == "running"


def test_queue_picks_up_due_retry(env):
    _create(env, "job-queue-retry")
    task_service.claim_job("job-queue-retry", owner="queue-1")
    task_service.apply_update("job-queue-retry", status="failed", error="Connection error: reset")
    # Force the retry to be due right now.
    with env.ctx() as db:
        db.query(JobDB).filter(JobDB.id == "job-queue-retry").update(
            {"next_retry_at": _utcnow() - timedelta(seconds=1)}, synchronize_session=False
        )
        db.commit()

    dispatched: List[str] = []
    queue = PersistentJobQueue(lambda job_id: dispatched.append(job_id) or True, owner="queue-2")

    assert asyncio.run(queue.tick()) == 1
    assert dispatched == ["job-queue-retry"]
    row = _row(env, "job-queue-retry")
    assert row.status == "running"
    assert row.retry_count == 1


def test_queue_fails_job_without_snapshot(env):
    _create(env, "job-queue-empty", params=None)
    queue = PersistentJobQueue(lambda job_id: False, owner="queue-3")

    assert asyncio.run(queue.tick()) == 0
    row = _row(env, "job-queue-empty")
    assert row.status == "failed"
    assert row.error_code == JobErrorCode.MISSING_SNAPSHOT.value


# ── Cancellation & idempotent result writes ─────────────────────────────────


def test_cancel_is_terminal(env):
    _create(env, "job-cancel")
    task_service.claim_job("job-cancel")
    view = task_service.cancel_job("job-cancel")
    assert view["status"] == "cancelled"
    assert view["error_code"] == JobErrorCode.CANCELLED.value
    with pytest.raises(InvalidJobTransition):
        task_service.apply_update("job-cancel", status="completed")
    # Cancelling twice is a legal self-transition (idempotent).
    assert task_service.cancel_job("job-cancel")["status"] == "cancelled"


def test_report_write_is_idempotent_across_retries(env):
    from api.services import report_service

    _create(env, "job-report")
    with env.ctx() as db:
        report_service.init_report(db, report_id="job-report", symbol="600519.SH", trade_date="2026-01-05")
        for _ in range(2):
            report_service.create_report(
                db=db,
                symbol="600519.SH",
                trade_date="2026-01-05",
                decision="BUY",
                result_data={"final_trade_decision": "结论：买入"},
                report_id="job-report",
            )
        rows = db.query(report_service.ReportDB).filter(report_service.ReportDB.id == "job-report").all()
        assert len(rows) == 1
        assert rows[0].status == "completed"


def test_status_values_are_stable_for_frontend_contract():
    assert {status.value for status in JobStatus} == {"pending", "running", "completed", "failed", "cancelled"}


# ── B2: deterministic CAS / no double-run ───────────────────────────────────


def test_cas_transition_reports_single_winner(env):
    _create(env, "job-cas")
    with env.ctx() as db_a, env.ctx() as db_b:
        row_a = job_repository.get_job(db_a, "job-cas")
        row_b = job_repository.get_job(db_b, "job-cas")
        assert row_a is not None and row_b is not None

        _view_a, won_a = task_service._apply_transition(
            db_a, row_a, "running", {"lease_owner": "worker-a"}, now=_utcnow()
        )
        _view_b, won_b = task_service._apply_transition(
            db_b, row_b, "running", {"lease_owner": "worker-b"}, now=_utcnow()
        )

    assert won_a is True
    assert won_b is False  # stale version: 0 rows updated, no second event
    assert _row(env, "job-cas").lease_owner == "worker-a"
    assert [e["event"] for e in task_service.list_job_events("job-cas")].count("job.running") == 1


def test_claim_job_is_exclusive_per_pending_row(env):
    _create(env, "job-claim-once")
    assert task_service.claim_job("job-claim-once") is True
    assert task_service.claim_job("job-claim-once") is False
    assert _row(env, "job-claim-once").status == "running"


# ── B1: dispatch rollback / no phantom running ──────────────────────────────


def test_release_claim_returns_job_to_pending(env):
    _create(env, "job-release")
    assert task_service.claim_job("job-release") is True
    assert task_service.release_claim("job-release") is True
    row = _row(env, "job-release")
    assert row.status == "pending"
    assert row.lease_owner is None
    assert task_service.claim_job("job-release") is True


def test_dispatch_without_event_loop_rolls_back_claim(env):
    """Reproduces QA B1: scheduling on a thread without a loop must not leave running."""
    _create(env, "job-noloop")
    task_service.claim_job("job-noloop")
    task_service.apply_update("job-noloop", status="failed", error="Error code: 429 rate limit")
    task_service.request_retry("job-noloop")
    assert _row(env, "job-noloop").status == "pending"

    # Sync test context => no running event loop => asyncio.create_task raises.
    assert job_runtime.dispatch_job("job-noloop") is False

    row = _row(env, "job-noloop")
    assert row.status == "pending"  # rolled back, not a phantom `running`
    assert row.lease_owner is None


def test_dispatch_failure_marks_job_failed_without_snapshot(env):
    _create(env, "job-b633")
    task_service.claim_job("job-b633")
    with env.ctx() as db:
        db.query(JobDB).filter(JobDB.id == "job-b633").update({"params": None}, synchronize_session=False)
        db.commit()

    assert job_runtime._dispatch_persisted_job("job-b633") is False
    row = _row(env, "job-b633")
    assert row.status == "failed"
    assert row.error_code == JobErrorCode.MISSING_SNAPSHOT.value


# ── Minor fixes ─────────────────────────────────────────────────────────────


def test_running_without_lease_is_recoverable(env):
    task_service.apply_update("job-null-lease", status="running", symbol="600519.SH")
    # Simulate a legacy row persisted before leases were stamped.
    with env.ctx() as db:
        db.query(JobDB).filter(JobDB.id == "job-null-lease").update(
            {"lease_owner": None, "lease_expires_at": None}, synchronize_session=False
        )
        db.commit()
    row = _row(env, "job-null-lease")
    assert row.lease_expires_at is None
    assert task_service.requeue_stale_running(owner="worker-x") == ["job-null-lease"]
    assert _row(env, "job-null-lease").status == "pending"


def test_apply_update_bootstrap_accepts_created_at(env):
    view = task_service.apply_update(
        "job-boot",
        status="pending",
        created_at="2026-01-01T00:00:00+00:00",
        symbol="600519.SH",
    )
    assert view["created_at"].startswith("2026-01-01")


def test_repeated_cancel_writes_one_event(env):
    _create(env, "job-cancel-twice")
    task_service.claim_job("job-cancel-twice")
    task_service.cancel_job("job-cancel-twice")
    task_service.cancel_job("job-cancel-twice")
    events = [e["event"] for e in task_service.list_job_events("job-cancel-twice")]
    assert events.count("job.cancelled") == 1


def test_retry_resets_phase_and_progress(env):
    _create(env, "job-reset")
    task_service.claim_job("job-reset")
    task_service.apply_update("job-reset", status="running", phase="market_analysis", progress=20)
    task_service.apply_update("job-reset", status="failed", error="Connection error: reset")
    view = task_service.begin_retry("job-reset")
    assert view["status"] == "pending"
    assert view["phase"] == "queued"
    assert view["progress"] == 0


def test_can_retry_requires_parameter_snapshot(env):
    _create(env, "job-nosnap-can-retry", params=None)
    task_service.claim_job("job-nosnap-can-retry")
    task_service.apply_update("job-nosnap-can-retry", status="failed", error="boom")
    assert task_service.load_job("job-nosnap-can-retry")["can_retry"] is False


def test_parameter_snapshot_is_allowlisted_and_scrubbed(env):
    _create(
        env,
        "job-sanitize",
        params={
            "kind": "analyze",
            "request": {
                "symbol": "600519.SH",
                "trade_date": "2026-01-05",
                "dry_run": False,
                "unknown_field": "drop-me",
                "config_overrides": {
                    "llm_provider": "openai",
                    "backend_url": "http://x",
                    "api_key": "sk-secret",
                },
            },
            "api_key": "sk-top-level",
        },
    )
    stored = _row(env, "job-sanitize").params
    assert stored["request"]["symbol"] == "600519.SH"
    assert "unknown_field" not in stored["request"]
    assert stored["request"]["config_overrides"] == {"llm_provider": "openai", "backend_url": "http://x"}
    assert "api_key" not in stored
    assert "sk-secret" not in json.dumps(stored, ensure_ascii=False)


def test_jobs_table_indexes(env):
    names = {index["name"] for index in inspect(env.engine).get_indexes("jobs")}
    assert "ix_jobs_status_next_retry_at" in names
    assert "ix_jobs_id" not in names


# ── Scheduler path must not be reclaimed by the API queue ───────────────────


def test_scheduler_job_survives_real_queue_tick_and_writes_report(env):
    """Regression: scheduler-started jobs are not reclaimed as orphans."""
    job_id = "sched-live-demo"
    task_snapshot = {"id": "task-1", "user_id": "user-1", "symbol": "600519.SH", "horizon": "short"}
    task_service.create_job(
        job_id,
        user_id="user-1",
        symbol="600519.SH",
        trade_date="2026-01-05",
        params={"kind": "scheduled", "task": task_snapshot, "requested_trade_date": "2026-01-05"},
        request_source="scheduler",
    )
    scheduler_owner = task_service.process_owner()
    assert (
        task_service.claim_job(job_id, owner=scheduler_owner, lease_ttl=task_service.scheduler_lease_seconds()) is True
    )
    # analysis_runner marks the job running again at the start of the workflow.
    task_service.apply_update(job_id, status="running", phase="initializing", progress=5)

    row = _row(env, job_id)
    assert row.lease_owner == scheduler_owner
    assert row.lease_expires_at > _utcnow()
    assert row.params["kind"] == "scheduled"

    # Real persistent-queue tick from another container (different owner).
    queue = PersistentJobQueue(lambda dispatched_id: True, owner="api-container")
    assert asyncio.run(queue.tick()) == 0

    row = _row(env, job_id)
    assert row.status == "running"
    assert row.error_code is None
    events = [e["event"] for e in task_service.list_job_events(job_id)]
    assert "job.requeued" not in events
    assert "job.failed" not in events
    assert task_service.is_job_running(job_id, owner=scheduler_owner) is True

    # The report write guard accepts the live scheduler job and persists.
    with env.ctx() as db:
        report_service.init_report(db, report_id=job_id, symbol="600519.SH", trade_date="2026-01-05")
        analysis_runner._assert_job_running_sync(db, job_id)
        report_service.create_report(
            db=db,
            symbol="600519.SH",
            trade_date="2026-01-05",
            decision="BUY",
            result_data={"final_trade_decision": "结论：买入"},
            report_id=job_id,
        )
        db.commit()
        report = report_service.get_report(db, job_id)
    assert report is not None and report.status == "completed"


def test_bootstrap_running_row_is_leased_and_survives_queue_tick(env):
    task_service.apply_update("boot-live", status="running", symbol="600519.SH")
    row = _row(env, "boot-live")
    assert row.lease_owner == task_service.process_owner()
    assert row.lease_expires_at is not None

    queue = PersistentJobQueue(lambda dispatched_id: True, owner="api-container")
    asyncio.run(queue.tick())
    assert _row(env, "boot-live").status == "running"


def test_scheduler_entrypoint_creates_claimed_leased_job(env, monkeypatch):
    """Runs the real scheduler entrypoint with the analysis stub."""
    from scheduler import main as scheduler_main

    captured: Dict[str, str] = {}

    async def fake_run_once(task, requested_trade_date, job_id, *, mark_schedule_run):
        captured["job_id"] = job_id
        captured["mark_schedule_run"] = str(mark_schedule_run)

    monkeypatch.setattr(scheduler_main, "_run_scheduled_analysis_once", fake_run_once)
    task = {"id": "task-1", "user_id": "user-1", "symbol": "600519.SH", "horizon": "short"}

    asyncio.run(scheduler_main._run_scheduled_job(task, "2026-01-05"))

    job_id = captured["job_id"]
    row = _row(env, job_id)
    assert row.status == "running"
    assert row.lease_owner == task_service.process_owner()
    assert row.lease_expires_at > _utcnow()
    assert row.params["kind"] == "scheduled"

    # The API queue (different owner) must leave the live scheduler job alone.
    queue = PersistentJobQueue(lambda dispatched_id: True, owner="api-container")
    assert asyncio.run(queue.tick()) == 0
    row = _row(env, job_id)
    assert row.status == "running"
    assert row.error_code is None
    assert task_service.is_job_running(job_id, owner=task_service.process_owner()) is True


# ── M1: cancelled jobs cannot be overwritten by late completion ─────────────


def test_cancel_blocks_late_report_write(env):
    _create(env, "job-late")
    task_service.claim_job("job-late")
    with env.ctx() as db:
        report_service.init_report(db, report_id="job-late", symbol="600519.SH", trade_date="2026-01-05")
    task_service.cancel_job("job-late")

    with env.ctx() as db:
        with pytest.raises(analysis_runner._JobNoLongerRunning):
            analysis_runner._assert_job_running_sync(db, "job-late")
        report = report_service.get_report(db, "job-late")
        assert report is not None and report.status == "failed"

    with pytest.raises(InvalidJobTransition):
        task_service.apply_update("job-late", status="completed")


def test_save_report_guard_propagates_aborted_write():
    async def scenario():
        def _save() -> None:
            raise analysis_runner._JobNoLongerRunning("cancelled")

        with pytest.raises(analysis_runner._JobNoLongerRunning):
            await analysis_runner._save_report_or_raise("job-aborted", _save, stage="save")

    asyncio.run(scenario())


# ── M2: SSE stream stays open for retryable failures ────────────────────────


def test_terminal_stream_event_predicate():
    assert job_runtime._is_terminal_stream_event("j", "job.completed", {}) is True
    assert job_runtime._is_terminal_stream_event("j", "job.cancelled", {}) is True
    assert job_runtime._is_terminal_stream_event("j", "job.failed", {"retryable": False}) is True
    assert job_runtime._is_terminal_stream_event("j", "job.failed", {"retryable": True}) is False
    assert job_runtime._is_terminal_stream_event("j", "agent.status", {}) is False


def test_store_stream_survives_retryable_failure_then_closes_on_cancel():
    async def scenario():
        store = InMemoryJobStore()
        store.set_job("job-stream", status="running")
        store.emit_event("job-stream", "job.failed", {"retryable": True})
        generator = store.subscribe("job-stream", poll_interval=0.01)
        first = await asyncio.wait_for(anext(generator), 1)
        assert first["event"] == "job.failed"

        store.set_job("job-stream", status="failed", retryable=True)
        second = await asyncio.wait_for(anext(generator), 1)
        assert second["event"] == "ping"  # kept open for the retry

        store.set_job("job-stream", status="cancelled")
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(generator), 1)
        await generator.aclose()

    asyncio.run(scenario())


def test_schema_literals_accept_cancelled():
    from api.schemas import AnalyzeResponse, BatchScheduledTriggerJob, JobStatusResponse

    assert AnalyzeResponse(job_id="j", status="cancelled", created_at="t").status == "cancelled"
    assert (
        BatchScheduledTriggerJob(
            item_id="i", job_id="j", symbol="600519.SH", name="贵州茅台", status="cancelled", created_at="t"
        ).status
        == "cancelled"
    )
    assert (
        JobStatusResponse(
            job_id="j", status="cancelled", created_at="t", symbol="600519.SH", trade_date="2026-01-05"
        ).status
        == "cancelled"
    )
