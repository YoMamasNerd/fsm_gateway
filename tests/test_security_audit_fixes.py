"""Comprehensive regression tests for security audit hardening fixes."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import time
import urllib.parse
from pathlib import Path

import httpx
import pytest
import respx

from app.api import dashboard as dashboard_mod
from app.core.cache import AsyncTTLCache, _escape_redis_glob, _redact_url_password, cache
from app.core.client import fsm_client
from app.core.config import settings
from app.core.metrics import metrics_collector
from app.core.security import _is_private_ip
from app.main import app


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


@pytest.mark.asyncio
async def test_templates_moved_out_of_static_and_xss_escaped(async_client):
    resp = await async_client.get("/static/templates/dashboard.html")
    assert resp.status_code == 404

    resp_err = await async_client.get("/static/templates/errors.html")
    assert resp_err.status_code == 404

    tpl_dir = Path(__file__).resolve().parent.parent / "app" / "templates"
    dash_html = (tpl_dir / "dashboard.html").read_text(encoding="utf-8")
    errors_html = (tpl_dir / "errors.html").read_text(encoding="utf-8")

    assert "function esc(" in dash_html
    assert "${esc(m)}" in dash_html
    assert "${escPath}" in dash_html
    assert "${escType}" in dash_html
    assert "'X-Requested-With': 'fetch'" in dash_html

    assert "function esc(" in errors_html
    assert "${esc(m)}" in errors_html
    assert "'X-Requested-With': 'fetch'" in errors_html


@pytest.mark.asyncio
async def test_security_headers_present(async_client):
    resp = await async_client.get("/health")
    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "no-referrer"


@pytest.mark.asyncio
async def test_unmatched_route_normalized_in_metrics(async_client, monkeypatch):
    recorded: list[str] = []
    orig = metrics_collector.record_request

    def spy(method, path, status_code, duration_ms, cached=False, client_ip=None):
        recorded.append(path)
        return orig(method, path, status_code, duration_ms, cached=cached, client_ip=client_ip)

    monkeypatch.setattr(metrics_collector, "record_request", spy)

    resp = await async_client.get("/nonexistent/<script>alert(1)</script>")
    assert resp.status_code == 404
    assert "<unmatched>" in recorded
    assert not any("<script>" in p for p in recorded)


@pytest.mark.asyncio
@respx.mock
async def test_oidc_callback_strict_validation_and_userinfo_fallback(monkeypatch):
    monkeypatch.setattr(settings, "VOIDAUTH_CLIENT_ID", "client-abc")
    monkeypatch.setattr(settings, "VOIDAUTH_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setattr(settings, "VOIDAUTH_ISSUER_URL", "https://auth.example.com/oidc")
    monkeypatch.setattr(settings, "VOIDAUTH_ADMIN_GROUPS", "admin,buero")

    transport = httpx.ASGITransport(app=app, client=("172.18.0.5", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Helper to initiate SSO and return (url_state, url_nonce, cookie_val)
        async def start_sso():
            r = await client.get("/dashboard/auth/sso/login", follow_redirects=False)
            assert r.status_code == 302
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)
            return qs["state"][0], qs["nonce"][0], r.cookies["fsm_dash_sso_state"]

        # 1. Missing id_token -> 401
        st, nonce, ck = await start_sso()
        client.cookies.set("fsm_dash_sso_state", ck)
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok"})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}")
        assert r.status_code == 401

        # 2. Unparseable id_token -> 401
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "id_token": "not-a-jwt"})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}")
        assert r.status_code == 401

        # 3. Wrong aud -> 401
        bad_aud = _make_jwt({"sub": "u1", "aud": "other-client", "exp": int(time.time()) + 3600, "groups": ["admin"]})
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "id_token": bad_aud})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}")
        assert r.status_code == 401

        # 4. Expired token -> 401
        expired = _make_jwt({"sub": "u1", "aud": "client-abc", "exp": int(time.time()) - 10, "groups": ["admin"]})
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "id_token": expired})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}")
        assert r.status_code == 401

        # 5. Wrong nonce -> 401
        bad_nonce = _make_jwt({"sub": "u1", "aud": "client-abc", "exp": int(time.time()) + 3600, "nonce": "wrong", "groups": ["admin"]})
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "id_token": bad_nonce})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}")
        assert r.status_code == 401

        # 6. Unauthorized group -> 403
        unauth_grp = _make_jwt({"sub": "u1", "aud": "client-abc", "exp": int(time.time()) + 3600, "nonce": nonce, "groups": ["student"]})
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok", "id_token": unauth_grp})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}")
        assert r.status_code == 403

        # 7. Missing groups in id_token -> /userinfo fallback allows authorized user
        no_grp = _make_jwt({"sub": "u1", "aud": "client-abc", "exp": int(time.time()) + 3600, "nonce": nonce})
        respx.post("https://auth.example.com/oidc/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok-ui", "id_token": no_grp})
        )
        respx.get("https://auth.example.com/oidc/userinfo").mock(
            return_value=httpx.Response(200, json={"sub": "u1", "groups": ["Buero"]})
        )
        r = await client.get(f"/dashboard/auth/sso/callback?code=c&state={st}", follow_redirects=False)
        assert r.status_code == 302
        assert "fsm_dash_auth" in r.cookies
        set_cookie_hdr = r.headers.get("set-cookie", "").lower()
        assert "samesite=strict" in set_cookie_hdr
        assert "httponly" in set_cookie_hdr


@pytest.mark.asyncio
async def test_dashboard_login_rate_limiting(monkeypatch):
    dashboard_mod._failed_logins.clear()
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD", "right-secret")

    transport = httpx.ASGITransport(app=app, client=("172.18.0.5", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(5):
            r = await client.post("/dashboard/api/login", json={"password": "wrong"})
            assert r.status_code == 401
        r_blocked = await client.post("/dashboard/api/login", json={"password": "wrong"})
        assert r_blocked.status_code == 429
    dashboard_mod._failed_logins.clear()


@pytest.mark.asyncio
async def test_dashboard_csrf_protection(monkeypatch):
    dashboard_mod._failed_logins.clear()
    monkeypatch.setattr(settings, "DASHBOARD_PASSWORD", "csrf-secret")

    transport = httpx.ASGITransport(app=app, client=("172.18.0.5", 5555))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        login = await client.post("/dashboard/api/login", json={"password": "csrf-secret"})
        assert login.status_code == 200
        client.cookies.set("fsm_dash_auth", login.cookies["fsm_dash_auth"])

        # Missing Origin & X-Requested-With -> 403
        r_no_csrf = await client.post("/dashboard/api/cache/clear")
        assert r_no_csrf.status_code == 403

        # Wrong Origin -> 403
        r_bad_origin = await client.post("/dashboard/api/cache/clear", headers={"Origin": "https://evil.example"})
        assert r_bad_origin.status_code == 403

        # X-Requested-With present -> 200
        r_ok = await client.post("/dashboard/api/cache/clear", headers={"X-Requested-With": "fetch"})
        assert r_ok.status_code == 200

        # Matching Origin -> 200
        r_origin_ok = await client.post("/dashboard/api/cache/clear", headers={"Origin": "http://test"})
        assert r_origin_ok.status_code == 200


@pytest.mark.asyncio
async def test_path_traversal_and_date_injection_rejected(async_client):
    assert (await async_client.get("/v1/schueler/foo%3Fbar=1")).status_code == 422
    assert (await async_client.get("/v1/schueler/..%2Fadmin")).status_code in (404, 422)
    assert (await async_client.get("/v1/schueler/a%26b=1")).status_code == 422
    assert (await async_client.get("/v1/kurse/kurs..bad")).status_code == 422
    assert (await async_client.delete("/v1/theorietermine/id%20space")).status_code == 422
    assert (await async_client.get("/v1/kontrolle/fl-1", params={"datum": "2026-01-01&foo=bar"})).status_code == 422
    assert (await async_client.get("/v1/termine/tagesbelegung", params={"filiale_id": "a?b=c"})).status_code == 422


@pytest.mark.asyncio
@respx.mock
async def test_sumup_webhook_status_hmac_and_atomic_lock(async_client, monkeypatch):
    # 1. Status allowlist ignores FAILED
    r_failed = await async_client.post(
        "/v1/webhooks/sumup",
        json={"id": "evt-f", "status": "FAILED", "amount": 50.0, "student_uuid": "stu-1"},
    )
    assert r_failed.status_code == 200
    assert r_failed.json()["action_taken"] == "ignored_status"

    # 2. HMAC verification enforced when secret configured
    monkeypatch.setattr(settings, "SUMUP_WEBHOOK_SECRET", "top-webhook-secret")
    body = json.dumps({"id": "evt-h1", "status": "SUCCESSFUL", "amount": 75.0, "student_uuid": "stu-h"}).encode()

    r_missing = await async_client.post("/v1/webhooks/sumup", content=body, headers={"Content-Type": "application/json"})
    assert r_missing.status_code == 401

    r_invalid = await async_client.post(
        "/v1/webhooks/sumup",
        content=body,
        headers={"Content-Type": "application/json", "X-SumUp-Signature": "deadbeef"},
    )
    assert r_invalid.status_code == 401

    respx.get("https://api.fahrschulmanager.de/v1/zahlungen/vorlage").respond(
        status_code=200, json={"fidKunde": "stu-h", "kunde": "Max"}
    )
    respx.post("https://api.fahrschulmanager.de/v1/zahlungen").respond(
        status_code=201, json={"viewModel": {"id": "p-1"}}
    )

    good_sig = hmac.new(b"top-webhook-secret", body, hashlib.sha256).hexdigest()
    r_valid = await async_client.post(
        "/v1/webhooks/sumup",
        content=body,
        headers={"Content-Type": "application/json", "X-SumUp-Signature": f"sha256={good_sig}"},
    )
    assert r_valid.status_code == 200
    assert r_valid.json()["action_taken"] == "booked_payment"

    # 3. Atomic set_nx works in memory cache
    mem = AsyncTTLCache()
    assert await mem.set_nx("k1", {"a": 1}, ttl_seconds=10) is True
    assert await mem.set_nx("k1", {"a": 2}, ttl_seconds=10) is False

    # 4. Lock released when upstream fails so retry succeeds
    monkeypatch.setattr(settings, "SUMUP_WEBHOOK_SECRET", "")
    await cache.delete("fsm:webhook:processed:evt-retry")
    respx.post("https://api.fahrschulmanager.de/v1/zahlungen").mock(
        return_value=httpx.Response(400, json={"message": "bad data"})
    )
    r_err = await async_client.post(
        "/v1/webhooks/sumup",
        json={"id": "evt-retry", "status": "PAID", "amount": 25.0, "student_uuid": "stu-h"},
    )
    assert r_err.status_code == 500
    assert await cache.get("fsm:webhook:processed:evt-retry") is None


@pytest.mark.asyncio
async def test_validation_error_strips_input(async_client):
    resp = await async_client.post("/v1/schueler/suche", json={"count": 999999})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, list) and detail
    for item in detail:
        assert "input" not in item


def test_valkey_url_redaction_and_glob_escape_and_ipv6():
    assert _redact_url_password("redis://default:s3cretPass@fsm-valkey:6379/0") == "redis://default:***@fsm-valkey:6379/0"
    assert _redact_url_password("redis://:onlypass@127.0.0.1:6379/0") == "redis://:***@127.0.0.1:6379/0"
    assert _redact_url_password("redis://fsm-valkey:6379/0") == "redis://fsm-valkey:6379/0"

    assert _escape_redis_glob("foo*bar?[0]\\x") == r"foo\*bar\?\[0\]\\x"

    assert _is_private_ip("::1") is True
    assert _is_private_ip("fd00::1234") is True
    assert _is_private_ip("2001:db8::1") is False


@pytest.mark.asyncio
async def test_create_termin_split_cap():
    von = dt.datetime(2026, 9, 1, 8, 0)
    bis = von + dt.timedelta(days=15)
    with pytest.raises(ValueError, match="14 Tagen"):
        await fsm_client.create_termin(fahrlehrer_id="11111111-1111-4111-8111-111111111111", von=von, bis=bis, titel="Huge")


@pytest.mark.asyncio
async def test_request_bounds_enforced(async_client):
    assert (await async_client.post("/v1/schueler/suche", json={"count": 5001})).status_code == 422
    assert (await async_client.get("/v1/schueler/suche", params={"count": 0})).status_code == 422
    termine = [
        {
            "von": "2026-09-01T18:00:00",
            "bis": "2026-09-01T19:30:00",
            "kapitel": f"T{i}",
            "fahrlehrer_id": "11111111-1111-4111-8111-111111111111",
        }
        for i in range(101)
    ]
    assert (await async_client.post("/v1/kurse/kurs-1/theorietermine", json={"termine": termine})).status_code == 422
