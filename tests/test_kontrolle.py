"""Tests für den Kontrolle-Endpoint (Leistungen je Fahrlehrer/Tag über Portal-BFF)."""

import pytest
import respx
from httpx import ASGITransport, AsyncClient, Response

from app.core.cache import cache
from app.core.client import fsm_client
from app.core.config import settings
from app.main import app

CLIENT_IP_HEADER = {"X-API-Key": "test-gateway-key"}

FL_ID = "11111111-1111-4111-8111-111111111101"
OTHER_FL_ID = "22222222-2222-4222-8222-222222222202"


def _table_response(items: list[dict], *, page: int = 1, page_size: int = 500, total_count: int | None = None) -> dict:
    return {
        "tableId": "leistungen",
        "rows": [{"data": item} for item in items],
        "pagination": {
            "page": page,
            "pageSize": page_size,
            "count": len(items),
            "totalCount": len(items) if total_count is None else total_count,
        },
    }


KONTROLLE_TABLE_ITEMS = [
    {
        "id": "l-1",
        "datum": "2026-07-30T00:00:00+02:00",
        "fidKunde": "stu-1",
        "fidFahrlehrer": FL_ID.upper(),  # prüft case-insensitives Matching
        "leistungsart": "ST",
        "vorname": "Max",
        "nachname": "Mustermann",
        "minuten": 70.0,
        "text": "Pruefungsfahrt Kl.A1",
        "kosten": None,
        "geloescht": False,
    },
    {
        "id": "l-2",
        "datum": "2026-07-30T00:00:00+02:00",
        "fidKunde": "stu-2",
        "fidFahrlehrer": FL_ID,
        "leistungsart": "TH",
        "vorname": "Erika",
        "nachname": "Musterfrau",
        "minuten": 90.0,
        "text": "1  Fahrer/Beifahrer, Fahrzeug",
        "kosten": None,
        "geloescht": False,
    },
    {
        "id": "l-other",
        "datum": "2026-07-30T00:00:00+02:00",
        "fidKunde": "stu-3",
        "fidFahrlehrer": OTHER_FL_ID,
        "leistungsart": "ST",
        "vorname": "Andi",
        "nachname": "Anderer",
        "minuten": 90.0,
        "text": "Fremde Fahrstunde",
        "geloescht": False,
    },
    {
        "id": "l-none",
        "datum": "2026-07-30T00:00:00+02:00",
        "fidKunde": "stu-4",
        "fidFahrlehrer": None,
        "leistungsart": "GG",
        "vorname": "Ohne",
        "nachname": "Fahrlehrer",
        "minuten": 0.0,
        "text": "Grundbetrag",
        "geloescht": False,
    },
]

THEORIESTUNDEN_TABLE_ITEMS = [
    {
        "id": "l-2",
        "fidKunde": "stu-2",
        "datum": "2026-07-30T00:00:00+02:00",
        "vorname": "Erika",
        "nachname": "Musterfrau",
        "von": "18:00",
        "bis": "19:30",
        "minuten": 90.0,
        "kapitel": "1  Fahrer/Beifahrer, Fahrzeug",
        "geloescht": False,
    }
]

ARBEITSZEIT_ROW = {"lehrer": "Beispiel Alex", "praxis": 275, "sonstiges": 270}


@pytest.fixture(autouse=True)
async def setup_test_token():
    await cache.clear()
    await fsm_client.set_auth_token("fake-jwt-token-123", ttl=3600)
    yield
    await cache.clear()


@pytest.mark.asyncio
async def test_kontrolle_endpoint_cache_and_sums():
    transport = ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with AsyncClient(transport=transport, base_url="http://test", headers=CLIENT_IP_HEADER) as client:
        with respx.mock(assert_all_called=False) as respx_mock:
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/leistungen/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(KONTROLLE_TABLE_ITEMS))
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/theoriestunden/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(THEORIESTUNDEN_TABLE_ITEMS))
            respx_mock.get(
                f"https://api.fahrschulmanager.de/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=200, json=ARBEITSZEIT_ROW)

            # 1. Aufruf: Cache Miss
            res1 = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res1.status_code == 200
            assert res1.headers.get("X-Cache-Hit") == "0"
            data1 = res1.json()
            assert data1["fahrlehrer_id"] == FL_ID
            assert data1["count"] == 2
            assert [item["id"] for item in data1["leistungen"]] == ["l-1", "l-2"]
            assert data1["leistungen"][0]["displayname"] == "Mustermann, Max"
            assert data1["leistungen"][1]["displayname"] == "Musterfrau, Erika"
            assert data1["leistungen"][1]["theoriestunde"]["von"] == "18:00"
            assert data1["leistungen"][1]["theoriestunde"]["bis"] == "19:30"
            # ST=praktisch (70), TH=sonstige (90)
            assert data1["minuten_praktisch"] == 70.0
            assert data1["minuten_sonstige"] == 90.0
            assert data1["minuten_total"] == 160.0
            assert data1["arbeitszeit"]["praxis"] == 275
            assert data1["arbeitszeit"]["sonstiges"] == 270

            # 2. Aufruf: Cache Hit, FSM wird nicht erneut gefragt
            res2 = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res2.status_code == 200
            assert res2.headers.get("X-Cache-Hit") == "1"
            assert res2.json() == data1

            # 3. refresh=1 umgeht den Cache
            res3 = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30", "refresh": "1"})
            assert res3.headers.get("X-Cache-Hit") == "0"


@pytest.mark.asyncio
async def test_kontrolle_endpoint_arbeitszeit_ausfall_toleriert():
    """Wenn der Arbeitszeit-Abruf scheitert, liefert der Endpoint trotzdem die Leistungen."""
    transport = ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with AsyncClient(transport=transport, base_url="http://test", headers=CLIENT_IP_HEADER) as client:
        with respx.mock(assert_all_called=True) as respx_mock:
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/leistungen/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(KONTROLLE_TABLE_ITEMS))
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/theoriestunden/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(THEORIESTUNDEN_TABLE_ITEMS))
            respx_mock.get(
                f"https://api.fahrschulmanager.de/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=500, json={"error": "boom"})

            res = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res.status_code == 200
            data = res.json()
            assert data["count"] == 2
            assert data["arbeitszeit"] is None


@pytest.mark.asyncio
async def test_kontrolle_no_th_rows_skips_theoriestunden_call():
    """Ohne TH-Zeilen beim gewählten Fahrlehrer wird v2/theoriestunden/kontrolle nicht aufgerufen."""
    only_st = [KONTROLLE_TABLE_ITEMS[0], KONTROLLE_TABLE_ITEMS[2]]
    transport = ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with AsyncClient(transport=transport, base_url="http://test", headers=CLIENT_IP_HEADER) as client:
        with respx.mock(assert_all_called=False) as respx_mock:
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/leistungen/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(only_st))
            th_route = respx_mock.get(
                "https://api.fahrschulmanager.de/v2/theoriestunden/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response([]))
            respx_mock.get(
                f"https://api.fahrschulmanager.de/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=200, json=ARBEITSZEIT_ROW)

            res = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res.status_code == 200
            data = res.json()
            assert data["count"] == 1
            assert th_route.call_count == 0


@pytest.mark.asyncio
async def test_kontrolle_theoriestunden_error_is_tolerated():
    """Wenn v2/theoriestunden/kontrolle scheitert, liefert der Endpoint trotzdem 200 mit Leistungen."""
    transport = ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with AsyncClient(transport=transport, base_url="http://test", headers=CLIENT_IP_HEADER) as client:
        with respx.mock(assert_all_called=True) as respx_mock:
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/leistungen/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(KONTROLLE_TABLE_ITEMS))
            respx_mock.get(
                "https://api.fahrschulmanager.de/v2/theoriestunden/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=500, json={"error": "upstream down"})
            respx_mock.get(
                f"https://api.fahrschulmanager.de/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=200, json=ARBEITSZEIT_ROW)

            res = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res.status_code == 200
            data = res.json()
            assert data["count"] == 2
            assert data["leistungen"][1]["theoriestunde"] is None


@pytest.mark.asyncio
async def test_kontrolle_multipage_pagination():
    """Paginierte Ergebnisse mit totalCount > Seitengröße laden weitere Seiten nach."""
    page1_item = {
        "id": "p-1",
        "datum": "2026-07-30T00:00:00+02:00",
        "fidFahrlehrer": FL_ID,
        "leistungsart": "ST",
        "minuten": 45.0,
    }
    page2_item = {
        "id": "p-2",
        "datum": "2026-07-30T00:00:00+02:00",
        "fidFahrlehrer": FL_ID,
        "leistungsart": "ST",
        "minuten": 45.0,
    }

    def _paginated_handler(request):
        page = request.url.params.get("pagination.page", "1")
        if page == "1":
            return Response(200, json=_table_response([page1_item], page=1, page_size=500, total_count=2))
        return Response(200, json=_table_response([page2_item], page=2, page_size=500, total_count=2))

    transport = ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with AsyncClient(transport=transport, base_url="http://test", headers=CLIENT_IP_HEADER) as client:
        with respx.mock(assert_all_called=True) as respx_mock:
            route = respx_mock.get(
                "https://api.fahrschulmanager.de/v2/leistungen/kontrolle/2026-07-30/2026-07-30"
            ).mock(side_effect=_paginated_handler)
            respx_mock.get(
                f"https://api.fahrschulmanager.de/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=200, json=ARBEITSZEIT_ROW)

            res = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res.status_code == 200
            data = res.json()
            assert route.call_count == 2
            assert data["count"] == 2
            assert data["minuten_praktisch"] == 90.0


@pytest.mark.asyncio
async def test_kontrolle_uses_portal_bff_not_mapi(monkeypatch):
    """Mit leerem FSM_BFF_URL (Produktion) nutzt Kontrolle den Portal-BFF statt mapi."""
    monkeypatch.setattr(settings, "FSM_BFF_URL", "")
    transport = ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with AsyncClient(transport=transport, base_url="http://test", headers=CLIENT_IP_HEADER) as client:
        with respx.mock(assert_all_called=False) as respx_mock:
            bff_k = respx_mock.get(
                "https://portal.fahrschulmanager.de/bff/api/v2/leistungen/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(KONTROLLE_TABLE_ITEMS))
            bff_th = respx_mock.get(
                "https://portal.fahrschulmanager.de/bff/api/v2/theoriestunden/kontrolle/2026-07-30/2026-07-30"
            ).respond(status_code=200, json=_table_response(THEORIESTUNDEN_TABLE_ITEMS))
            bff_az = respx_mock.get(
                f"https://portal.fahrschulmanager.de/bff/api/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=200, json=ARBEITSZEIT_ROW)
            mapi_k = respx_mock.get(
                "https://mapi.fahrschulmanager.de/v1/leistungen/kontrolle/2026/7/30"
            ).respond(status_code=403, json={"error": "app_update_required"})
            mapi_az = respx_mock.get(
                f"https://mapi.fahrschulmanager.de/v1/lehrer/arbeitszeit/{FL_ID}"
            ).respond(status_code=403, json={"error": "app_update_required"})

            res = await client.get(f"/v1/kontrolle/{FL_ID}", params={"datum": "2026-07-30"})
            assert res.status_code == 200
            assert bff_k.call_count == 1
            assert bff_th.call_count == 1
            assert bff_az.call_count == 1
            assert mapi_k.call_count == 0
            assert mapi_az.call_count == 0
