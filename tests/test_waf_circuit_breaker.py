"""Tests for Azure Front Door WAF / app_update_required detection and per-host circuit breaker."""

import datetime as dt

import httpx
import pytest
import respx

from app.core.client import FSMClient, FsmUpstreamBlockedError, fsm_client
from app.core.config import settings

AZURE_WAF_HTML = """<!DOCTYPE html>
<html><head><title>Service unavailable</title></head>
<body><div id='message'><h2>The request is blocked.</h2></div></body></html>"""


@pytest.mark.asyncio
@respx.mock
async def test_azure_waf_403_opens_circuit_without_relogin(monkeypatch):
    monkeypatch.setattr(settings, "FSM_BFF_URL", "")
    monkeypatch.setattr(settings, "FSM_CIRCUIT_BREAKER_INITIAL_SECONDS", 60)

    client = FSMClient(
        portal_url="https://portal.fahrschulmanager.de",
        auth_token="valid-token",
    )

    login_route = respx.get("https://login.fahren-lernen.de/connect/authorize").respond(200)
    api_route = respx.get("https://portal.fahrschulmanager.de/bff/api/v1/lehrer/fahrlehrer").respond(
        status_code=403,
        headers={
            "content-type": "text/html",
            "x-azure-ref": "20261201T155750Z-test-ref",
        },
        text=AZURE_WAF_HTML,
    )

    with pytest.raises(FsmUpstreamBlockedError) as exc_info:
        await client.request("GET", "v1/lehrer/fahrlehrer")

    assert exc_info.value.reason == "waf_blocked"
    assert exc_info.value.host == "portal.fahrschulmanager.de"
    assert exc_info.value.azure_ref == "20261201T155750Z-test-ref"
    assert exc_info.value.retry_after_seconds == 60
    # Crucial: must NOT trigger auto_login storm
    assert login_route.call_count == 0
    assert api_route.call_count == 1

    # Second call while circuit is open fails fast without hitting upstream
    with pytest.raises(FsmUpstreamBlockedError) as exc_info2:
        await client.request("GET", "v1/lehrer/fahrlehrer")

    assert exc_info2.value.reason == "waf_blocked"
    assert api_route.call_count == 1

    status = client.get_circuit_status()
    assert status["blocked"] is True
    assert status["hosts"]["portal.fahrschulmanager.de"]["open"] is True
    assert status["hosts"]["portal.fahrschulmanager.de"]["consecutive_blocks"] == 1


@pytest.mark.asyncio
@respx.mock
async def test_circuit_exponential_backoff_and_recovery(monkeypatch):
    monkeypatch.setattr(settings, "FSM_BFF_URL", "")
    monkeypatch.setattr(settings, "FSM_CIRCUIT_BREAKER_INITIAL_SECONDS", 30)
    monkeypatch.setattr(settings, "FSM_CIRCUIT_BREAKER_MAX_SECONDS", 90)

    client = FSMClient(
        portal_url="https://portal.fahrschulmanager.de",
        auth_token="valid-token",
    )

    route = respx.get("https://portal.fahrschulmanager.de/bff/api/v1/lehrer/fahrlehrer")
    route.side_effect = [
        httpx.Response(403, headers={"content-type": "text/html", "x-azure-ref": "ref-1"}, text=AZURE_WAF_HTML),
        httpx.Response(403, headers={"content-type": "text/html", "x-azure-ref": "ref-2"}, text=AZURE_WAF_HTML),
        httpx.Response(200, json=[{"id": "fl-1"}]),
    ]

    # 1st block -> 30s
    with pytest.raises(FsmUpstreamBlockedError) as e1:
        await client.request("GET", "v1/lehrer/fahrlehrer")
    assert e1.value.retry_after_seconds == 30

    # Simulate cooldown expiry -> 2nd block -> 60s
    client._circuit_state["portal.fahrschulmanager.de"]["open_until"] = (
        dt.datetime.now(dt.timezone.utc).timestamp() - 1
    )
    with pytest.raises(FsmUpstreamBlockedError) as e2:
        await client.request("GET", "v1/lehrer/fahrlehrer")
    assert e2.value.retry_after_seconds == 60

    # Simulate cooldown expiry -> probe succeeds -> circuit closes
    client._circuit_state["portal.fahrschulmanager.de"]["open_until"] = (
        dt.datetime.now(dt.timezone.utc).timestamp() - 1
    )
    res = await client.request("GET", "v1/lehrer/fahrlehrer")
    assert res == [{"id": "fl-1"}]
    assert client.get_circuit_status()["blocked"] is False
    assert client.get_circuit_status()["hosts"] == {}


@pytest.mark.asyncio
@respx.mock
async def test_mapi_app_update_required_isolated_per_host(monkeypatch):
    monkeypatch.setattr(settings, "FSM_BFF_URL", "")
    client = FSMClient(
        portal_url="https://portal.fahrschulmanager.de",
        auth_token="valid-token",
    )

    respx.get("https://mapi.fahrschulmanager.de/v1/lehrer/arbeitszeit/fl-1").respond(
        status_code=403,
        json={"error": "app_update_required", "message": "Diese Version der FSM Mobile App wird nicht mehr unterstützt."},
    )
    respx.get("https://portal.fahrschulmanager.de/bff/api/v1/lehrer/fahrlehrer").respond(
        status_code=200,
        json=[{"id": "fl-1"}],
    )

    with pytest.raises(FsmUpstreamBlockedError) as exc_info:
        await client.request(
            "GET",
            "v1/lehrer/arbeitszeit/fl-1",
            base_url_override="https://mapi.fahrschulmanager.de",
        )
    assert exc_info.value.reason == "app_update_required"
    assert exc_info.value.host == "mapi.fahrschulmanager.de"

    # Portal host must still work unaffected
    res = await client.request("GET", "v1/lehrer/fahrlehrer")
    assert res == [{"id": "fl-1"}]


@pytest.mark.asyncio
async def test_http_503_and_dashboard_circuit_reset(async_client, monkeypatch):
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD", "testpass")
    monkeypatch.setattr(settings, "FSM_BFF_URL", "")
    fsm_client.reset_circuit()

    try:
        fsm_client._record_upstream_block(
            "portal.fahrschulmanager.de",
            "waf_blocked",
            "Anfrage durch Azure Front Door WAF blockiert (403).",
            azure_ref="ref-503",
        )

        # /health exposes circuit state while staying healthy for container probes
        h = await async_client.get("/health")
        assert h.status_code == 200
        h_data = h.json()
        assert h_data["status"] == "healthy"
        assert h_data["upstream_circuit"]["blocked"] is True
        assert h_data["upstream_circuit"]["hosts"]["portal.fahrschulmanager.de"]["azure_ref"] == "ref-503"

        # API call returns 503 with Retry-After header instead of 401
        r = await async_client.get("/v1/fahrlehrer?fresh=true")
        assert r.status_code == 503
        assert int(r.headers["retry-after"]) >= 1
        body = r.json()
        assert body["error_type"] == "FsmUpstreamBlockedError"
        assert body["reason"] == "waf_blocked"

        # Dashboard reset endpoint clears circuit
        login_resp = await async_client.post("/dashboard/api/login", json={"password": "testpass"})
        assert login_resp.status_code == 200
        reset_resp = await async_client.post("/dashboard/api/circuit/reset", headers={"X-Requested-With": "fetch"})
        assert reset_resp.status_code == 200
        assert reset_resp.json()["reset_hosts"] == ["portal.fahrschulmanager.de"]
        assert fsm_client.get_circuit_status()["blocked"] is False
    finally:
        fsm_client.reset_circuit()
