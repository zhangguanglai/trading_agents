"""Persistence, retry, recovery and queue tests for Issue #32."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api import job_runtime, task_service
from api.database import Base, JobDB
from api.job_queue import PersistentJobQueue
from api.job_state import (
    InvalidJobTransition,
    JobErrorCode,
    JobStatus,
    MissingJobSnapshotError,
)
from api.job_store import InMemoryJobStore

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
    return SimpleNamespace(session=session_factory, ctx=_ctx, store=store)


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
