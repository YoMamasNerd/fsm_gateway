"""Tests for the durable SQLite Outbox / Write-Queue and its API/Dashboard endpoints."""

import httpx
import pytest
import respx

from app.core.client import FsmApiError
from app.core.config import settings
from app.core.outbox import outbox_queue


@pytest.mark.asyncio
@respx.mock
async def test_zahlung_transient_failure_queues_and_recovers(async_client):
    student_id = "stu-outbox-1"

    # Simulate FSM 503 outage on POST /v1/zahlungen, then recovery on retry
    respx.get(f"https://api.fahrschulmanager.de/v1/zahlungen/vorlage?fidkunde={student_id}").respond(
        status_code=200,
        json={"viewModel": {"fidkunde": student_id}},
    )
    post_route = respx.post("https://api.fahrschulmanager.de/v1/zahlungen")
    post_route.side_effect = [
        httpx.Response(503, json={"message": "Service temporarily unavailable"}),
        httpx.Response(201, json={"success": True}),
    ]

    resp = await async_client.post(
        f"/v1/schueler/{student_id}/zahlung",
        json={"betrag": 120.0, "zahlungsart": "SumUp", "text": "Fahrstunde", "belegnummer": "TX-100"},
    )
    assert resp.status_code == 202
    assert resp.headers.get("x-outbox-queued") == "1"
    data = resp.json()
    assert data["queued"] is True
    job_id = data["job_id"]
    assert job_id

    # Job is stored as pending
    job = await outbox_queue.get_job(job_id)
    assert job is not None
    assert job["status"] == "pending"
    assert job["operation"] == "create_zahlung"

    # Trigger retry immediately (simulating backoff elapsed)
    retry_resp = await async_client.post(f"/v1/outbox/{job_id}/retry")
    assert retry_resp.status_code == 200
    proc_resp = await async_client.post("/v1/outbox/process")
    assert proc_resp.status_code == 200
    assert proc_resp.json()["completed"] == 1
    assert post_route.call_count == 2

    done_job = await outbox_queue.get_job(job_id)
    assert done_job["status"] == "completed"


@pytest.mark.asyncio
@respx.mock
async def test_zahlung_sync_mode_does_not_queue_and_400_not_queued(async_client):
    student_id = "stu-outbox-2"

    respx.get(f"https://api.fahrschulmanager.de/v1/zahlungen/vorlage?fidkunde={student_id}").respond(
        status_code=200,
        json={"viewModel": {"fidkunde": student_id}},
    )
    respx.post("https://api.fahrschulmanager.de/v1/zahlungen").respond(
        status_code=503,
        json={"message": "Down"},
    )
    # Explicit sync mode disables fallback
    resp_sync = await async_client.post(
        f"/v1/schueler/{student_id}/zahlung",
        headers={"X-Outbox-Mode": "sync"},
        json={"betrag": 50.0, "zahlungsart": "Bar", "text": "Test"},
    )
    assert resp_sync.status_code == 503
    assert (await outbox_queue.get_stats())["total"] == 0

    # Permanent 400 error must never be queued even in fallback mode
    respx.post("https://api.fahrschulmanager.de/v1/zahlungen").respond(
        status_code=400,
        json={"message": "Ungültige Eingabe"},
    )
    resp_400 = await async_client.post(
        f"/v1/schueler/{student_id}/zahlung",
        json={"betrag": 50.0, "zahlungsart": "Bar", "text": "Test"},
    )
    assert resp_400.status_code == 400
    assert (await outbox_queue.get_stats())["total"] == 0


@pytest.mark.asyncio
@respx.mock
async def test_sumup_webhook_outbox_idempotency(async_client):
    student_id = "stu-sumup-q"
    respx.get(f"https://api.fahrschulmanager.de/v1/zahlungen/vorlage?fidkunde={student_id}").respond(
        status_code=200,
        json={"viewModel": {"fidkunde": student_id}},
    )
    respx.post("https://api.fahrschulmanager.de/v1/zahlungen").respond(
        status_code=503,
        json={"message": "FSM outage"},
    )

    payload = {
        "id": "evt-999",
        "resource_id": "tx-999",
        "amount": 85.0,
        "student_uuid": student_id,
        "description": "SumUp Zahlung",
    }

    r1 = await async_client.post("/v1/webhooks/sumup", json=payload)
    assert r1.status_code == 202
    assert r1.json()["action_taken"] == "queued_payment"
    job_id_1 = r1.json()["job_id"]

    # Duplicate webhook delivery during outage must deduplicate to the same job
    r2 = await async_client.post("/v1/webhooks/sumup", json=payload)
    assert r2.status_code == 202
    assert r2.json()["job_id"] == job_id_1
    assert (await outbox_queue.get_stats())["pending"] == 1


@pytest.mark.asyncio
@respx.mock
async def test_termin_async_mode_and_worker_execution(async_client):
    create_route = respx.post("https://api.fahrschulmanager.de/v1/termine").respond(
        status_code=201,
        json={"viewModel": {"id": "termin-async-1"}},
    )

    resp = await async_client.post(
        "/v1/termine",
        headers={"X-Outbox-Mode": "async"},
        json={
            "fahrlehrer_id": "fl-1",
            "von": "2026-12-10T09:00:00+01:00",
            "bis": "2026-12-10T10:30:00+01:00",
            "titel": "Übungsfahrt",
        },
    )
    assert resp.status_code == 202
    assert resp.json()["queued"] is True
    assert create_route.call_count == 0

    proc = await async_client.post("/v1/outbox/process")
    assert proc.status_code == 200
    assert proc.json()["completed"] == 1
    assert create_route.call_count == 1


@pytest.mark.asyncio
async def test_dead_letter_and_retry_management(async_client, monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD", "testpass")

    async def failing_handler(payload):
        raise FsmApiError(400, "Permanenter Fachfehler")

    outbox_queue.register_handler("test_perm_fail", failing_handler)
    try:
        job = await outbox_queue.enqueue("test_perm_fail", {"foo": "bar"}, delay_seconds=0.0)
        counts = await outbox_queue.process_due_jobs()
        assert counts["dead_letter"] == 1

        # List dead-letter jobs via API
        list_resp = await async_client.get("/v1/outbox?status=dead_letter")
        assert list_resp.status_code == 200
        assert list_resp.json()["count"] == 1

        # Health includes outbox stats
        health_resp = await async_client.get("/health")
        assert health_resp.status_code == 200
        assert health_resp.json()["outbox"]["dead_letter"] == 1

        # Retry all dead-letter jobs
        retry_resp = await async_client.post("/v1/outbox/retry-dead-letter")
        assert retry_resp.status_code == 200
        assert retry_resp.json()["retried_count"] == 1

        # Dashboard API works
        await async_client.post("/dashboard/api/login", json={"password": "testpass"})
        dash_outbox = await async_client.get("/dashboard/api/outbox")
        assert dash_outbox.status_code == 200
        assert dash_outbox.json()["stats"]["pending"] == 1

        # Delete job
        del_resp = await async_client.delete(f"/v1/outbox/{job['id']}")
        assert del_resp.status_code == 200
        assert (await outbox_queue.get_stats())["total"] == 0
    finally:
        outbox_queue._handlers.pop("test_perm_fail", None)
