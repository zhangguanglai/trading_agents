"""API-level tests for the persisted job endpoints (Issue #32)."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langgraph.graph import END, START, StateGraph
from typing import TypedDict

from api import task_service
from api.database import UserDB, get_db_ctx, init_db
from api.job_state import JobErrorCode
from api.main import app
from api.services import auth_service
from tradingagents.graph import checkpointing
from tradingagents.graph.checkpointing import get_checkpointer, thread_config

PARAMS = {"kind": "analyze", "request": {"symbol": "600519.SH", "trade_date": "2026-01-05", "dry_run": False}}


@pytest.fixture
def client_and_user():
    init_db()
    client = TestClient(app, raise_server_exceptions=False)
    email = auth_service.normalize_email(f"jobs-api-{uuid4().hex[:8]}@test.com")
    now = datetime.now(timezone.utc)
    with get_db_ctx() as db:
        user = UserDB(id=str(uuid4()), email=email, is_active=True, created_at=now, updated_at=now)
        db.add(user)
        db.commit()
        db.refresh(user)
        user_id = user.id
    token = auth_service.create_access_token(user)
    return client, {"Authorization": f"Bearer {token}"}, user_id


def _create_failed_job(user_id: str) -> str:
    job_id = uuid4().hex
    task_service.create_job(
        job_id,
        user_id=user_id,
        symbol="600519.SH",
        trade_date="2026-01-05",
        params=PARAMS,
    )
    assert task_service.claim_job(job_id) is True
    task_service.apply_update(job_id, status="failed", error="Connection error: reset by peer")
    return job_id


def test_job_status_exposes_structured_failure(client_and_user):
    client, headers, user_id = client_and_user
    job_id = _create_failed_job(user_id)

    body = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert body["status"] == "failed"
    assert body["error_code"] == JobErrorCode.NETWORK_ERROR.value
    assert "Connection error" in body["error_message"]
    assert body["can_retry"] is True
    assert body["retryable"] is True
    assert body["progress"] >= 0


def test_retry_endpoint_requeues_failed_job(client_and_user, monkeypatch):
    client, headers, user_id = client_and_user
    job_id = _create_failed_job(user_id)
    monkeypatch.setattr("api.routers.jobs.dispatch_job", lambda job_id: True)

    response = client.post(f"/v1/jobs/{job_id}/retry", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "pending"
    assert body["retry_count"] == 1
    assert body["error_code"] is None
    assert task_service.load_job(job_id)["status"] == "pending"


def test_retry_endpoint_rejects_completed_job(client_and_user, monkeypatch):
    client, headers, user_id = client_and_user
    job_id = uuid4().hex
    task_service.create_job(job_id, user_id=user_id, symbol="600519.SH", trade_date="2026-01-05", params=PARAMS)
    task_service.claim_job(job_id)
    task_service.apply_update(job_id, status="completed")
    monkeypatch.setattr("api.routers.jobs.dispatch_job", lambda job_id: True)

    response = client.post(f"/v1/jobs/{job_id}/retry", headers=headers)
    assert response.status_code == 409


def test_cancel_endpoint_moves_job_to_cancelled(client_and_user):
    client, headers, user_id = client_and_user
    job_id = uuid4().hex
    task_service.create_job(job_id, user_id=user_id, symbol="600519.SH", trade_date="2026-01-05", params=PARAMS)
    task_service.claim_job(job_id)

    response = client.post(f"/v1/jobs/{job_id}/cancel", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert client.get(f"/v1/jobs/{job_id}", headers=headers).json()["status"] == "cancelled"


def test_retry_endpoint_dispatches_on_a_real_event_loop(client_and_user, monkeypatch):
    """QA B1/M3: the retry route must schedule the runner on the app's loop.

    No stubbing of ``dispatch_job``/``enqueue_job``: only the analysis coroutine
    itself is replaced, so the claim -> schedule -> run path is the production one.
    """
    _client, headers, user_id = client_and_user
    job_id = _create_failed_job(user_id)
    calls: list = []

    async def fake_run_job(run_job_id, request, *args, **kwargs):
        calls.append((run_job_id, request.symbol))
        task_service.apply_update(run_job_id, status="completed", decision="BUY", result={})

    monkeypatch.setattr("api.main._run_job", fake_run_job)
    monkeypatch.setenv("TA_JOB_QUEUE_POLL_SECONDS", "3600")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(f"/v1/jobs/{job_id}/retry", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "running"
        deadline = time.time() + 10
        while not any(call[0] == job_id for call in calls) and time.time() < deadline:
            time.sleep(0.02)

    # Only assert the target job: the shared test DB may contain pending rows
    # from earlier tests which the lifespan queue can also dispatch.
    assert [call for call in calls if call[0] == job_id] == [(job_id, "600519.SH")]
    assert task_service.load_job(job_id)["status"] == "completed"


class _DemoState(TypedDict, total=False):
    log: list[str]


def _demo_node(state: _DemoState) -> dict:
    return {"log": list(state.get("log") or []) + ["agent"]}


def _write_demo_checkpoint(job_id: str) -> None:
    """Store checkpoints for ``job_id`` through a throwaway graph."""
    graph = StateGraph(_DemoState)
    graph.add_node("agent", _demo_node)
    graph.add_edge(START, "agent")
    graph.add_edge("agent", END)
    graph.compile(checkpointer=get_checkpointer()).invoke({"log": []}, thread_config(job_id))


@pytest.fixture
def isolated_checkpoints(tmp_path, monkeypatch):
    monkeypatch.setenv(checkpointing.BACKEND_ENV, "sqlite")
    monkeypatch.setenv(checkpointing.SQLITE_PATH_ENV, str(tmp_path / "checkpoints.sqlite"))
    checkpointing.reset_checkpointer()
    yield
    checkpointing.reset_checkpointer()


def test_job_checkpoints_endpoint_lists_persisted_history(client_and_user, isolated_checkpoints):
    """Issue #33: the history of ``thread_id == job_id`` is readable via the API."""
    client, headers, user_id = client_and_user
    job_id = uuid4().hex
    task_service.create_job(job_id, user_id=user_id, symbol="600519.SH", trade_date="2026-01-05", params=PARAMS)
    _write_demo_checkpoint(job_id)

    response = client.get(f"/v1/jobs/{job_id}/checkpoints", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["thread_id"] == job_id
    assert body["available"] is True
    assert body["backend"] == "sqlite"
    assert body["checkpoint_count"] >= 2
    assert body["checkpoints"][0]["checkpoint_id"]
    assert body["checkpoints"][0]["step"] >= 1

    # An unrelated job has no checkpoints but is still a valid query.
    empty_id = uuid4().hex
    task_service.create_job(empty_id, user_id=user_id, symbol="600519.SH", trade_date="2026-01-05", params=PARAMS)
    empty = client.get(f"/v1/jobs/{empty_id}/checkpoints", headers=headers).json()
    assert empty["checkpoint_count"] == 0
    assert empty["checkpoints"] == []


def test_job_checkpoints_endpoint_hides_other_users_jobs(client_and_user, isolated_checkpoints):
    client, headers, _user_id = client_and_user
    other_user_id = uuid4().hex
    job_id = uuid4().hex
    task_service.create_job(job_id, user_id=other_user_id, symbol="600519.SH", trade_date="2026-01-05", params=PARAMS)
    _write_demo_checkpoint(job_id)

    assert client.get(f"/v1/jobs/{job_id}/checkpoints", headers=headers).status_code == 404
