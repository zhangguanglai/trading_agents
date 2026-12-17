"""Job status / result / event-stream / retry / cancel router."""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from api import task_service
from api.database import UserDB, get_db
from api.dependencies import _require_api_user
from api.job_state import (
    InvalidJobTransition,
    JobNotFoundError,
    MissingJobSnapshotError,
    STATUS_VALUES,
)
from api.main import (
    JobStatusResponse,
    _get_job,
    _require_job_owner,
    _stream_job_events,
    cancel_job_task,
    dispatch_job,
)
from api.services import report_service
from tradingagents.graph.checkpointing import (
    describe_checkpointer,
    get_checkpointer,
    list_thread_checkpoints,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["jobs"])


def _status_response(job: Dict[str, Any]) -> JobStatusResponse:
    status = str(job.get("status") or "pending")
    if status not in STATUS_VALUES:
        status = "pending"
    error_message = job.get("error_message") or job.get("error")
    return JobStatusResponse(
        job_id=str(job.get("job_id") or ""),
        status=status,  # type: ignore[arg-type]
        created_at=str(job.get("created_at") or ""),
        started_at=job.get("started_at"),
        finished_at=job.get("finished_at"),
        symbol=str(job.get("symbol") or ""),
        trade_date=str(job.get("trade_date") or ""),
        error=error_message,
        overtime=bool(job.get("overtime", False)),
        overtime_at=job.get("overtime_at"),
        waiting_ahead_count=job.get("waiting_ahead_count"),
        scheduled_running_count=job.get("scheduled_running_count"),
        scheduled_concurrency_limit=job.get("scheduled_concurrency_limit"),
        phase=job.get("phase"),
        progress=int(job.get("progress") or 0),
        error_code=job.get("error_code"),
        error_message=error_message,
        retry_count=int(job.get("retry_count") or 0),
        max_retries=int(job.get("max_retries") or 0),
        retryable=bool(job.get("retryable")),
        next_retry_at=job.get("next_retry_at"),
        # A retry needs a persisted snapshot; the service reports it.
        can_retry=bool(job.get("can_retry")),
    )


@router.get("/v1/jobs/{job_id}", response_model=JobStatusResponse)
def get_job_status(job_id: str, current_user: UserDB = Depends(_require_api_user)) -> JobStatusResponse:
    job = _require_job_owner(job_id, current_user)
    return _status_response(job)


@router.get("/v1/jobs/{job_id}/result")
def get_job_result(
    job_id: str,
    current_user: UserDB = Depends(_require_api_user),
    db: Session = Depends(get_db),
):
    job = _require_job_owner(job_id, current_user)
    if job["status"] != "completed":
        raise HTTPException(status_code=409, detail=f"job status is {job['status']}")
    result = job.get("result")
    decision = job.get("decision")
    finished_at = job.get("finished_at")
    if result is None:
        # After a process restart the in-memory result is gone; the report row
        # written with report_id == job_id is the durable copy.
        report = report_service.get_report(db, job_id)
        if report is not None:
            result = report.result_data
            decision = decision or report.decision
            finished_at = finished_at or (
                report.updated_at.isoformat() if getattr(report, "updated_at", None) else None
            )
    return {
        "job_id": job_id,
        "status": job["status"],
        "decision": decision,
        "result": result,
        "finished_at": finished_at,
    }


@router.get("/v1/jobs/{job_id}/events")
def stream_job_events(job_id: str, current_user: UserDB = Depends(_require_api_user)):
    _require_job_owner(job_id, current_user)
    return StreamingResponse(
        _stream_job_events(job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.get("/v1/jobs/{job_id}/checkpoints")
def list_job_checkpoints(
    job_id: str,
    limit: int = Query(50, ge=1, le=200),
    current_user: UserDB = Depends(_require_api_user),
) -> Dict[str, Any]:
    """List the persisted LangGraph checkpoints of a job (issue #33).

    ``thread_id`` equals ``job_id``, so the history is readable after an API
    restart and from any instance that shares the checkpoint storage.
    """
    _require_job_owner(job_id, current_user)
    try:
        checkpointer = get_checkpointer()
        entries = list_thread_checkpoints(checkpointer, job_id, limit=limit)
        info = describe_checkpointer(checkpointer)
    except Exception as exc:  # pragma: no cover - degraded mode without storage
        logger.warning("Could not read checkpoints for job %s: %s", job_id, exc)
        return {
            "job_id": job_id,
            "thread_id": job_id,
            "available": False,
            "checkpoints": [],
        }
    return {
        "job_id": job_id,
        "thread_id": job_id,
        "available": True,
        "backend": info.get("backend"),
        "checkpoint_count": len(entries),
        "checkpoints": entries,
    }


@router.post("/v1/jobs/{job_id}/retry", response_model=JobStatusResponse)
async def retry_job(job_id: str, current_user: UserDB = Depends(_require_api_user)) -> JobStatusResponse:
    """Manually retry a failed/cancelled job from its persisted snapshot.

    Retrying reuses the same ``job_id``, so the report row (and every downstream
    notification keyed by it) is updated in place instead of duplicated.

    This handler is ``async`` on purpose: ``dispatch_job`` schedules an asyncio
    task, which requires a running event loop on the calling thread.  Sync
    handlers run in a worker thread where ``asyncio.create_task`` raises.
    """
    _require_job_owner(job_id, current_user)
    try:
        task_service.request_retry(job_id)
    except JobNotFoundError:
        raise HTTPException(status_code=404, detail="job not found")
    except MissingJobSnapshotError:
        raise HTTPException(status_code=409, detail="任务缺少参数快照，无法重试，请重新提交分析")
    except InvalidJobTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not dispatch_job(job_id):
        # Dispatch failed after the retry transition: the job was rolled back to
        # pending (or marked failed) by the dispatcher, so no phantom running row.
        raise HTTPException(status_code=409, detail="任务重新分派失败，请稍后重试")
    return _status_response(_get_job(job_id))


@router.post("/v1/jobs/{job_id}/cancel", response_model=JobStatusResponse)
def cancel_job(job_id: str, current_user: UserDB = Depends(_require_api_user)) -> JobStatusResponse:
    """Cancel a pending/running job (terminal ``cancelled`` state)."""
    job = _require_job_owner(job_id, current_user)
    if job.get("status") == "cancelled":
        return _status_response(_get_job(job_id))
    try:
        task_service.cancel_job(job_id)
    except JobNotFoundError:
        raise HTTPException(status_code=404, detail="job not found")
    except InvalidJobTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    cancel_job_task(job_id)
    return _status_response(_get_job(job_id))
