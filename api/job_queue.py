"""Database-backed persistent job queue.

The queue is not an in-process list: the ``jobs`` table is the queue.  A tick
looks for:

* ``pending`` jobs (fresh submissions that were not dispatched inline, e.g.
  after a restart), and
* ``failed`` jobs whose ``next_retry_at`` has passed (automatic retry),

then claims each one with a compare-and-swap before dispatching, so multiple
API workers can poll the same table without double-running a job.  Worker
leases are refreshed by a heartbeat so a crashed worker's jobs are requeued by
whichever process remains.

Dispatch is injected by :mod:`api.job_runtime` to avoid a circular import.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Callable, Optional

from api import task_service
from api.job_state import JobErrorCode, JobStatus

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


class PersistentJobQueue:
    """Polls the ``jobs`` table, claims due work, and dispatches it."""

    def __init__(
        self,
        dispatch: Callable[[str], bool],
        *,
        owner: Optional[str] = None,
        poll_interval: Optional[float] = None,
        batch_size: Optional[int] = None,
    ) -> None:
        self._dispatch = dispatch
        self._owner = owner or task_service.process_owner()
        self._poll_interval = (
            poll_interval if poll_interval is not None else _env_float("TA_JOB_QUEUE_POLL_SECONDS", 5.0)
        )
        self._batch_size = batch_size if batch_size is not None else _env_int("TA_JOB_QUEUE_BATCH_SIZE", 20)
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._stopping = False

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stopping = False
        self._wake = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="ta-job-queue")
        logger.info("[JobQueue] Started (owner=%s, poll=%ss)", self._owner, self._poll_interval)

    async def stop(self) -> None:
        self._stopping = True
        if self._wake is not None:
            self._wake.set()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        logger.info("[JobQueue] Stopped")

    async def notify(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def tick(self) -> int:
        """One recovery/claim/dispatch cycle. Returns the number dispatched."""
        now = task_service.utcnow()
        try:
            requeued = await asyncio.to_thread(task_service.requeue_stale_running, owner=self._owner, now=now)
            if requeued:
                logger.info("[JobQueue] Requeued stale jobs: %s", requeued)
        except Exception:  # pragma: no cover - recovery must not kill the loop
            logger.warning("[JobQueue] Recovery failed", exc_info=True)

        dispatched = 0
        try:
            due = await asyncio.to_thread(task_service.list_due_jobs, limit=self._batch_size)
        except Exception:  # pragma: no cover
            logger.warning("[JobQueue] Could not list due jobs", exc_info=True)
            due = []

        for job in due:
            job_id = job.get("job_id")
            if not job_id:
                continue
            if job.get("status") == JobStatus.FAILED.value:
                moved = await asyncio.to_thread(task_service.begin_retry, job_id)
                if not moved:
                    continue
            claimed = await asyncio.to_thread(task_service.claim_job, job_id, owner=self._owner)
            if not claimed:
                continue
            try:
                ok = self._dispatch(job_id)
            except Exception:
                logger.exception("[JobQueue] Dispatch failed for job %s", job_id)
                ok = False
            if not ok:
                await asyncio.to_thread(
                    task_service.fail_job,
                    job_id,
                    error_code=JobErrorCode.MISSING_SNAPSHOT.value,
                    error_message="任务缺少参数快照，无法重新分派，请重新提交分析。",
                )
                continue
            dispatched += 1

        try:
            await asyncio.to_thread(task_service.heartbeat, owner=self._owner, now=task_service.utcnow())
        except Exception:  # pragma: no cover
            logger.debug("[JobQueue] Heartbeat failed", exc_info=True)
        return dispatched

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover
                logger.warning("[JobQueue] Tick failed", exc_info=True)
            if self._wake is None:
                return
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._poll_interval)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
