"""API-level tests for the persisted job endpoints (Issue #32)."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api import task_service
from api.database import UserDB, get_db_ctx, init_db
from api.job_state import JobErrorCode
from api.main import app
from api.services import auth_service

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
