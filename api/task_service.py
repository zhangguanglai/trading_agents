"""Service layer for the persisted analysis-job lifecycle.

Everything that mutates a job's state goes through this module: routers enqueue
jobs here, the runner reports progress here, and the queue claims/retries here.
API handlers must not write job rows directly.

Design notes
------------
* The database is the source of truth.  The in-memory/Redis ``JobStore`` remains
  the SSE/polling transport and is kept in sync (write-through mirror).
* Transitions are validated against :data:`api.job_state.ALLOWED_TRANSITIONS`
  and applied with a compare-and-swap on ``(status, version)`` so two worker
  processes cannot both claim the same job.
* Lifecycle events are appended to ``job_events`` with a per-transition dedupe
  key, making event persistence idempotent under retries.
* Auto-retry is limited to transient error codes and requires a persisted
  parameter snapshot, so a retry can rebuild the run after a restart.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from api import job_repository as repo
from api.database import JobDB
from api.job_state import (
    DEFAULT_RETRY_BASE_SECONDS,
    DEFAULT_RETRY_MAX_SECONDS,
    InvalidJobTransition,
    JobErrorCode,
    JobNotFoundError,
    JobStatus,
    MissingJobSnapshotError,
    STATUS_EVENT_NAMES,
    classify_error,
    is_retryable,
    progress_for_phase,
    retry_delay_seconds,
    validate_transition,
)

logger = logging.getLogger(__name__)

#: Per-process identity stored in ``jobs.lease_owner``.  Any worker may recover a
#: job whose lease expired, but never one it still owns itself.
_PROCESS_OWNER = os.getenv("TA_JOB_OWNER") or f"{os.getpid()}-{uuid.uuid4().hex[:8]}"

DEFAULT_MAX_RETRIES = 2


def process_owner() -> str:
    return _PROCESS_OWNER


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def default_max_retries() -> int:
    return max(0, _env_int("TA_JOB_MAX_RETRIES", DEFAULT_MAX_RETRIES))


def lease_seconds() -> int:
    return max(1, _env_int("TA_JOB_LEASE_SECONDS", 120))


def scheduler_lease_seconds() -> int:
    """Lease for jobs executed outside the heartbeating queue (scheduler).

    The scheduler runs one analysis per job without a lease heartbeat, so its
    lease must cover the whole possible lifetime; otherwise the API queue would
    reclaim a live job after ``TA_JOB_LEASE_SECONDS`` and fail it for a missing
    snapshot.  ``TA_JOB_HARD_TIMEOUT`` is the upper bound of a run.
    """
    hard_timeout = _env_int("TA_JOB_HARD_TIMEOUT", 7200)
    if hard_timeout <= 0:
        hard_timeout = 24 * 3600
    return max(lease_seconds(), hard_timeout + 600)


def retry_base_seconds() -> int:
    return _env_int("TA_JOB_RETRY_BASE_SECONDS", DEFAULT_RETRY_BASE_SECONDS)


def retry_max_seconds() -> int:
    return _env_int("TA_JOB_RETRY_MAX_SECONDS", DEFAULT_RETRY_MAX_SECONDS)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcnow() -> datetime:
    """Public clock used by the queue (keeps tests able to freeze time)."""
    return _now()


def _resolve_db_ctx() -> Callable[[], Any]:
    """Resolve the DB session factory at call time.

    Resolving through ``api.main`` keeps existing test patch targets
    (``api.main.get_db_ctx``) effective, while the fallback keeps the service
    usable from the scheduler/CLI where ``api.main`` may not be imported yet.
    """
    try:
        import api.main as _main

        ctx = getattr(_main, "get_db_ctx", None)
        if ctx is not None:
            return ctx
    except Exception:  # pragma: no cover - import guard
        pass
    from api.database import get_db_ctx

    return get_db_ctx


# ── Store mirroring (SSE / polling transport) ────────────────────────────────


def _mirror_store(job_id: str, fields: Dict[str, Any]) -> None:
    if not fields:
        return
    # ``set_job(job_id, **fields)`` -- a stored "job_id" field would collide.
    payload = {key: value for key, value in fields.items() if key != "job_id"}
    if not payload:
        return
    try:
        from api.job_runtime import get_job_store

        get_job_store().set_job(job_id, **payload)
    except Exception:  # pragma: no cover - store is best-effort
        logger.debug("Could not mirror job %s into the job store", job_id, exc_info=True)


def publish_event(job_id: str, event: str, data: Dict[str, Any]) -> None:
    """Push an SSE event through the active job store (best effort)."""
    try:
        from api.job_runtime import get_job_store

        get_job_store().emit_event(job_id, event, data)
    except Exception:  # pragma: no cover
        logger.debug("Could not publish %s for job %s", event, job_id, exc_info=True)


def record_event(
    job_id: str,
    event: str,
    payload: Optional[Dict[str, Any]],
    *,
    dedupe_key: Optional[str] = None,
) -> bool:
    """Persist a lifecycle event once (idempotent via unique dedupe key)."""
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            return repo.append_event(
                db,
                job_id=job_id,
                event=event,
                dedupe_key=dedupe_key or event,
                payload=payload,
                now=_now(),
            )
    except Exception:  # pragma: no cover - audit logging must never fail the job
        logger.debug("Could not persist event %s for job %s", event, job_id, exc_info=True)
        return False


# ── Field coercion ───────────────────────────────────────────────────────────

_DATETIME_FIELDS = frozenset({"created_at", "started_at", "finished_at", "next_retry_at", "lease_expires_at"})
_INT_FIELDS = frozenset({"progress", "retry_count", "max_retries"})

#: Parameter snapshot allowlist: only these AnalyzeRequest fields are persisted,
#: then any secret-looking key is stripped recursively.
_REQUEST_SNAPSHOT_KEYS = frozenset(
    {
        "symbol",
        "trade_date",
        "selected_analysts",
        "config_overrides",
        "dry_run",
        "query",
        "horizons",
        "user_intent",
        "objective",
        "risk_profile",
        "investment_horizon",
        "cash_available",
        "current_position",
        "current_position_pct",
        "average_cost",
        "max_loss_pct",
        "constraints",
        "user_notes",
    }
)
_CONFIG_SNAPSHOT_KEYS = frozenset(
    {
        "llm_provider",
        "deep_think_llm",
        "quick_think_llm",
        "backend_url",
        "max_debate_rounds",
        "max_risk_discuss_rounds",
    }
)
_SECRET_KEY_PATTERN = re.compile(r"api[_-]?key|secret|token|password|credential|webhook", re.IGNORECASE)


def _scrub_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _scrub_secrets(item) for key, item in value.items() if not _SECRET_KEY_PATTERN.search(str(key))}
    if isinstance(value, list):
        return [_scrub_secrets(item) for item in value]
    return value


def sanitize_job_params(params: Any) -> Any:
    """Trim a job's parameter snapshot to an allowlist and strip secrets.

    ``config_overrides`` accepts arbitrary client JSON; persisting it verbatim
    could store an ``api_key`` in plaintext, so only runtime-config keys survive.
    """
    if not isinstance(params, dict):
        return params
    cleaned = dict(params)
    request = cleaned.get("request")
    if isinstance(request, dict):
        trimmed = {key: value for key, value in request.items() if key in _REQUEST_SNAPSHOT_KEYS}
        overrides = trimmed.get("config_overrides")
        if isinstance(overrides, dict):
            trimmed["config_overrides"] = {
                key: value for key, value in overrides.items() if key in _CONFIG_SNAPSHOT_KEYS
            }
        cleaned["request"] = trimmed
    return _scrub_secrets(cleaned)


def _coerce_db_value(field: str, value: Any) -> Any:
    if field in _DATETIME_FIELDS:
        return repo.to_datetime(value)
    if field in _INT_FIELDS and value is not None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return value


def _split_fields(fields: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split incoming update fields into DB columns and store-only fields."""
    db_fields: Dict[str, Any] = {}
    store_fields = dict(fields)
    for key, value in fields.items():
        target = repo.FIELD_ALIASES.get(key, key)
        if target in repo.DB_FIELDS:
            db_fields[target] = _coerce_db_value(target, value)
        if key == "error":
            store_fields["error"] = value
    return db_fields, store_fields


def _snapshot_dry_run(params: Any) -> bool:
    if not isinstance(params, dict):
        return False
    request = params.get("request")
    return isinstance(request, dict) and bool(request.get("dry_run"))


def _should_auto_retry(row: JobDB, error_code: str) -> bool:
    if not is_retryable(error_code):
        return False
    if not row.params or _snapshot_dry_run(row.params):
        return False
    return int(row.retry_count or 0) < int(row.max_retries or 0)


# ── Transition engine ────────────────────────────────────────────────────────


def _apply_transition(
    db: Any,
    row: JobDB,
    target: str,
    db_fields: Dict[str, Any],
    *,
    now: datetime,
    event_name: Optional[str] = None,
    event_payload: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Apply one transition and report whether this writer won the CAS.

    Returns ``(view, won)``.  ``won`` is False when another writer changed the
    row first; if that writer already moved it to ``target`` the write is
    idempotent, otherwise :class:`InvalidJobTransition` is raised.
    """
    previous = row.status
    validate_transition(previous, target, job_id=row.id)
    if previous == target:
        # Same-status short circuit: no version bump, no duplicate event.
        return repo.serialize_job(row), True

    fields: Dict[str, Any] = dict(db_fields)
    fields["status"] = target
    auto_retry_at: Optional[datetime] = None

    if target == JobStatus.RUNNING.value:
        fields.setdefault("started_at", row.started_at or now)
        fields["finished_at"] = None
        fields["lease_owner"] = db_fields.get("lease_owner") or process_owner()
        fields["lease_expires_at"] = db_fields.get("lease_expires_at") or (now + timedelta(seconds=lease_seconds()))
        # A new attempt starts clean; the previous error stays in job_events.
        fields.setdefault("error_code", None)
        fields.setdefault("error_message", None)
        phase = db_fields.get("phase") or row.phase or "initializing"
        fields["phase"] = phase
        fields.setdefault("progress", progress_for_phase(phase, int(row.progress or 0)))
    elif target == JobStatus.COMPLETED.value:
        fields.update(
            phase="done",
            progress=progress_for_phase("done", 100),
            finished_at=now,
            error_code=None,
            error_message=None,
            lease_owner=None,
            lease_expires_at=None,
            next_retry_at=None,
        )
    elif target == JobStatus.FAILED.value:
        error_message = db_fields.get("error_message", row.error_message)
        error_code = db_fields.get("error_code") or classify_error(error_message).value
        fields["error_message"] = error_message
        fields["error_code"] = error_code
        fields["finished_at"] = now
        fields["lease_owner"] = None
        fields["lease_expires_at"] = None
        if _should_auto_retry(row, error_code):
            delay = retry_delay_seconds(
                int(row.retry_count or 0) + 1,
                base=retry_base_seconds(),
                cap=retry_max_seconds(),
            )
            auto_retry_at = now + timedelta(seconds=delay)
            fields["next_retry_at"] = auto_retry_at
    elif target == JobStatus.CANCELLED.value:
        fields.update(
            finished_at=now,
            error_code=JobErrorCode.CANCELLED.value,
            error_message=db_fields.get("error_message") or "任务已取消（cancelled）",
            lease_owner=None,
            lease_expires_at=None,
            next_retry_at=None,
        )
    elif target == JobStatus.PENDING.value:
        # Retry / crash recovery starts over from the queue: reset coarse
        # progress so the UI does not show the previous attempt's phase.
        fields.update(phase="queued", progress=0)
        fields.setdefault("lease_owner", None)
        fields.setdefault("lease_expires_at", None)
        if "finished_at" not in db_fields:
            fields["finished_at"] = None

    updated = repo.update_job_cas(db, row, fields, now=now)
    if updated == 0:
        current = repo.get_job(db, row.id)
        if current is not None and current.status == target:
            # Another writer already reached the target: idempotent, no event.
            return repo.serialize_job(current), False
        current_status = current.status if current is not None else previous
        raise InvalidJobTransition(row.id, current_status, target, "concurrent state change")

    view = repo.serialize_job(row)
    version = view["version"]
    event = event_name or STATUS_EVENT_NAMES.get(target, f"job.{target}")
    payload = dict(event_payload or {})
    payload.setdefault("job_id", row.id)
    payload.setdefault("status", target)
    payload.setdefault("previous_status", previous)
    if target == JobStatus.FAILED.value:
        payload.setdefault("error", view.get("error_message"))
        payload.setdefault("error_code", view.get("error_code"))
        payload.setdefault("retryable", view.get("retryable"))
    record_event(row.id, event, payload, dedupe_key=f"{event}:{version}")

    if auto_retry_at is not None:
        retry_payload = {
            "job_id": row.id,
            "status": target,
            "retry_count": view.get("retry_count"),
            "next_retry_at": repo.to_iso(auto_retry_at),
            "error_code": view.get("error_code"),
        }
        record_event(
            row.id,
            "job.retry_scheduled",
            retry_payload,
            dedupe_key=f"job.retry_scheduled:{version}",
        )
        publish_event(row.id, "job.retry_scheduled", retry_payload)
    return view, True


# ── Public API ───────────────────────────────────────────────────────────────


def create_job(
    job_id: str,
    *,
    user_id: Optional[str] = None,
    symbol: Optional[str] = None,
    trade_date: Optional[str] = None,
    params: Optional[Dict[str, Any]] = None,
    request_source: str = "api",
    max_retries: Optional[int] = None,
) -> Dict[str, Any]:
    """Persist a new pending job and mirror it into the job store."""
    now = _now()
    params = sanitize_job_params(params)
    fields: Dict[str, Any] = {
        "user_id": user_id,
        "symbol": symbol,
        "trade_date": trade_date,
        "phase": "queued",
        "progress": 0,
        "retry_count": 0,
        "max_retries": default_max_retries() if max_retries is None else int(max_retries),
        "request_source": request_source,
        "params": params,
    }
    view: Optional[Dict[str, Any]] = None
    created = False
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None:
                row = repo.create_job_row(db, job_id=job_id, status=JobStatus.PENDING.value, now=now, **fields)
                created = True
            view = repo.serialize_job(row)
    except Exception:  # pragma: no cover - degraded mode without DB
        logger.warning("Could not persist job %s; falling back to store only", job_id, exc_info=True)

    mirror = {
        "user_id": user_id,
        "status": JobStatus.PENDING.value,
        "phase": "queued",
        "progress": 0,
        "retry_count": 0,
        "max_retries": fields["max_retries"],
        "request_source": request_source,
        "symbol": symbol,
        "trade_date": trade_date,
        "created_at": repo.to_iso(now),
        "started_at": None,
        "finished_at": None,
        "error": None,
        "error_code": None,
        "error_message": None,
        "next_retry_at": None,
        "can_retry": False,
    }
    if view is not None:
        mirror.update({key: value for key, value in view.items() if value is not None or key in mirror})
    _mirror_store(job_id, mirror)

    if created:
        record_event(
            job_id,
            "job.created",
            {"job_id": job_id, "symbol": symbol, "trade_date": trade_date, "status": JobStatus.PENDING.value},
            dedupe_key="job.created:1",
        )
        publish_event(job_id, "job.created", {"job_id": job_id, "symbol": symbol, "trade_date": trade_date})
    return view or mirror


def apply_update(job_id: str, **fields: Any) -> Dict[str, Any]:
    """Persist an arbitrary field update, validating status transitions.

    This is the low-level entry point behind ``api.job_runtime._set_job``.
    Illegal transitions raise :class:`api.job_state.InvalidJobTransition`.
    """
    status_value = fields.pop("status", None)
    if status_value is not None:
        status_value = str(status_value)
    db_fields, store_fields = _split_fields(fields)
    view: Optional[Dict[str, Any]] = None
    now = _now()

    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None:
                # ``created_at`` is passed explicitly to avoid passing it twice.
                created_at = db_fields.pop("created_at", None)
                if status_value == JobStatus.RUNNING.value:
                    # Bootstrap of a directly-started run (legacy/scheduler):
                    # stamp an owner + lease so the API persistent queue does
                    # not treat this live job as an orphan and reclaim it.
                    db_fields.setdefault("lease_owner", process_owner())
                    db_fields.setdefault(
                        "lease_expires_at",
                        now + timedelta(seconds=scheduler_lease_seconds()),
                    )
                row = repo.create_job_row(
                    db,
                    job_id=job_id,
                    status=status_value or JobStatus.PENDING.value,
                    now=repo.to_datetime(created_at) or now,
                    **db_fields,
                )
                view = repo.serialize_job(row)
                if status_value:
                    record_event(
                        job_id,
                        STATUS_EVENT_NAMES.get(status_value, f"job.{status_value}"),
                        {"job_id": job_id, "status": status_value},
                        dedupe_key=f"boot:{status_value}:{view['version']}",
                    )
            elif status_value and status_value != row.status:
                view, _won = _apply_transition(db, row, status_value, db_fields, now=now)
            else:
                if db_fields:
                    repo.update_job_cas(db, row, db_fields, now=now)
                view = repo.serialize_job(row)
    except Exception as exc:
        if isinstance(exc, InvalidJobTransition):
            raise
        logger.warning("Job persistence unavailable for %s; store-only update", job_id, exc_info=True)

    mirror: Dict[str, Any] = dict(store_fields)
    if status_value is not None:
        mirror["status"] = status_value
    if view is not None:
        mirror["status"] = view["status"]
        for key in (
            "user_id",
            "symbol",
            "trade_date",
            "phase",
            "progress",
            "error_code",
            "error_message",
            "retry_count",
            "max_retries",
            "retryable",
            "next_retry_at",
            "can_retry",
            "started_at",
            "finished_at",
            "created_at",
            "request_source",
            "version",
        ):
            if key in view and (
                view[key] is not None or key in ("progress", "retry_count", "max_retries", "can_retry", "retryable")
            ):
                mirror[key] = view[key]
        if view.get("error_message") is not None:
            mirror["error"] = view["error_message"]
        elif view["status"] in (JobStatus.RUNNING.value, JobStatus.COMPLETED.value):
            mirror["error"] = None
    _mirror_store(job_id, mirror)
    return view or {}


def claim_job(job_id: str, *, owner: Optional[str] = None, lease_ttl: Optional[int] = None) -> bool:
    """Atomically claim a pending job for execution.

    Returns False when the job is already running, is owned by another worker,
    or has a future retry time.  ``lease_ttl`` overrides the default lease for
    processes that do not heartbeat (e.g. the scheduler).  When the job has no
    persisted row (legacy store-only flow) execution is allowed so behaviour is
    unchanged if the database is unavailable.
    """
    owner = owner or process_owner()
    now = _now()
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None:
                return True
            if row.status == JobStatus.RUNNING.value:
                # Already claimed/running: never start a second runner for it.
                return False
            if row.status != JobStatus.PENDING.value:
                return False
            if row.next_retry_at is not None and row.next_retry_at > now:
                return False
            _view, won = _apply_transition(
                db,
                row,
                JobStatus.RUNNING.value,
                {
                    "lease_owner": owner,
                    "lease_expires_at": now + timedelta(seconds=lease_ttl if lease_ttl else lease_seconds()),
                    "phase": "initializing",
                },
                now=now,
            )
            if won:
                # Keep the store mirror authoritative for immediate status reads.
                _publish_view(job_id, _view)
            return bool(won)
    except Exception:
        # Fail closed: without a successful CAS we cannot prove exclusivity, and
        # a second runner must never start (QA B2).
        logger.warning("Could not claim job %s", job_id, exc_info=True)
        return False


def fail_job(job_id: str, *, error_code: str, error_message: str) -> Optional[Dict[str, Any]]:
    """Mark a claimed job as failed without running the workflow."""
    now = _now()
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None or row.status != JobStatus.RUNNING.value:
                return None
            view, _won = _apply_transition(
                db,
                row,
                JobStatus.FAILED.value,
                {"error_code": error_code, "error_message": error_message},
                now=now,
            )
    except Exception:
        logger.warning("Could not mark job %s as failed", job_id, exc_info=True)
        return None
    _publish_view(job_id, view)
    publish_event(job_id, "job.failed", {"job_id": job_id, "error": error_message, "error_code": error_code})
    return view


def begin_retry(job_id: str) -> Optional[Dict[str, Any]]:
    """Move a due failed job back to pending and bump the retry counter."""
    now = _now()
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None or row.status != JobStatus.FAILED.value:
                return None
            fields = {
                "retry_count": int(row.retry_count or 0) + 1,
                "next_retry_at": None,
                "error_code": None,
                "error_message": None,
                "finished_at": None,
            }
            view, won = _apply_transition(
                db,
                row,
                JobStatus.PENDING.value,
                fields,
                now=now,
                event_name="job.retry",
                event_payload={"retry_count": fields["retry_count"]},
            )
            if not won:
                return None
    except Exception:
        logger.warning("Could not schedule retry for job %s", job_id, exc_info=True)
        return None
    _publish_view(job_id, view)
    publish_event(job_id, "job.retry", {"job_id": job_id, "retry_count": view.get("retry_count")})
    return view


def request_retry(job_id: str) -> Dict[str, Any]:
    """Manual retry: failed/cancelled -> pending, then caller re-dispatches."""
    now = _now()
    ctx = _resolve_db_ctx()
    with ctx() as db:
        row = repo.get_job(db, job_id)
        if row is None:
            raise JobNotFoundError(job_id)
        if not row.params:
            raise MissingJobSnapshotError(job_id)
        if row.status not in (JobStatus.FAILED.value, JobStatus.CANCELLED.value):
            raise InvalidJobTransition(
                job_id, row.status, JobStatus.PENDING.value, "only failed or cancelled jobs can be retried"
            )
        fields = {
            "retry_count": int(row.retry_count or 0) + 1,
            "next_retry_at": None,
            "error_code": None,
            "error_message": None,
            "finished_at": None,
        }
        view, won = _apply_transition(
            db,
            row,
            JobStatus.PENDING.value,
            fields,
            now=now,
            event_name="job.retry",
            event_payload={"retry_count": fields["retry_count"], "manual": True},
        )
        if not won:
            raise InvalidJobTransition(job_id, row.status, JobStatus.PENDING.value, "job changed concurrently")
    _publish_view(job_id, view)
    publish_event(job_id, "job.retry", {"job_id": job_id, "retry_count": view.get("retry_count"), "manual": True})
    return view


def cancel_job(job_id: str) -> Dict[str, Any]:
    """Cancel a pending/running job and mark its report as failed."""
    now = _now()
    ctx = _resolve_db_ctx()
    with ctx() as db:
        row = repo.get_job(db, job_id)
        if row is None:
            raise JobNotFoundError(job_id)
        if row.status == JobStatus.CANCELLED.value:
            # Same-status short circuit: no second event, no report rewrite.
            return repo.serialize_job(row)
        view, won = _apply_transition(db, row, JobStatus.CANCELLED.value, {}, now=now)
        if not won:
            raise InvalidJobTransition(job_id, row.status, JobStatus.CANCELLED.value, "job changed concurrently")
    _publish_view(job_id, view)
    publish_event(job_id, "job.cancelled", {"job_id": job_id, "error_code": view.get("error_code")})
    _mark_report_cancelled(job_id)
    return view


def mark_phase(job_id: str, phase: str, progress: Optional[int] = None) -> None:
    """Persist coarse progress (called from agent milestones)."""
    now = _now()
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None or row.status != JobStatus.RUNNING.value:
                return
            fields = {
                "phase": phase,
                "progress": int(
                    progress if progress is not None else progress_for_phase(phase, int(row.progress or 0))
                ),
            }
            repo.update_job_cas(db, row, fields, now=now)
            view = repo.serialize_job(row)
    except Exception:  # pragma: no cover - progress is best-effort
        logger.debug("Could not persist phase %s for job %s", phase, job_id, exc_info=True)
        return
    _mirror_store(job_id, {"phase": view["phase"], "progress": view["progress"], "status": view["status"]})


def load_job(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            return repo.serialize_job(row) if row is not None else None
    except Exception:  # pragma: no cover
        logger.debug("Could not load job %s", job_id, exc_info=True)
        return None


def load_job_view(job_id: str) -> Optional[Dict[str, Any]]:
    return load_job(job_id)


def list_job_events(job_id: str, *, limit: int = 200) -> List[Dict[str, Any]]:
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            return repo.list_events(db, job_id, limit=limit)
    except Exception:  # pragma: no cover
        return []


def list_due_jobs(*, limit: int = 20) -> List[Dict[str, Any]]:
    now = _now()
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            return [repo.serialize_job(row) for row in repo.list_due_jobs(db, now, limit=limit)]
    except Exception:  # pragma: no cover
        logger.debug("Could not list due jobs", exc_info=True)
        return []


def requeue_stale_running(*, owner: Optional[str] = None, now: Optional[datetime] = None) -> List[str]:
    """Requeue running jobs whose worker lease expired (crash recovery)."""
    owner = owner or process_owner()
    now = now or _now()
    requeued: List[str] = []
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            for row in repo.list_running_jobs(db):
                if row.lease_owner == owner:
                    continue
                # A missing lease is treated as expired: rows claimed by a dead
                # worker (or bootstrapped externally) must be recoverable.
                if row.lease_expires_at is not None and row.lease_expires_at >= now:
                    continue
                try:
                    _view, won = _apply_transition(
                        db,
                        row,
                        JobStatus.PENDING.value,
                        {"next_retry_at": None},
                        now=now,
                        event_name="job.requeued",
                        event_payload={"previous_owner": row.lease_owner},
                    )
                except Exception:
                    logger.warning("Could not requeue stale job %s", row.id, exc_info=True)
                    continue
                if not won:
                    continue
                _publish_view(row.id, _view)
                requeued.append(row.id)
    except Exception:  # pragma: no cover
        logger.warning("Could not scan for stale jobs", exc_info=True)
    return requeued


def heartbeat(*, owner: Optional[str] = None, now: Optional[datetime] = None) -> int:
    """Refresh leases for jobs this process is running."""
    owner = owner or process_owner()
    now = now or _now()
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            rows = db.query(JobDB).filter(JobDB.status == JobStatus.RUNNING.value, JobDB.lease_owner == owner).all()
            expires = now + timedelta(seconds=lease_seconds())
            for row in rows:
                row.lease_expires_at = expires
                row.updated_at = now
            if rows:
                db.commit()
            return len(rows)
    except Exception:  # pragma: no cover
        logger.debug("Job heartbeat failed", exc_info=True)
        return 0


def release_claim(job_id: str, *, owner: Optional[str] = None) -> bool:
    """Return a claimed-but-not-started job to ``pending``.

    Used when dispatch itself fails (e.g. no running event loop): leaving the
    row ``running`` with a lease would produce a phantom job the UI reports as
    in-progress forever.
    """
    owner = owner or process_owner()
    now = _now()
    view: Optional[Dict[str, Any]] = None
    try:
        ctx = _resolve_db_ctx()
        with ctx() as db:
            row = repo.get_job(db, job_id)
            if row is None or row.status != JobStatus.RUNNING.value:
                return False
            if row.lease_owner not in (None, owner):
                return False
            view, won = _apply_transition(
                db,
                row,
                JobStatus.PENDING.value,
                {"next_retry_at": None},
                now=now,
                event_name="job.requeued",
                event_payload={"reason": "dispatch_failed"},
            )
            if not won:
                return False
    except Exception:
        logger.warning("Could not release claim for job %s", job_id, exc_info=True)
        return False
    _publish_view(job_id, view)
    publish_event(job_id, "job.requeued", {"job_id": job_id, "reason": "dispatch_failed"})
    return True


def is_job_running(job_id: str, *, owner: Optional[str] = None) -> bool:
    """True while the persisted job is running and (optionally) owned by us."""
    job = load_job(job_id)
    if job is None:
        return True  # no persisted state (legacy/DB down): do not block the run
    if job.get("status") != JobStatus.RUNNING.value:
        return False
    if owner is not None and job.get("lease_owner") not in (None, owner):
        return False
    return True


def _publish_view(job_id: str, view: Dict[str, Any]) -> None:
    _mirror_store(
        job_id,
        {
            "user_id": view.get("user_id"),
            "symbol": view.get("symbol"),
            "trade_date": view.get("trade_date"),
            "request_source": view.get("request_source"),
            "created_at": view.get("created_at"),
            "status": view.get("status"),
            "phase": view.get("phase"),
            "progress": view.get("progress"),
            "retry_count": view.get("retry_count"),
            "max_retries": view.get("max_retries"),
            "next_retry_at": view.get("next_retry_at"),
            "error": view.get("error_message"),
            "error_code": view.get("error_code"),
            "error_message": view.get("error_message"),
            "can_retry": view.get("can_retry"),
            "started_at": view.get("started_at"),
            "finished_at": view.get("finished_at"),
        },
    )


def _mark_report_cancelled(job_id: str) -> None:
    try:
        from api.services import report_service

        ctx = _resolve_db_ctx()
        with ctx() as db:
            report_service.mark_report_failed(db, job_id, "任务已取消（cancelled）")
    except Exception:  # pragma: no cover - report may not exist yet
        logger.debug("Could not mark report %s as cancelled", job_id, exc_info=True)
