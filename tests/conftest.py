"""Shared pytest bootstrap.

The API tests build ``TestClient(app)`` directly instead of running the app's
lifespan, so the sqlite schema is never created unless a test imports
``init_db`` on its own.  That made the result order-dependent: whichever test
ran first and happened to touch the DB created the tables, while
``/v1/auth/request-code`` returned 500 (``no such table:
email_verification_codes``) for everything before it.

Creating the schema once per session makes the suite independent of order.
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="session", autouse=True)
def _init_db_schema():
    from api.database import init_db

    init_db()
    yield
