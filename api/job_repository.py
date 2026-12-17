"""SQL persistence helpers for the job lifecycle.

Kept separate from :mod:`api.task_service` so the transition rules can be
exercised against a plain ``Session`` in unit tests, and so the service layer
does not depend on FastAPI/global state.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.database import JobDB, JobEventDB
from api.job_state import JobStatus, is_retryable, progress_for_phase

#: Fields that belong to the persisted row.  Anything else (result payloads,
#: scheduling counters, ...) is store-only and mirrored as-is.
DB_FIELDS = frozenset(
    {
        "status",
        "user_id",
        "symbol",
        "trade_date",
        "phase",
        "progress",
        "error_code",
        "error_message",
        "retry_count",
        "max_retries",
        "next_retry_at",
        "lease_owner",
        "lease_expires_at",
        "request_source",
        "params",
        "started_at",
        "finished_at",
        "created_at",
    }
)

#: Legacy callers pass ``error=`` and ``traceback=``; map the former onto the
#: structured column.
FIELD_ALIASES = {"error": "error_message"}


def to_iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def to_datetime(value: Any) -> Optional[datetime]:
    """Coerce ISO strings / datetimes into naive UTC datetimes."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed
    return None


def serialize_job(row: JobDB) -> Dict[str, Any]:
    """Public, JSON-friendly view of a job row."""
    view: Dict[str, Any] = {
        "job_id": row.id,
        "user_id": row.user_id,
        "status": row.status,
        "phase": row.phase,
        "progress": int(row.progress or 0),
        "error": row.error_message,
        "error_code": row.error_code,
        "error_message": row.error_message,
        "retry_count": int(row.retry_count or 0),
        "max_retries": int(row.max_retries or 0),
        "retryable": is_retryable(row.error_code),
        "next_retry_at": to_iso(row.next_retry_at),
        "request_source": row.request_source,
        "symbol": row.symbol,
        "trade_date": row.trade_date,
        "params": row.params,
        "lease_owner": row.lease_owner,
        "lease_expires_at": to_iso(row.lease_expires_at),
        "version": int(row.version or 1),
        "created_at": to_iso(row.created_at),
        "updated_at": to_iso(row.updated_at),
        "started_at": to_iso(row.started_at),
        "finished_at": to_iso(row.finished_at),
        # A retry re-runs from the stored snapshot, so no snapshot => no retry.
        "can_retry": row.status in (JobStatus.FAILED.value, JobStatus.CANCELLED.value) and bool(row.params),
    }
    return view


def get_job(db: Session, job_id: str) -> Optional[JobDB]:
    return db.query(JobDB).filter(JobDB.id == job_id).first()


def create_job_row(
    db: Session,
    *,
    job_id: str,
    status: str,
    now: datetime,
    **fields: Any,
) -> JobDB:
    row = JobDB(
        id=job_id,
        status=status,
        version=1,
        created_at=now,
        updated_at=now,
        **{key: value for key, value in fields.items() if key in DB_FIELDS},
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def update_job_cas(
    db: Session,
    row: JobDB,
    fields: Dict[str, Any],
    *,
    now: datetime,
) -> int:
    """Optimistic update guarded by the row's current status+version.

    Returns the number of updated rows (0 means another writer won the race).
    """
    values = {key: value for key, value in fields.items() if key in DB_FIELDS}
    values["updated_at"] = now
    values["version"] = int(row.version or 1) + 1
    updated = (
        db.query(JobDB)
        .filter(
            JobDB.id == row.id,
            JobDB.status == row.status,
            JobDB.version == row.version,
        )
        .update(values, synchronize_session=False)
    )
    db.commit()
    if updated:
        db.refresh(row)
    else:
        db.expire(row)
    return int(updated or 0)


def append_event(
    db: Session,
    *,
    job_id: str,
    event: str,
    dedupe_key: str,
    payload: Optional[Dict[str, Any]],
    now: datetime,
) -> bool:
    """Insert a lifecycle event once. Returns False when it already exists."""
    row = JobEventDB(
        job_id=job_id,
        event=event,
        dedupe_key=dedupe_key,
        payload=payload,
        created_at=now,
    )
    db.add(row)
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def list_events(db: Session, job_id: str, *, limit: int = 200) -> List[Dict[str, Any]]:
    rows = db.query(JobEventDB).filter(JobEventDB.job_id == job_id).order_by(JobEventDB.id.asc()).limit(limit).all()
    return [
        {
            "event": row.event,
            "data": row.payload,
            "timestamp": to_iso(row.created_at),
        }
        for row in rows
    ]


def list_due_jobs(db: Session, now: datetime, *, limit: int = 20) -> List[JobDB]:
    """Jobs the queue may pick up: fresh pending work or due retries."""
    due_filter = or_(
        and_(
            JobDB.status == JobStatus.PENDING.value,
            or_(JobDB.next_retry_at.is_(None), JobDB.next_retry_at <= now),
        ),
        and_(
            JobDB.status == JobStatus.FAILED.value,
            JobDB.next_retry_at.isnot(None),
            JobDB.next_retry_at <= now,
        ),
    )
    return db.query(JobDB).filter(due_filter).order_by(JobDB.created_at.asc()).limit(limit).all()


def list_running_jobs(db: Session) -> List[JobDB]:
    return db.query(JobDB).filter(JobDB.status == JobStatus.RUNNING.value).all()


def final_progress_fields() -> Dict[str, Any]:
    return {"phase": "done", "progress": progress_for_phase("done", 100)}
