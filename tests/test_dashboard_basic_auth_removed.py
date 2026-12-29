"""Regression test: HTTP Basic Auth must not be accepted on dashboard endpoints."""

import base64

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


def test_dashboard_api_rejects_basic_auth_even_with_valid_password(monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD", "test-dashboard-secret")
    token = base64.b64encode(b"admin:test-dashboard-secret").decode()
    client = TestClient(app)

    resp = client.get("/dashboard/api/stats", headers={"Authorization": f"Basic {token}"})
    assert resp.status_code == 401
