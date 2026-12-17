"""Unit tests for the explicit job state machine (Issue #32)."""

from __future__ import annotations

import pytest

from api.job_state import (
    ALLOWED_TRANSITIONS,
    PHASE_PROGRESS,
    InvalidJobTransition,
    JobErrorCode,
    JobStatus,
    classify_error,
    is_retryable,
    is_transition_allowed,
    progress_for_phase,
    retry_delay_seconds,
    validate_transition,
)

#: Independently written expectation table so an accidental edit to
#: ALLOWED_TRANSITIONS is caught rather than silently mirrored.
EXPECTED_TRANSITIONS = {
    "pending": {"pending", "running", "failed", "cancelled"},
    "running": {"running", "completed", "failed", "cancelled", "pending"},
    "completed": {"completed"},
    "failed": {"failed", "pending", "cancelled"},
    "cancelled": {"cancelled", "pending"},
}


def test_transition_table_matches_documented_lifecycle():
    for current in JobStatus:
        for target in JobStatus:
            expected = target.value in EXPECTED_TRANSITIONS[current.value]
            assert is_transition_allowed(current.value, target.value) is expected, (current, target)
    # Every status has an entry; no missing/extra keys.
    assert set(ALLOWED_TRANSITIONS) == {status.value for status in JobStatus}


def test_all_legal_transitions_validate():
    for current, targets in EXPECTED_TRANSITIONS.items():
        for target in targets:
            validate_transition(current, target, job_id="job-1")


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("pending", "completed"),  # must pass through running
        ("completed", "running"),
        ("completed", "failed"),
        ("completed", "pending"),  # completed is a terminal success
        ("failed", "completed"),
        ("failed", "running"),
        ("cancelled", "completed"),
        ("cancelled", "running"),
    ],
)
def test_illegal_transitions_raise(current, target):
    with pytest.raises(InvalidJobTransition) as excinfo:
        validate_transition(current, target, job_id="job-42")
    assert excinfo.value.current == current
    assert excinfo.value.target == target
    assert "job-42" in str(excinfo.value)


def test_unknown_status_is_rejected():
    with pytest.raises(InvalidJobTransition):
        validate_transition("pending", "exploded", job_id="job-1")


@pytest.mark.parametrize(
    ("message", "expected", "retryable"),
    [
        ("Connection error: peer closed connection", JobErrorCode.NETWORK_ERROR, True),
        ("Error code: 429 too many requests", JobErrorCode.RATE_LIMITED, True),
        ("Error code: 503 overloaded", JobErrorCode.PROVIDER_OVERLOADED, True),
        ("Error code: 402 Insufficient Balance", JobErrorCode.BUDGET_EXHAUSTED, False),
        ("Error code: 401 Authorization Failed", JobErrorCode.AUTH_INVALID, False),
        ("Missing credentials. Please pass an `api_key`", JobErrorCode.AUTH_INVALID, False),
        ("Unsupported model gpt-x", JobErrorCode.MODEL_UNSUPPORTED, False),
        ("DataInspectionFailed: sensitive words detect", JobErrorCode.CONTENT_FILTERED, False),
        ("任务达到硬性运行上限（7200 秒），已终止。", JobErrorCode.TIMEOUT, False),
        ("ValueError: invalid symbol", JobErrorCode.INVALID_PARAMS, False),
        ("something unexpected happened", JobErrorCode.INTERNAL_ERROR, False),
        (None, JobErrorCode.INTERNAL_ERROR, False),
    ],
)
def test_classify_error_distinguishes_retryable_failures(message, expected, retryable):
    code = classify_error(message)
    assert code == expected
    assert is_retryable(code.value) is retryable


def test_retry_backoff_is_exponential_and_capped():
    assert retry_delay_seconds(1, base=30, cap=300) == 30
    assert retry_delay_seconds(2, base=30, cap=300) == 60
    assert retry_delay_seconds(3, base=30, cap=300) == 120
    assert retry_delay_seconds(10, base=30, cap=300) == 300
    # 0/negative attempts are clamped to the first retry.
    assert retry_delay_seconds(0, base=30, cap=300) == 30
    assert retry_delay_seconds(1, base=0, cap=300) == 0


def test_progress_mapping_covers_milestone_stages():
    assert progress_for_phase("queued") == 0
    assert progress_for_phase("market_analysis") == 20
    assert progress_for_phase("final_decision") == 95
    assert progress_for_phase("done") == 100
    assert progress_for_phase("unknown-phase", default=7) == 7
    assert PHASE_PROGRESS["done"] == 100
