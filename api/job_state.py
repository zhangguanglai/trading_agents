"""Explicit lifecycle state machine for analysis jobs.

The job store (in-memory or Redis) keeps serving SSE/polling traffic, but the
database is the source of truth for a job's lifecycle.  This module owns the
canonical rules that both layers must agree on:

* the set of statuses and the legal transitions between them,
* structured error codes (so the UI can tell "retry later" from "fix config"),
* the exponential-backoff retry policy.

Persistence lives in :mod:`api.job_repository`, orchestration in
:mod:`api.task_service`.  This module is intentionally dependency-free so the
state machine can be unit-tested without a database.

Status naming note: the issue text uses ``done``; the API/SSE contract in use
calls the successful terminal state ``completed``.  We keep ``completed`` to
avoid breaking the frontend and the existing event names (``job.completed``).
"""

from __future__ import annotations

import re
from enum import Enum
from typing import FrozenSet, List, Mapping, Optional, Tuple


class JobStatus(str, Enum):
    """Persisted job statuses."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


STATUS_VALUES: FrozenSet[str] = frozenset(status.value for status in JobStatus)

#: Jobs that a worker/queue may still pick up.
ACTIVE_STATUSES: FrozenSet[str] = frozenset({JobStatus.PENDING.value, JobStatus.RUNNING.value})

#: Jobs that will not change state without an explicit retry.
TERMINAL_STATUSES: FrozenSet[str] = frozenset(
    {JobStatus.COMPLETED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value}
)

#: Legal transitions.  Self-transitions are allowed so that idempotent status
#: writes (progress updates, duplicate terminal events) do not blow up.
#:
#: RUNNING -> PENDING is the crash-recovery edge: a worker's lease expired while
#: the job was still marked running, so the queue puts it back for pickup.
#: FAILED/CANCELLED -> PENDING is the retry edge (manual or automatic).
ALLOWED_TRANSITIONS: Mapping[str, FrozenSet[str]] = {
    JobStatus.PENDING.value: frozenset(
        {
            JobStatus.PENDING.value,
            JobStatus.RUNNING.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        }
    ),
    JobStatus.RUNNING.value: frozenset(
        {
            JobStatus.RUNNING.value,
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
            JobStatus.PENDING.value,
        }
    ),
    JobStatus.COMPLETED.value: frozenset({JobStatus.COMPLETED.value}),
    JobStatus.FAILED.value: frozenset({JobStatus.FAILED.value, JobStatus.PENDING.value, JobStatus.CANCELLED.value}),
    JobStatus.CANCELLED.value: frozenset({JobStatus.CANCELLED.value, JobStatus.PENDING.value}),
}


class InvalidJobTransition(Exception):
    """Raised when a job is asked to move to a status it cannot reach."""

    def __init__(self, job_id: str, current: str, target: str, reason: str = "") -> None:
        self.job_id = job_id
        self.current = current
        self.target = target
        detail = f"cannot transition job {job_id} from {current!r} to {target!r}"
        if reason:
            detail = f"{detail}: {reason}"
        super().__init__(detail)


class JobNotFoundError(LookupError):
    """Raised when a persisted job cannot be found."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__(f"job {job_id} not found")


class MissingJobSnapshotError(RuntimeError):
    """Raised when a job cannot be retried because its parameters were not stored."""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__(f"job {job_id} has no persisted parameter snapshot and cannot be re-queued")


def is_transition_allowed(current: str, target: str) -> bool:
    """Return True when ``current`` may legally move to ``target``."""
    if current == target:
        return current in STATUS_VALUES
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


def validate_transition(current: str, target: str, *, job_id: str = "") -> None:
    """Raise :class:`InvalidJobTransition` when the edge is not in the table."""
    if target not in STATUS_VALUES:
        raise InvalidJobTransition(job_id, current, target, "unknown target status")
    if not is_transition_allowed(current, target):
        raise InvalidJobTransition(job_id, current, target)


# ── Structured error codes ───────────────────────────────────────────────────


class JobErrorCode(str, Enum):
    """Machine-readable failure reasons surfaced by the jobs API."""

    NETWORK_ERROR = "NETWORK_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    PROVIDER_OVERLOADED = "PROVIDER_OVERLOADED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    AUTH_INVALID = "AUTH_INVALID"
    MODEL_UNSUPPORTED = "MODEL_UNSUPPORTED"
    CONTENT_FILTERED = "CONTENT_FILTERED"
    INVALID_PARAMS = "INVALID_PARAMS"
    TIMEOUT = "TIMEOUT"
    CANCELLED = "CANCELLED"
    MISSING_SNAPSHOT = "MISSING_SNAPSHOT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


#: Only transient failures are retried automatically.  Configuration problems
#: (bad key, unsupported model, exhausted budget) would fail identically again.
RETRYABLE_ERROR_CODES: FrozenSet[str] = frozenset(
    {
        JobErrorCode.NETWORK_ERROR.value,
        JobErrorCode.RATE_LIMITED.value,
        JobErrorCode.PROVIDER_OVERLOADED.value,
    }
)

# Order matters: the first matching pattern wins.  Budget/auth checks come
# before the generic rate-limit/5xx checks so "402 Insufficient Balance" is not
# mistaken for a transient failure.
_ERROR_CODE_PATTERNS: List[Tuple[str, JobErrorCode]] = [
    (r"Insufficient Balance|Error code: 402|quota.*exceed|余额不足", JobErrorCode.BUDGET_EXHAUSTED),
    (r"DataInspectionFailed|sensitive words detect|data_inspection", JobErrorCode.CONTENT_FILTERED),
    (r"Error code: 429|too.?many.?requests|throttling|rate.?limit", JobErrorCode.RATE_LIMITED),
    (
        r"Error code: 401|Error code: 403|Authorization Failed|invalid.*api.?key|authentication|Missing credentials",
        JobErrorCode.AUTH_INVALID,
    ),
    (
        r"Unsupported model|invalid_parameter.*model|model.*not.*(exist|found)",
        JobErrorCode.MODEL_UNSUPPORTED,
    ),
    (r"Error code: 5\d\d|overloaded|InternalError|upload file failed", JobErrorCode.PROVIDER_OVERLOADED),
    (
        r"Connection error|peer closed connection|Request timed out|timed?.?out|ConnectTimeout|Connection refused",
        JobErrorCode.NETWORK_ERROR,
    ),
    (r"ValueError|ValidationError|invalid param|参数错误|invalid (symbol|ticker)", JobErrorCode.INVALID_PARAMS),
    (r"硬性运行上限|reached.*hard.*limit", JobErrorCode.TIMEOUT),
]


def classify_error(message: Optional[str]) -> JobErrorCode:
    """Map a raw error string onto a structured error code."""
    if not message:
        return JobErrorCode.INTERNAL_ERROR
    for pattern, code in _ERROR_CODE_PATTERNS:
        if re.search(pattern, message, re.IGNORECASE):
            return code
    return JobErrorCode.INTERNAL_ERROR


def is_retryable(error_code: Optional[str]) -> bool:
    return bool(error_code) and error_code in RETRYABLE_ERROR_CODES


# ── Retry policy ─────────────────────────────────────────────────────────────

DEFAULT_RETRY_BASE_SECONDS = 30
DEFAULT_RETRY_MAX_SECONDS = 300


def retry_delay_seconds(
    attempt: int,
    *,
    base: int = DEFAULT_RETRY_BASE_SECONDS,
    cap: int = DEFAULT_RETRY_MAX_SECONDS,
) -> int:
    """Exponential backoff (1-based ``attempt``) capped at ``cap`` seconds."""
    attempt = max(1, int(attempt))
    if base <= 0:
        return 0
    delay = base * (2 ** (attempt - 1))
    return int(min(cap, delay))


# ── Progress mapping ─────────────────────────────────────────────────────────

#: Phase -> coarse progress percentage.  Phase names match the milestone stages
#: emitted by ``AgentProgressTracker`` so the SSE timeline and the persisted
#: progress stay in sync.
PHASE_PROGRESS: Mapping[str, int] = {
    "queued": 0,
    "initializing": 5,
    "analysis": 10,
    "market_analysis": 20,
    "sentiment_analysis": 30,
    "news_analysis": 40,
    "fundamentals_analysis": 50,
    "research_decision": 65,
    "trader_plan": 80,
    "risk_assessment": 90,
    "final_decision": 95,
    "finalizing": 98,
    "done": 100,
}


def progress_for_phase(phase: Optional[str], default: int = 0) -> int:
    return PHASE_PROGRESS.get(phase or "", default)


#: Event name emitted for each resulting status.  ``job.retry``/``job.requeued``
#: distinguish a PENDING transition caused by retry/recovery from a fresh job.
STATUS_EVENT_NAMES: Mapping[str, str] = {
    JobStatus.RUNNING.value: "job.running",
    JobStatus.COMPLETED.value: "job.completed",
    JobStatus.FAILED.value: "job.failed",
    JobStatus.CANCELLED.value: "job.cancelled",
    JobStatus.PENDING.value: "job.requeued",
}
