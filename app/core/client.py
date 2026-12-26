"""Central FSM API Client with OAuth2 PKCE login, connection pooling and auto-refresh."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import urllib.parse
import uuid
import zoneinfo
from typing import Any

import httpx

from app.core.cache import cache
from app.core.config import settings

logger = logging.getLogger("fsm_gateway.client")

CACHE_KEY_AUTH_TOKEN = "fsm:auth_token"
CACHE_KEY_API_KEY = "fsm:api_key"
CACHE_KEY_FAHRLEHRER = "fsm:fahrlehrer:active"
BERLIN_TZ = zoneinfo.ZoneInfo("Europe/Berlin")

# FSM blockiert seit 01.12.2026 Nicht-Browser-User-Agents auf Azure-Front-Door-Ebene
# mit HTTP 403 ("The request is blocked."). Alle Requests gegen login.fahren-lernen.de
# und portal.fahrschulmanager.de muessen deshalb einen Browser-UA senden.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


class FsmException(Exception):
    """Base exception for FSM errors."""


class FsmConfigError(FsmException):
    """Raised when configuration values are missing."""


class FsmAuthError(FsmException):
    """Raised when authentication fails."""


class FsmUpstreamBlockedError(FsmException):
    """Raised when FSM upstream blocks requests (e.g. Azure Front Door WAF or app_update_required)."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "waf_blocked",
        host: str = "",
        retry_after_seconds: int = 60,
        azure_ref: str | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.host = host
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.azure_ref = azure_ref


def _detect_upstream_block(resp: httpx.Response) -> tuple[str, str, str | None] | None:
    """Detects non-auth upstream blocks (Azure Front Door WAF, mobile app version gate).

    Returns (reason, human_message, azure_ref) if blocked, otherwise None.
    """
    if resp.status_code != 403:
        return None

    azure_ref = resp.headers.get("x-azure-ref")
    content_type = (resp.headers.get("content-type") or "").lower()
    body = resp.text or ""
    body_lower = body.lower()

    if "app_update_required" in body_lower:
        return (
            "app_update_required",
            "FSM Mobile API verlangt eine neuere App-Version (app_update_required).",
            azure_ref,
        )

    if azure_ref and ("text/html" in content_type or "the request is blocked" in body_lower):
        return (
            "waf_blocked",
            "Anfrage durch Azure Front Door WAF blockiert (403).",
            azure_ref,
        )

    if "the request is blocked" in body_lower and "text/html" in content_type:
        return (
            "waf_blocked",
            "Anfrage durch Upstream-WAF blockiert (403).",
            azure_ref,
        )

    return None


class FsmApiError(FsmException):
    """Raised when FSM API returns an HTTP error."""

    def __init__(self, status_code: int, message: str, response_body: Any = None):
        super().__init__(f"FSM API Error {status_code}: {message}")
        self.status_code = status_code
        self.response_body = response_body


def _normalize_iso_datetime(dt_val: dt.date | dt.datetime | str, is_end: bool = False) -> str:
    """Safely converts date or datetime into timezone-aware ISO string for FSM."""
    if isinstance(dt_val, dt.datetime):
        if dt_val.tzinfo is None:
            # Assume local German time if naive
            dt_val = dt_val.replace(tzinfo=BERLIN_TZ)
        return dt_val.isoformat()
    elif isinstance(dt_val, dt.date):
        t = dt.time(23, 59, 59) if is_end else dt.time(0, 0, 0)
        dt_obj = dt.datetime.combine(dt_val, t, tzinfo=BERLIN_TZ)
        return dt_obj.isoformat()
    return str(dt_val)


class FSMClient:
    """Async HTTP Client for Fahrschulmanager API communication."""

    def __init__(
        self,
        base_url: str | None = None,
        auth_url: str | None = None,
        portal_url: str | None = None,
        api_key: str | None = None,
        auth_token: str | None = None,
        timeout: float | None = None,
    ):
        # Normalize base URL removing any accidental trailing /v1, /v2, /v3
        raw_base = (base_url or settings.FSM_BASE_URL).rstrip("/")
        for v_suffix in ("/v1", "/v2", "/v3"):
            if raw_base.endswith(v_suffix):
                raw_base = raw_base[: -len(v_suffix)]
        self.base_url = raw_base.rstrip("/")

        self.auth_url = (auth_url or settings.FSM_AUTH_URL).rstrip("/")
        self.portal_url = (portal_url or settings.FSM_PORTAL_URL).rstrip("/")
        self._api_key = api_key or settings.FSM_API_KEY
        self._auth_token = auth_token or settings.FSM_AUTH_TOKEN
        self.timeout = timeout or settings.HTTP_TIMEOUT

        self._client: httpx.AsyncClient | None = None
        self._auth_lock = asyncio.Lock()
        self._token_obtained_at: float | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._circuit_state: dict[str, dict[str, Any]] = {}

    def _check_circuit(self, host: str) -> None:
        """Raises FsmUpstreamBlockedError immediately if the circuit breaker is open for host."""
        state = self._circuit_state.get(host)
        if not state:
            return
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        remaining = state["open_until"] - now
        if remaining > 0:
            retry_after = max(1, int(remaining))
            raise FsmUpstreamBlockedError(
                f"FSM Upstream ({host}) temporär blockiert ({state['reason']}) – Circuit Breaker aktiv, nächster Versuch in {retry_after}s.",
                reason=state["reason"],
                host=host,
                retry_after_seconds=retry_after,
                azure_ref=state.get("azure_ref"),
            )

    def _record_upstream_block(
        self,
        host: str,
        reason: str,
        message: str,
        azure_ref: str | None = None,
    ) -> FsmUpstreamBlockedError:
        """Opens/extends the exponential-backoff circuit breaker for host."""
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        prev = self._circuit_state.get(host)
        consecutive = (prev["consecutive_blocks"] + 1) if prev else 1
        backoff = min(
            settings.FSM_CIRCUIT_BREAKER_INITIAL_SECONDS * (2 ** (consecutive - 1)),
            settings.FSM_CIRCUIT_BREAKER_MAX_SECONDS,
        )
        self._circuit_state[host] = {
            "reason": reason,
            "message": message,
            "azure_ref": azure_ref,
            "opened_at": now,
            "open_until": now + backoff,
            "consecutive_blocks": consecutive,
        }
        ref_suffix = f" [x-azure-ref={azure_ref}]" if azure_ref else ""
        logger.error(
            "FSM Circuit Breaker GEÖFFNET für %s (%s, #%s, Backoff %ss)%s: %s",
            host,
            reason,
            consecutive,
            backoff,
            ref_suffix,
            message,
        )
        return FsmUpstreamBlockedError(
            f"{message} (Host: {host}, Backoff: {backoff}s)",
            reason=reason,
            host=host,
            retry_after_seconds=backoff,
            azure_ref=azure_ref,
        )

    def _record_upstream_success(self, host: str) -> None:
        """Closes the circuit breaker for host after a successful upstream response."""
        if host in self._circuit_state:
            self._circuit_state.pop(host, None)
            logger.info("FSM Circuit Breaker GESCHLOSSEN für %s (Upstream antwortet wieder).", host)

    def reset_circuit(self, host: str | None = None) -> list[str]:
        """Manually resets the circuit breaker for a specific host or all hosts."""
        if host:
            removed = [host] if self._circuit_state.pop(host, None) is not None else []
        else:
            removed = list(self._circuit_state.keys())
            self._circuit_state.clear()
        if removed:
            logger.info("FSM Circuit Breaker manuell zurückgesetzt für: %s", ", ".join(removed))
        return removed

    def get_circuit_status(self) -> dict[str, Any]:
        """Returns current circuit breaker status across all tracked upstream hosts."""
        now = dt.datetime.now(dt.timezone.utc).timestamp()
        hosts_info: dict[str, dict[str, Any]] = {}
        any_open = False
        for host, state in list(self._circuit_state.items()):
            remaining = max(0, int(state["open_until"] - now))
            is_open = remaining > 0
            if is_open:
                any_open = True
            hosts_info[host] = {
                "open": is_open,
                "reason": state["reason"],
                "message": state["message"],
                "azure_ref": state.get("azure_ref"),
                "retry_after_seconds": remaining,
                "consecutive_blocks": state["consecutive_blocks"],
            }
        return {
            "blocked": any_open,
            "hosts": hosts_info,
        }

    async def get_http_client(self) -> httpx.AsyncClient:
        """Returns the shared httpx.AsyncClient with connection limits and pooling."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=10.0),
                limits=httpx.Limits(
                    max_keepalive_connections=50,
                    max_connections=200,
                    keepalive_expiry=30.0,
                ),
                follow_redirects=True,
                headers={
                    "User-Agent": BROWSER_USER_AGENT,
                    "Referer": f"{self.portal_url}/",
                    "Accept": "application/json, text/plain, */*",
                },
            )
        return self._client

    async def close(self) -> None:
        """Closes the underlying HTTP client."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _pkce_pair(self) -> tuple[str, str]:
        """Generates a PKCE code_verifier and code_challenge."""
        verifier = (
            base64.urlsafe_b64encode(secrets.token_bytes(32))
            .rstrip(b"=")
            .decode("ascii")
        )
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        return verifier, challenge

    async def get_api_key(self) -> str:
        """Returns the currently cached or configured FSM API Key."""
        if self._api_key:
            return self._api_key
        cached_key = await cache.get(CACHE_KEY_API_KEY)
        if cached_key:
            return str(cached_key)
        return settings.FSM_API_KEY

    async def set_api_key(self, api_key: str) -> None:
        """Sets and caches the FSM API Key."""
        self._api_key = api_key
        await cache.set(CACHE_KEY_API_KEY, api_key, ttl=86400 * 30)

    async def get_auth_token(self) -> str | None:
        """Returns the current Bearer token from memory or cache."""
        if self._auth_token:
            return self._auth_token
        cached = await cache.get(CACHE_KEY_AUTH_TOKEN)
        if isinstance(cached, dict) and cached.get("token"):
            self._auth_token = str(cached["token"])
            if cached.get("obtained_at") and self._token_obtained_at is None:
                self._token_obtained_at = float(cached["obtained_at"])
            cookies_data = cached.get("cookies")
            if isinstance(cookies_data, list):
                shared_client = await self.get_http_client()
                for c in cookies_data:
                    if isinstance(c, dict) and c.get("name") and c.get("value") is not None:
                        shared_client.cookies.set(
                            c["name"],
                            c["value"],
                            domain=c.get("domain", ""),
                            path=c.get("path", "/"),
                        )
            return self._auth_token
        if cached:
            self._auth_token = str(cached)
            return self._auth_token
        return None

    async def set_auth_token(
        self,
        token: str,
        ttl: int = 43200,
        cookies: list[dict[str, str]] | None = None,
    ) -> None:
        """Stores the Bearer token, timestamp and optional BFF cookies in memory and TTL cache."""
        self._auth_token = token
        self._token_obtained_at = dt.datetime.now(dt.timezone.utc).timestamp()
        if cookies is not None:
            await cache.set(
                CACHE_KEY_AUTH_TOKEN,
                {"token": token, "obtained_at": self._token_obtained_at, "cookies": cookies},
                ttl=ttl,
            )
        else:
            await cache.set(CACHE_KEY_AUTH_TOKEN, token, ttl=ttl)

    async def auto_login(self, email: str | None = None, password: str | None = None) -> str:
        """Performs full OAuth2 PKCE login flow and SSO token exchange against FSM."""
        user_email = (email or settings.FSM_EMAIL).strip().strip("'\"")
        user_password = (password or settings.FSM_PASSWORD).strip().strip("'\"")

        if not user_email or not user_password:
            raise FsmConfigError("FSM_EMAIL und FSM_PASSWORD sind nicht konfiguriert.")

        masked_email = (
            user_email
            if "@" not in user_email
            else f"{user_email.split('@')[0][:3]}***@{user_email.split('@')[1]}"
        )
        logger.info("FSM: Starte automatischen Login für %s ...", masked_email)

        async with self._auth_lock:
            # Double-checked locking: check if another task refreshed token within last 30s
            existing_token = await self.get_auth_token()
            if existing_token and self._token_obtained_at and (
                dt.datetime.now(dt.timezone.utc).timestamp() - self._token_obtained_at < 30
            ):
                return existing_token

            # Dedicated client with cookies for login handshake
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(self.timeout, connect=10.0),
                headers={
                    "User-Agent": BROWSER_USER_AGENT,
                },
            ) as session:
                state = (
                    base64.urlsafe_b64encode(secrets.token_bytes(24))
                    .rstrip(b"=")
                    .decode("ascii")
                )
                verifier, challenge = self._pkce_pair()

                # Step 1: GET /connect/authorize
                auth_params = {
                    "response_type": "code",
                    "client_id": "fsm",
                    "redirect_uri": f"{self.portal_url}/login",
                    "scope": "openid profile offline_access fsm_api",
                    "state": state,
                    "nonce": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
                auth_url = f"{self.auth_url}/connect/authorize?{urllib.parse.urlencode(auth_params)}"

                try:
                    resp = await session.get(auth_url)
                    if resp.is_redirect:
                        login_url = resp.headers.get("location", "")
                        resp = await session.get(urllib.parse.urljoin(auth_url, login_url))
                    else:
                        login_url = str(resp.url)
                    html = resp.text
                except Exception as exc:
                    raise FsmAuthError(f"OAuth Authorize fehlgeschlagen: {exc}") from exc

                xsrf_match = re.search(r"<meta\s+name=[\"']xsrf[\"']\s+content=[\"']([^\"']+)[\"']", html)
                if not xsrf_match:
                    xsrf_match = re.search(r"content=[\"']([^\"']+)[\"']\s+name=[\"']xsrf[\"']", html)
                if not xsrf_match:
                    xsrf_match = re.search(r'name=["\']__RequestVerificationToken["\']\s+value=["\']([^"\']+)["\']', html)

                if not xsrf_match:
                    raise FsmAuthError("XSRF-Token konnte auf der FSM-Loginseite nicht gefunden werden.")

                xsrf = xsrf_match.group(1)
                parsed = urllib.parse.urlparse(login_url)
                qs = urllib.parse.parse_qs(parsed.query)
                return_url = qs.get("ReturnUrl", ["/connect/authorize/callback"])[0]

                # Step 2: Form POST to /account/login
                post_url = f"{self.auth_url}/account/login?ReturnUrl={urllib.parse.quote(return_url)}"
                form_data = {
                    "password": user_password,
                    "username": user_email,
                    "__RequestVerificationToken": xsrf,
                    "returnUrl": return_url,
                    "rememberLogin": "false",
                    "button": "login",
                }

                try:
                    post_resp = await session.post(
                        post_url,
                        data=form_data,
                        headers={
                            "Referer": login_url,
                            "Accept": "application/json, text/html, */*",
                        },
                    )
                except Exception as exc:
                    raise FsmAuthError(f"FSM Login-POST fehlgeschlagen: {exc}") from exc

                if post_resp.status_code >= 400:
                    logger.warning("FSM Login zurückgewiesen (HTTP %s).", post_resp.status_code)
                    raise FsmAuthError(f"FSM Login zurückgewiesen (HTTP {post_resp.status_code}).")

                callback_path = None
                try:
                    callback_path = post_resp.json()
                except Exception:
                    callback_path = post_resp.headers.get("Location")

                if not callback_path:
                    logger.warning("FSM Login lieferte keinen Callback-Pfad (HTTP %s).", post_resp.status_code)
                    raise FsmAuthError("FSM Login lieferte keinen Callback-Pfad.")

                callback_url = urllib.parse.urljoin(self.auth_url, callback_path)

                # Step 3: Call callback URL to obtain OAuth code
                cb_resp = await session.get(callback_url)
                redirect_target = cb_resp.headers.get("Location") or str(cb_resp.url)
                cb_qs = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_target).query)
                code = cb_qs.get("code", [None])[0]

                if not code:
                    raise FsmAuthError(f"FSM OAuth-Callback lieferte keinen Authorization-Code ({redirect_target}).")

                # Step 4: Exchange code for OIDC token
                token_data = {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": f"{self.portal_url}/login",
                    "code_verifier": verifier,
                    "client_id": "fsm",
                }
                token_resp = await session.post(
                    f"{self.auth_url}/connect/token",
                    data=token_data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                if token_resp.status_code != 200:
                    logger.warning("FSM Token-Austausch fehlgeschlagen (HTTP %s).", token_resp.status_code)
                    raise FsmAuthError(f"Token-Austausch fehlgeschlagen (HTTP {token_resp.status_code}).")

                oidc_res = token_resp.json()
                oauth_access_token = oidc_res.get("access_token")
                if not oauth_access_token:
                    raise FsmAuthError("Kein access_token in connect/token Antwort.")

                # Step 5: Exchange OIDC token via Portal-BFF SSO exchange.
                # FSM hat den legacy x-fsm-apikey abgeschafft (Rotation 13.10.2026);
                # der offizielle Login-Pfad des Portals ist /bff/auth/sso/exchange,
                # der keinem API-Key bedarf.
                hardware_id = str(uuid.uuid4())

                await session.get(f"{self.portal_url}/bff/xsrf-token")
                xsrf = session.cookies.get("__Host-XSRF-TOKEN")

                sso_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Referer": f"{self.portal_url}/login",
                    "Origin": self.portal_url,
                }
                if xsrf:
                    sso_headers["X-XSRF-TOKEN"] = xsrf

                sso_payload = {"viewModel": {"access_token": oauth_access_token}}

                sso_resp = await session.post(
                    f"{self.portal_url}/bff/auth/sso/exchange?hardwareId={hardware_id}",
                    json=sso_payload,
                    headers=sso_headers,
                )

                if sso_resp.status_code != 200:
                    logger.warning("FSM SSO-Austausch fehlgeschlagen (HTTP %s).", sso_resp.status_code)
                    raise FsmAuthError(f"SSO-Austausch fehlgeschlagen (HTTP {sso_resp.status_code}).")

                sso_data = sso_resp.json()
                final_auth_token = sso_data.get("viewModel", {}).get("authToken")
                if not final_auth_token:
                    raise FsmAuthError("Kein authToken im SSO viewModel enthalten.")

                # Der Portal-BFF authentifiziert API-Aufrufe per Session-Cookie,
                # nicht per Bearer - Cookies aus dem Login-Handshake uebernehmen.
                shared_client = await self.get_http_client()
                portal_host = urllib.parse.urlparse(self.portal_url).hostname or "portal.fahrschulmanager.de"
                persisted_cookies: list[dict[str, str]] = []
                for name, value in session.cookies.items():
                    if name.startswith("__Host-"):
                        shared_client.cookies.set(name, value, domain=portal_host, path="/")
                        persisted_cookies.append({"name": name, "value": value, "domain": portal_host, "path": "/"})
                    else:
                        shared_client.cookies.set(name, value, domain=".fahrschulmanager.de")
                        persisted_cookies.append({"name": name, "value": value, "domain": ".fahrschulmanager.de", "path": "/"})
                await self.set_auth_token(final_auth_token, cookies=persisted_cookies)
                logger.info("FSM: Login erfolgreich abgeschlossen. Neues Bearer Token hinterlegt.")
                return final_auth_token

    async def _ensure_token(self) -> str:
        """Ensures a valid auth token is available, logging in if needed."""
        token = await self._maybe_proactive_refresh()
        if token:
            return token
        return await self.auto_login()

    async def _maybe_proactive_refresh(self) -> str | None:
        """Returns the current token and triggers a background re-login if it's aging out.

        Proactively refreshes the token before it can expire mid-request. Returns the
        still-valid old token immediately; the fresh token replaces it asynchronously.
        Returns None if no token exists (fresh start -> reactive auto_login needed).
        """
        token = await self.get_auth_token()
        if not token:
            return None
        if self._token_obtained_at is None:
            return token  # Nach Restart unbekanntes Alter -> reaktiv lassen
        age = dt.datetime.now(dt.timezone.utc).timestamp() - self._token_obtained_at
        if age < settings.FSM_TOKEN_MAX_AGE_SECONDS:
            return token
        if self._refresh_task and not self._refresh_task.done():
            return token  # Single-Flight: läuft bereits
        self._refresh_task = asyncio.create_task(self._safe_proactive_relogin())
        return token

    async def _safe_proactive_relogin(self) -> None:
        """Background re-login that never propagates exceptions to callers."""
        try:
            await self.auto_login()
            logger.info("FSM: Proaktiver Token-Refresh abgeschlossen.")
        except Exception as exc:
            logger.warning("FSM: Proaktiver Token-Refresh fehlgeschlagen (reaktiver Pfad bleibt aktiv): %s", exc)

    async def _build_headers(self) -> tuple[dict[str, str], str]:
        """Builds default request headers with Bearer token and returns (headers, token)."""
        token = await self._ensure_token()

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.portal_url}/",
            "User-Agent": BROWSER_USER_AGENT,
        }
        if token:
            headers["Authorization"] = token if token.startswith("Bearer ") else f"Bearer {token}"
        return headers, token

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_data: Any = None,
        data: Any = None,
        retry_on_401: bool = True,
        headers_override: dict[str, str] | None = None,
        base_url_override: str | None = None,
    ) -> Any:
        """Executes an authenticated HTTP request to FSM with transparent 401 re-login."""
        client = await self.get_http_client()

        normalized_path = path.lstrip("/")
        if base_url_override:
            base = base_url_override.rstrip("/")
            url = f"{base}/{normalized_path}"
        else:
            # API-Aufrufe laufen ueber den Portal-BFF (Session-Proxy), seit FSM
            # den legacy x-fsm-apikey abgeschafft hat.
            bff_base = (settings.FSM_BFF_URL or f"{self.portal_url}/bff/api").rstrip("/")
            url = f"{bff_base}/{normalized_path}"

        target_host = urllib.parse.urlparse(url).hostname or ""
        if target_host:
            self._check_circuit(target_host)

        headers, token_used = await self._build_headers()
        if headers_override:
            headers.update(headers_override)

        clean_params = {k: v for k, v in (params or {}).items() if v is not None} if params else None

        try:
            resp = await client.request(
                method=method.upper(),
                url=url,
                params=clean_params,
                json=json_data,
                data=data,
                headers=headers,
            )

            # WAF-Block / Mobile-App-Versionssperre VOR Auth-Handling erkennen,
            # damit kein sinnloser auto_login()-Sturm ausgelöst wird.
            upstream_block = _detect_upstream_block(resp)
            if upstream_block is not None:
                reason, block_msg, azure_ref = upstream_block
                raise self._record_upstream_block(target_host, reason, block_msg, azure_ref=azure_ref)

            # Check for Auth failure (401, 403 oder Redirect zur Login-Seite) -> auto re-login
            is_auth_failure = (
                resp.status_code in (401, 403)
                or "/login" in resp.url.path
                or "login.fahren-lernen.de" in (resp.url.host or "")
            )
            if is_auth_failure and retry_on_401:
                logger.warning(
                    "FSM API: Auth-Fehler (Status %s, URL %s). Prüfe Re-Login...",
                    resp.status_code,
                    resp.url,
                )
                current_token = await self.get_auth_token()
                # Only perform auto_login if token has not already been refreshed by another concurrent task
                if current_token == token_used:
                    await self.auto_login()
                return await self.request(
                    method=method,
                    path=path,
                    params=params,
                    json_data=json_data,
                    data=data,
                    retry_on_401=False,
                    headers_override=headers_override,
                    base_url_override=base_url_override,
                )
            if is_auth_failure and not retry_on_401:
                logger.error("FSM API: Authentifizierungsfehler nach Re-Login (%s) auf %s", resp.status_code, url)
                raise FsmAuthError(f"FSM Authentifizierungsfehler ({resp.status_code}) auf {url}")

            if target_host:
                self._record_upstream_success(target_host)

            if resp.status_code >= 400:
                err_text = resp.text
                err_json = None
                try:
                    err_json = resp.json()
                except Exception:
                    pass

                msg = f"HTTP {resp.status_code}"
                if isinstance(err_json, dict):
                    responses = err_json.get("responses", [])
                    if responses and isinstance(responses, list) and "errorMessage" in responses[0]:
                        msg = responses[0]["errorMessage"]
                    elif "message" in err_json:
                        msg = err_json["message"]
                    elif "error" in err_json:
                        msg = str(err_json["error"])

                # FSM 400/404 sind Fachantworten (Konflikt/unbekanntes Objekt),
                # keine Gateway-Störungen – deshalb nur WARN, nicht ERROR.
                log_fn = logger.warning if resp.status_code in (400, 404) else logger.error
                log_fn("FSM API Error (%s) auf %s: %s", resp.status_code, url, msg)
                raise FsmApiError(resp.status_code, msg, response_body=err_json or err_text)

            if not resp.text.strip():
                return None

            try:
                return resp.json()
            except json.JSONDecodeError:
                return resp.text

        except httpx.RequestError as exc:
            logger.error("FSM API Netzwerkfehler bei %s: %s", url, exc)
            raise FsmException(f"Verbindungsfehler zu FSM ({url}): {exc}") from exc

    # =========================================================================
    # High-Level Business Methods
    # =========================================================================

    async def get_auth_status(self) -> dict[str, Any]:
        """Checks authentication status and token validity."""
        token = await self.get_auth_token()
        has_credentials = bool(settings.FSM_EMAIL and settings.FSM_PASSWORD)

        status_info = {
            "authenticated": bool(token),
            "has_credentials": has_credentials,
            "fsm_base_url": self.base_url,
            "email": settings.FSM_EMAIL if settings.FSM_EMAIL else None,
            "has_api_key": bool(await self.get_api_key()),
            "has_token": bool(token),
        }

        if token:
            try:
                res = await self.request("GET", "v1/lehrer/fahrlehrer", params={"onlyActive": "true"}, retry_on_401=False)
                status_info["valid"] = isinstance(res, list)
            except Exception:
                status_info["valid"] = False
        else:
            status_info["valid"] = False

        return status_info

    async def get_fahrlehrer(self, only_active: bool = True, fresh: bool = False) -> list[dict[str, Any]]:
        """Retrieves list of instructors, caching active instructors."""
        cache_key = f"{CACHE_KEY_FAHRLEHRER}:{only_active}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request(
            "GET",
            "v1/lehrer/fahrlehrer",
            params={"onlyActive": "true" if only_active else "false"},
        )

        instructors: list[dict[str, Any]] = []
        if isinstance(res, list):
            for row in res:
                if not isinstance(row, dict):
                    continue
                vorname = (row.get("vorname") or "").strip()
                nachname = (row.get("nachname") or "").strip()
                voller_name = f"{vorname} {nachname}".strip()
                if not voller_name:
                    voller_name = row.get("displayName") or row.get("name") or "Unbekannt"

                row["voller_name"] = voller_name
                row["name"] = voller_name
                instructors.append(row)

        await cache.set(cache_key, instructors, ttl=settings.FAHRLEHRER_CACHE_TTL_SECONDS)
        return instructors

    async def get_kalender(
        self,
        fahrlehrer_id: str,
        start_date: dt.date | dt.datetime | str,
        end_date: dt.date | dt.datetime | str,
        only_buchbar: bool = False,
        skip_deleted: bool = True,
    ) -> list[dict[str, Any]]:
        """Retrieves raw calendar events for an instructor from FSM API."""
        start_iso = _normalize_iso_datetime(start_date, is_end=False)
        end_iso = _normalize_iso_datetime(end_date, is_end=True)

        params = {
            "onlyBuchbar": "true" if only_buchbar else "false",
            "start": start_iso,
            "end": end_iso,
            "displayBegleitfahrzeug": "false",
            "skipDeleted": "true" if skip_deleted else "false",
        }

        path = f"v1/termine/lehrer/{fahrlehrer_id}"
        res = await self.request("GET", path, params=params)
        return res if isinstance(res, list) else []

    async def _fetch_kontrolle_table(
        self,
        path: str,
        page_size: int = 500,
        max_pages: int = 20,
    ) -> list[dict[str, Any]]:
        """Fetches all rows from a paginated Portal-BFF kontrolle v2 table endpoint."""
        items: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            res = await self.request(
                "GET",
                path,
                params={
                    "skipDeleted": "true",
                    "pagination.page": str(page),
                    "pagination.pageSize": str(page_size),
                    "pagination.count": str(page_size),
                },
            )
            if isinstance(res, list):
                return [r for r in res if isinstance(r, dict)]
            if not isinstance(res, dict):
                break

            rows = res.get("rows", [])
            if not isinstance(rows, list) or not rows:
                break

            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("data"), dict):
                    items.append(row["data"])

            pagination = res.get("pagination") if isinstance(res.get("pagination"), dict) else {}
            total_count = pagination.get("totalCount")
            if total_count is not None:
                if len(items) >= int(total_count):
                    break
            elif len(rows) < page_size:
                break
        return items

    async def get_kontrolle(
        self,
        fahrlehrer_id: str,
        datum: dt.date | dt.datetime | str,
    ) -> list[dict[str, Any]]:
        """Retrieves booked services (Leistungen) for an instructor on a given day.

        Mirrors the FSM portal's "Kontrolle" view via Portal-BFF, filtering
        client-side by fidFahrlehrer and enriching TH rows with von/bis times
        from v2/theoriestunden/kontrolle.
        """
        date_str = str(_normalize_iso_datetime(datum, is_end=False))[:10]
        clean_fl_id = str(fahrlehrer_id).strip().lower()

        all_rows = await self._fetch_kontrolle_table(f"v2/leistungen/kontrolle/{date_str}/{date_str}")

        matched: list[dict[str, Any]] = []
        needs_th_lookup = False
        for row in all_rows:
            if str(row.get("fidFahrlehrer") or "").strip().lower() != clean_fl_id:
                continue
            item = dict(row)
            if not item.get("displayname") and (item.get("nachname") or item.get("vorname")):
                item["displayname"] = ", ".join(p for p in (item.get("nachname"), item.get("vorname")) if p)
            if (item.get("leistungsart") or "").upper() == "TH" and not item.get("theoriestunde"):
                needs_th_lookup = True
            matched.append(item)

        if needs_th_lookup:
            try:
                th_rows = await self._fetch_kontrolle_table(
                    f"v2/theoriestunden/kontrolle/{date_str}/{date_str}"
                )
                th_by_id = {str(th["id"]): th for th in th_rows if th.get("id")}
                for item in matched:
                    if (item.get("leistungsart") or "").upper() == "TH" and not item.get("theoriestunde"):
                        th_info = th_by_id.get(str(item.get("id") or ""))
                        if th_info:
                            item["theoriestunde"] = th_info
            except Exception as exc:
                logger.warning(
                    "Kontrolle %s %s: Theoriestunden-Kontrolle-Abruf fehlgeschlagen: %s",
                    clean_fl_id,
                    date_str,
                    exc,
                )

        return matched

    async def get_arbeitszeit(
        self,
        fahrlehrer_id: str,
        datum: dt.date | dt.datetime | str,
    ) -> dict[str, Any]:
        """Retrieves FSM's own daily workload summary (praxis/sonstiges minutes) for an instructor."""
        d = _normalize_iso_datetime(datum, is_end=False)
        iso_dt = f"{str(d)[:10]}T10:00:00.000Z"
        path = f"v1/lehrer/arbeitszeit/{str(fahrlehrer_id).strip()}"
        params = {"date": iso_dt}
        res = await self.request("GET", path, params=params)
        return res if isinstance(res, dict) else {}

    async def _invalidate_calendar_cache(self, fahrlehrer_id: str | None = None) -> None:
        """Invalidates calendar cache entries for one instructor or all instructors."""
        if fahrlehrer_id:
            clean_fl_id = str(fahrlehrer_id).strip()
            await cache.delete_prefix(f"fsm:kalender:{clean_fl_id}")
            await cache.delete_prefix(f"kalender:{clean_fl_id}")
        else:
            await cache.delete_prefix("fsm:kalender:")
            await cache.delete_prefix("kalender:")

    async def create_termin(
        self,
        fahrlehrer_id: str,
        von: dt.datetime,
        bis: dt.datetime,
        titel: str,
        leistungsart_id: str | None = None,
        terminart: str = "PX",
        schueler_id: str | None = None,
        fahrzeug_id: str | None = None,
        gebucht: bool = False,
    ) -> list[str]:
        """Creates appointment/blocker. Automatically splits blocks exceeding 600 min."""
        clean_fl_id = str(fahrlehrer_id).strip()
        leistungsart = leistungsart_id or settings.FSM_DEFAULT_LEISTUNGSART_ID
        duration_minutes = (bis - von).total_seconds() / 60.0

        created_ids: list[str] = []

        if duration_minutes > 600:
            if duration_minutes > 14 * 24 * 60:
                raise ValueError("Terminzeitraum überschreitet das Maximum von 14 Tagen.")
            total_blocks = int(duration_minutes // 600) + (1 if duration_minutes % 600 != 0 else 0)
            if total_blocks > 20:
                raise ValueError(f"Terminzeitraum würde {total_blocks} Teilblöcke erzeugen (Maximum: 20).")

            current_start = von
            block_idx = 1

            while current_start < bis:
                current_end = min(current_start + dt.timedelta(minutes=600), bis)
                block_title = f"{titel} (Teil {block_idx}/{total_blocks})"

                payload = {
                    "viewModel": {
                        "von": _normalize_iso_datetime(current_start),
                        "bis": _normalize_iso_datetime(current_end),
                        "fidFahrlehrer": [fahrlehrer_id],
                        "fidTerminart": terminart,
                        "gebucht": gebucht,
                        "fidFahrzeug": fahrzeug_id,
                        "fidLeistungsart": leistungsart,
                        "texte": block_title,
                        "fidSchueler": schueler_id,
                    }
                }
                res = await self.request("POST", "v1/termine", json_data=payload)
                tid = res.get("viewModel", {}).get("id") if isinstance(res, dict) else None
                if tid:
                    created_ids.append(str(tid))

                current_start = current_end
                block_idx += 1
        else:
            payload = {
                "viewModel": {
                    "von": _normalize_iso_datetime(von),
                    "bis": _normalize_iso_datetime(bis),
                    "fidFahrlehrer": [fahrlehrer_id],
                    "fidTerminart": terminart,
                    "gebucht": gebucht,
                    "fidFahrzeug": fahrzeug_id,
                    "fidLeistungsart": leistungsart,
                    "texte": titel,
                    "fidSchueler": schueler_id,
                }
            }
            res = await self.request("POST", "v1/termine", json_data=payload)
            tid = res.get("viewModel", {}).get("id") if isinstance(res, dict) else None
            if tid:
                created_ids.append(str(tid))
            elif isinstance(res, dict) and "id" in res:
                created_ids.append(str(res["id"]))

        await self._invalidate_calendar_cache(clean_fl_id)
        return created_ids

    async def update_termin(
        self,
        termin_id: str,
        fahrlehrer_id: str,
        von: dt.datetime,
        bis: dt.datetime,
        titel: str,
        leistungsart_id: str | None = None,
        terminart: str = "PX",
        schueler_id: str | None = None,
        fahrzeug_id: str | None = None,
        gebucht: bool = False,
    ) -> bool:
        """Updates an existing calendar appointment in FSM."""
        clean_fl_id = str(fahrlehrer_id).strip()
        leistungsart = leistungsart_id or settings.FSM_DEFAULT_LEISTUNGSART_ID
        payload = {
            "viewModel": {
                "id": termin_id,
                "von": _normalize_iso_datetime(von),
                "bis": _normalize_iso_datetime(bis),
                "fidFahrlehrer": [fahrlehrer_id],
                "fidTerminart": terminart,
                "gebucht": gebucht,
                "fidFahrzeug": fahrzeug_id,
                "fidLeistungsart": leistungsart,
                "texte": titel,
                "fidSchueler": schueler_id,
            }
        }
        res = await self.request("PUT", "v1/termine", json_data=payload)
        if res is not None:
            await self._invalidate_calendar_cache(clean_fl_id)
            return True
        return False

    async def delete_termin(self, termin_id: str) -> bool:
        """Deletes an appointment from FSM by UUID."""
        payload = {"viewModel": {"id": termin_id}}
        try:
            await self.request("DELETE", "v1/termine", json_data=payload)
            await self._invalidate_calendar_cache()
            return True
        except FsmApiError as exc:
            if exc.status_code in (404, 405):
                await self.request("DELETE", f"v1/termine/termin/{termin_id}")
                await self._invalidate_calendar_cache()
                return True
            raise

    async def create_kurs(
        self,
        kennung: str,
        bezeichnung: str,
        beginn: dt.datetime,
        ende: dt.datetime,
        uhrzeit_von: dt.datetime,
        uhrzeit_bis: dt.datetime,
        theoriegruppen: list[str] | None = None,
        filiale_id: str | None = None,
        maximalteilnehmer: int | None = None,
        ueberbuchung_moeglich: bool = True,
        buchbar_bei_onlineanmeldung: bool = True,
        fahrschule123: bool = True,
    ) -> dict[str, Any]:
        """Creates a new course container (e.g. theory course) in FSM."""
        fid_filiale = filiale_id or settings.FSM_DEFAULT_FILIALE_ID
        payload = {
            "viewModel": {
                "id": "00000000-0000-0000-0000-000000000000",
                "kennung": kennung,
                "bezeichnung": bezeichnung,
                "beginn": _normalize_iso_datetime(beginn),
                "ende": _normalize_iso_datetime(ende),
                "maximalteilnehmer": maximalteilnehmer,
                "uhrzeitVon": _normalize_iso_datetime(uhrzeit_von),
                "uhrzeitBis": _normalize_iso_datetime(uhrzeit_bis),
                "ueberbuchungMoeglich": ueberbuchung_moeglich,
                "fahrschule123": fahrschule123,
                "buchbarBeiOnlineanmeldung": buchbar_bei_onlineanmeldung,
                "theoriegruppen": theoriegruppen or ["*"],
                "filialen": [fid_filiale],
                "fidFiliale": fid_filiale,
                "homepage": None,
                "homepageVerdeckt": None,
                "buchbarNachBeginn": None,
            }
        }
        res = await self.request("POST", "v1/kurse", json_data=payload)
        vm = res.get("viewModel", {}) if isinstance(res, dict) else {}
        return vm if isinstance(vm, dict) else {}

    async def delete_kurs(self, kurs_id: str) -> bool:
        """Deletes a course container from FSM by UUID."""
        payload = {"viewModel": {"id": kurs_id}}
        await self.request("DELETE", "v1/kurse", json_data=payload)
        return True

    async def add_kursteilnehmer(self, kurs_id: str, schueler_ids: list[str]) -> list[str]:
        """
        Adds one or more students to a course in FSM.
        Preserves existing participants by fetching current enrolled students first
        and sending the union of existing and new students to FSM's POST /v1/kursteilnehmer.
        """
        try:
            existing = await self.get_kurs_teilnehmer(kurs_id)
            existing_ids = [
                str(p["id"])
                for p in existing
                if isinstance(p, dict) and p.get("id")
            ]
        except Exception as exc:
            logger.warning("Konnte bestehende Teilnehmer für Kurs %s nicht vorab laden: %s", kurs_id, exc)
            existing_ids = []

        combined_ids: list[str] = list(existing_ids)
        for sid in schueler_ids:
            clean_sid = str(sid).strip()
            if clean_sid and clean_sid not in combined_ids:
                combined_ids.append(clean_sid)

        payload = {"viewModel": {"teilnehmer": combined_ids, "kursId": kurs_id}}
        res = await self.request("POST", "v1/kursteilnehmer", json_data=payload)
        vm = res.get("viewModel", {}) if isinstance(res, dict) else {}
        added = vm.get("teilnehmer") if isinstance(vm, dict) else None
        return [str(sid) for sid in added] if isinstance(added, list) else list(combined_ids)

    async def list_kurse(self, active: bool = True) -> list[dict[str, Any]]:
        """Listet Kurs-Container aus FSM (Stammdaten, kein Tagesplan)."""
        res = await self.request("GET", "v2/kurse", params={"active": "true" if active else "false"})
        rows = res.get("rows", []) if isinstance(res, dict) else []
        return [row["data"] for row in rows if isinstance(row, dict) and "data" in row]

    async def get_kurs(self, kurs_id: str) -> dict[str, Any] | None:
        """Holt die Stammdaten eines einzelnen Kurses (flaches JSON, kein Table-Format)."""
        res = await self.request("GET", f"v1/kurse/{kurs_id}")
        return res if isinstance(res, dict) else None

    async def get_kurs_teilnehmer(self, kurs_id: str) -> list[dict[str, Any]]:
        """Listet die in FSM eingetragenen Teilnehmer eines Kurses."""
        res = await self.request("GET", f"v1/kursteilnehmer/{kurs_id}")
        rows = res.get("rows", []) if isinstance(res, dict) else []
        return [row["data"] for row in rows if isinstance(row, dict) and "data" in row]

    async def get_kurs_termine(self, kurs_id: str) -> list[dict[str, Any]]:
        """Listet die geplanten Theorietermine (Tagesplan) eines Kurses."""
        res = await self.request("GET", f"v1/kurse/{kurs_id}/termine")
        rows = res.get("rows", []) if isinstance(res, dict) else []
        return [row["data"] for row in rows if isinstance(row, dict) and "data" in row]

    async def create_theorietermine_bulk(
        self,
        kurs_id: str,
        termine: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Legt den Tagesplan (Theorietermine) eines Kurses in FSM an. Jedes Element von
        `termine` erwartet: von, bis, kapitel, fahrlehrer_id, optional filiale_id,
        systemtheoriegruppe.
        """
        payload_termine = []
        affected_fl: set[str] = set()
        for t in termine:
            fl_id = t.get("fahrlehrer_id")
            if fl_id:
                affected_fl.add(str(fl_id).strip())
            payload_termine.append({
                "von": _normalize_iso_datetime(t["von"]),
                "bis": _normalize_iso_datetime(t["bis"]),
                "fidKurs": kurs_id,
                "fidTerminart": "PT",
                "gebucht": False,
                "fidFahrlehrer": [fl_id] if fl_id else [],
                "fidSystemtheoriegruppe": t.get("systemtheoriegruppe") or "*",
                "fidFiliale": t.get("filiale_id") or settings.FSM_DEFAULT_FILIALE_ID,
                "kapitel": t["kapitel"],
            })

        res = await self.request(
            "POST", "v1/termine/theorietermin/bulk", json_data={"viewModel": {"termine": payload_termine}}
        )
        for fl_id in affected_fl:
            await cache.delete_prefix(f"kalender:{fl_id}")
            await cache.delete_prefix(f"fsm:kalender:{fl_id}")
        vm = res.get("viewModel", []) if isinstance(res, dict) else []
        return vm if isinstance(vm, list) else []

    async def get_theorietermin(self, termin_id: str) -> dict[str, Any] | None:
        """Holt einen einzelnen Theorietermin (volles Objekt, für Update benötigt)."""
        res = await self.request("GET", f"v1/termine/theorietermin/{termin_id}")
        return res if isinstance(res, dict) else None

    async def update_theorietermin(
        self,
        termin_id: str,
        von: dt.datetime | None = None,
        bis: dt.datetime | None = None,
        kapitel: str | None = None,
        fahrlehrer_id: str | None = None,
    ) -> bool:
        """
        Aktualisiert einen Theorietermin. FSM's PUT erwartet das vollständige Objekt,
        nicht nur die geänderten Felder - daher wird der aktuelle Stand zuerst geholt
        und die Änderungen zusammengeführt.
        """
        current = await self.get_theorietermin(termin_id)
        if not current:
            raise FsmApiError(404, f"Theorietermin {termin_id} nicht gefunden")

        affected_fl: set[str] = {str(fid).strip() for fid in (current.get("fidFahrlehrer") or []) if fid}

        if von is not None:
            current["von"] = _normalize_iso_datetime(von)
        if bis is not None:
            current["bis"] = _normalize_iso_datetime(bis)
        if kapitel is not None:
            current["kapitel"] = kapitel
            current["bemerkung"] = kapitel
            gruppe_label = "Grundstoff" if current.get("fidSystemtheoriegruppe") == "*" else "Zusatzstoff"
            current["texte"] = f"TH-{gruppe_label}\n{kapitel}"
        if fahrlehrer_id is not None:
            current["fidFahrlehrer"] = [fahrlehrer_id]
            affected_fl.add(str(fahrlehrer_id).strip())

        await self.request("PUT", "v1/termine/theorietermin", json_data={"viewModel": current})
        for fl_id in affected_fl:
            await cache.delete_prefix(f"kalender:{fl_id}")
            await cache.delete_prefix(f"fsm:kalender:{fl_id}")
        return True

    async def delete_theorietermin(self, termin_id: str) -> bool:
        """Löscht einen einzelnen Theorietermin aus FSM."""
        payload = {"viewModel": {"id": termin_id}}
        await self.request("DELETE", "v1/termine/theorietermin", json_data=payload)
        await cache.delete_prefix("kalender:")
        await cache.delete_prefix("fsm:kalender:")
        return True

    async def search_schueler(
        self,
        query: str | None = None,
        vorname: str | None = None,
        nachname: str | None = None,
        kartei_nr: str | None = None,
        only_active: bool = True,
        count: int = 5000,
        index: int = 0,
    ) -> dict[str, Any]:
        """Searches students with smart multi-field merging, pagination and umlaut handling."""
        base_params = {
            "einfacheSuche": "true",
            "onlyActive": "true" if only_active else "false",
            "filter.activeFlag": "true" if only_active else "false",
            "filter.listFlag": "true",
            "filter.count": str(count),
            "filter.index": str(index),
        }

        # Case 1: Specific field search
        if vorname or nachname or kartei_nr:
            params = dict(base_params)
            if vorname:
                params["vorname"] = vorname.strip()
            if nachname:
                params["name"] = nachname.strip()
            if kartei_nr:
                params["karteiNr"] = kartei_nr.strip()
            res = await self.request("GET", "v2/schueler/suche", params=params)
            return res if isinstance(res, dict) else {"rows": []}

        # Case 2: General query search
        if query and query.strip():
            clean_q = query.strip()
            accumulated_rows: dict[str, dict[str, Any]] = {}

            async def _do_query(search_params: dict[str, str]):
                p = dict(base_params)
                p.update(search_params)
                try:
                    r = await self.request("GET", "v2/schueler/suche", params=p)
                    for item in r.get("rows", []) if isinstance(r, dict) else []:
                        sid = item.get("data", {}).get("id") or item.get("id")
                        if sid:
                            accumulated_rows[str(sid)] = item
                except Exception as exc:
                    logger.warning("Fehler bei Teilsuche %s: %s", search_params, exc)

            def _umlaut_variants(text: str) -> list[str]:
                low = text.lower()
                variants: list[str] = []
                # ASCII -> Umlaut (z.B. Bjoern Mueller -> Björn Müller)
                to_uml = (
                    text.replace("ae", "ä").replace("oe", "ö").replace("ue", "ü")
                    .replace("Ae", "Ä").replace("Oe", "Ö").replace("Ue", "Ü")
                )
                if to_uml != text:
                    variants.append(to_uml)
                # Umlaut -> ASCII (z.B. Björn -> Bjoern)
                to_ascii = (
                    text.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
                    .replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue")
                )
                if to_ascii != text and to_ascii not in variants:
                    variants.append(to_ascii)
                if "ss" in low:
                    ss_var = text.replace("ss", "ß")
                    if ss_var != text and ss_var not in variants:
                        variants.append(ss_var)
                return variants

            def _build_tasks_for_phrase(phrase: str) -> list[ Any ]:
                w_list = phrase.split()
                if len(w_list) >= 2:
                    pairs = {(w_list[0], " ".join(w_list[1:])), (" ".join(w_list[1:]), w_list[0])}
                    if len(w_list) >= 3:
                        pairs.add((" ".join(w_list[:-1]), w_list[-1]))
                        pairs.add((w_list[-1], " ".join(w_list[:-1])))
                    return [_do_query({"vorname": vn, "name": nn}) for vn, nn in pairs]
                t_list = [_do_query({"name": phrase}), _do_query({"vorname": phrase})]
                if any(c.isdigit() for c in phrase):
                    t_list.append(_do_query({"karteiNr": phrase}))
                return t_list

            await asyncio.gather(*_build_tasks_for_phrase(clean_q), return_exceptions=True)

            # Fallback bei Umlaut-/Transliterations-Abweichung (z.B. "Bjoern Mueller" vs. "Björn Müller")
            if not accumulated_rows:
                uml_tasks = []
                for var in _umlaut_variants(clean_q):
                    uml_tasks.extend(_build_tasks_for_phrase(var))
                if uml_tasks:
                    await asyncio.gather(*uml_tasks, return_exceptions=True)

            return {"rows": list(accumulated_rows.values())}

        # Case 3: No search query -> return standard paginated list
        res = await self.request("GET", "v2/schueler/suche", params=base_params)
        return res if isinstance(res, dict) else {"rows": []}

    async def get_schueler_details(self, student_uuid: str, fresh: bool = False) -> dict[str, Any]:
        """Fetches full student master data, address, classes and status (cached 300s).

        Nutzt bewusst GET v1/schueler/{id} (nicht die schlankere
        v1/schueler/kartei/{id}) - nur die volle Variante liefert u.a.
        `vorhandeneKlassen` (fuer Mehrfach-FEK-Auswertung) und die fuer
        PUT v1/schueler benoetigten Felder (siehe update_schueler_anmeldedatum).
        Live-Fund: die Kartei-Variante hier fuehrte dazu, dass Mehrfach-FEK-
        Anreicherung beim Import/Matching immer nur die eine bekannte Klasse
        zurueckgab, egal wie oft man es erneut versuchte.
        """
        cache_key = f"fsm:schueler:{student_uuid}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, dict):
                return cached

        res = await self.request("GET", f"v1/schueler/{student_uuid}")
        details = res if isinstance(res, dict) else {}
        if details:
            await cache.set(cache_key, details, ttl=settings.CACHE_TTL_SECONDS)
        return details

    async def get_schueler_fahrstunden(
        self,
        student_uuid: str,
        skip_deleted: bool = True,
        page: int = 1,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Retrieves driving lessons and paid status for a student."""
        params = {
            "skipDeleted": "true" if skip_deleted else "false",
            "pagination.page": str(page),
            "pagination.pageSize": str(page_size),
            "pagination.count": str(page_size),
        }
        res = await self.request("GET", f"v2/fahrstunden/kunde/{student_uuid}", params=params)
        return res if isinstance(res, dict) else {"rows": []}

    async def get_schueler_leistungen(
        self,
        student_uuid: str,
        skip_deleted: bool = True,
        page: int = 1,
        page_size: int = 500,
    ) -> dict[str, Any]:
        """Retrieves financial account services, payments and fees for a student."""
        params = {
            "skipDeleted": "true" if skip_deleted else "false",
            "pagination.page": str(page),
            "pagination.pageSize": str(page_size),
            "pagination.count": str(page_size),
        }
        res = await self.request("GET", f"v2/leistungen/{student_uuid}", params=params)
        return res if isinstance(res, dict) else {"rows": []}

    async def create_zahlung(
        self,
        student_uuid: str,
        betrag: float,
        datum: dt.date | dt.datetime | str,
        zahlungsart: str = "Karte",
        text: str = "SumUp Kartenzahlung",
        belegnummer: str | None = None,
    ) -> dict[str, Any]:
        """Records a payment (Gutschrift / Zahlung) for a student in FSM Cloud via v1/zahlungen."""
        clean_sid = str(student_uuid).strip()
        await cache.delete_prefix(f"fsm:schueler:{clean_sid}")
        await cache.delete_prefix(f"schueler:details:{clean_sid}")
        await cache.delete_prefix(f"fsm:leistungen:{clean_sid}")
        await cache.delete_prefix(f"schueler:leistungen:{clean_sid}")
        await cache.delete_prefix(f"fsm:fahrstunden:{clean_sid}")
        await cache.delete_prefix(f"schueler:fahrstunden:{clean_sid}")
        await cache.delete_prefix("fsm:suche:")

        datum_iso = _normalize_iso_datetime(datum)

        # 1. Vorlage für Schüler abrufen
        kunde_name = ""
        fid_steuer = 5
        steuersatz = 0.19

        try:
            vorlage = await self.request("GET", "v1/zahlungen/vorlage", params={"fidkunde": str(student_uuid)})
            if isinstance(vorlage, dict):
                kunde_name = vorlage.get("kunde") or kunde_name
                fid_steuer = vorlage.get("fidsteuer", fid_steuer)
                steuersatz = vorlage.get("steuersatz", steuersatz)
        except Exception as exc:
            logger.warning("Konnte Zahlungs-Vorlage für %s nicht abrufen: %s", student_uuid, exc)

        # 2. Passendes Kassenbuch ermitteln (Kartenzahlung für Karte / SumUp)
        fid_kassenbuch = "b6f0fff6-21f7-4a5f-8109-ae258b9e9912"
        kassenbuch_name = "Kartenzahlung"

        try:
            buecher = await self.request("GET", "v1/kassenbuecher")
            if isinstance(buecher, list):
                art_lower = (zahlungsart or "Karte").lower()
                for kb in buecher:
                    kb_bez = str(kb.get("bezeichnung") or "").lower()
                    if any(k in art_lower for k in ["karte", "sumup", "card"]) and "karte" in kb_bez:
                        fid_kassenbuch = str(kb.get("id"))
                        kassenbuch_name = str(kb.get("bezeichnung"))
                        break
                    elif any(k in art_lower for k in ["bank", "überweisung"]) and "bank" in kb_bez:
                        fid_kassenbuch = str(kb.get("id"))
                        kassenbuch_name = str(kb.get("bezeichnung"))
                        break
        except Exception as exc:
            logger.warning("Konnte Kassenbücher nicht abrufen, nutze Kartenzahlung-Standard: %s", exc)

        note_text = text or "SumUp Kartenzahlung"
        if belegnummer and belegnummer not in note_text:
            note_text = f"{note_text} ({belegnummer})"

        # 3. Anmeldedatum des Schülers prüfen (FSM erlaubt keine Buchungen vor dem Anmeldedatum)
        try:
            schueler = await self.get_schueler_details(student_uuid)
            if isinstance(schueler, dict) and schueler.get("anmeldedatum"):
                anmelde_str = str(schueler["anmeldedatum"])[:10]
                target_date_str = str(datum_iso)[:10]
                if target_date_str < anmelde_str:
                    logger.info(
                        "Zahlungsdatum %s liegt vor Anmeldedatum %s für Schüler %s -> setze Anmeldedatum auf Zahlungsdatum",
                        target_date_str,
                        anmelde_str,
                        student_uuid,
                    )
                    updated = await self.update_schueler_anmeldedatum(student_uuid, target_date_str)
                    if not updated:
                        logger.warning("Konnte Anmeldedatum nicht vorverlegen, passe Buchungsdatum an.")
                        datum_iso = f"{anmelde_str}T12:00:00+02:00"
                        if f"Zahlung vom {target_date_str}" not in note_text:
                            note_text = f"{note_text} (Zahlung vom {target_date_str})"
        except Exception as exc:
            logger.warning("Konnte Anmeldedatum für %s nicht abgleichen: %s", student_uuid, exc)

        payload = {
            "viewModel": {
                "fidKunde": student_uuid,
                "kunde": kunde_name,
                "fidKassenbuch": fid_kassenbuch,
                "kassenbuch": kassenbuch_name,
                "fidsteuer": fid_steuer,
                "steuersatz": steuersatz,
                "datum": datum_iso,
                "betrag": float(betrag),
                "bemerkung": note_text,
                "beleg": belegnummer or "",
            }
        }
        try:
            res = await self.request("POST", "v1/zahlungen", json_data=payload)
        except FsmApiError as exc:
            # Fallback bei Datumsvalidierungsfehlern seitens FSM
            if "Anmeldedatum" in str(exc):
                logger.warning("FSM verweigerte Datum wegen Anmeldedatum, versuche Anmeldedatum anzupassen: %s", exc)
                target_date_str = str(datum_iso)[:10]
                await self.update_schueler_anmeldedatum(student_uuid, target_date_str)
                res = await self.request("POST", "v1/zahlungen", json_data=payload)
            else:
                raise
        return res if isinstance(res, dict) else {"success": True, "result": res}

    async def update_schueler_anmeldedatum(
        self,
        student_uuid: str,
        new_anmeldedatum: dt.date | dt.datetime | str,
    ) -> bool:
        """Updates a student's registration date (Anmeldedatum) in FSM Cloud via PUT v1/schueler.

        Muss den vollen Datensatz von GET v1/schueler/{id} laden (nicht die
        schlankere v1/schueler/kartei/{id} - die fehlt z.B. fidAbrechnungsart,
        bankverbindung, skipDuplicateCheck), sonst lehnt FSMs PUT den Request mit
        einem generischen "An error occurred during authorization" ab (Live-Fund
        via fsm_live_monitor, 09/2026: identischer Request aus dem echten FSM-
        Webportal nutzt GET v1/schueler/{id} als Quelle für den PUT-Body).

        `kundenpreise` wird bewusst NICHT neu geladen: GET v1/preislisten/schueler/{id}
        liefert den globalen Preislisten-Katalog (alle Preislisten des Kontos),
        nicht die Zuordnung des Schülers - das im Kartei-Objekt bereits vorhandene
        `kundenpreise` (echte Zuordnung, z.B. `fidpreisliste`/`lfdnr`) unverändert
        mitschicken. Live-Fund: Überschreiben mit dem Katalog ließ FSMs PUT bei
        einem Schüler mit "Bitte geben Sie eine gültige 1. Preisliste an" scheitern.
        """
        try:
            kartei = await self.request("GET", f"v1/schueler/{student_uuid}")
            if not isinstance(kartei, dict):
                return False

            date_iso = _normalize_iso_datetime(new_anmeldedatum)
            kartei["anmeldedatum"] = date_iso

            await self.request("PUT", "v1/schueler", json_data={"viewModel": kartei})
            await cache.delete_prefix(f"fsm:schueler:{student_uuid}")
            await cache.delete_prefix(f"schueler:details:{student_uuid}")
            logger.info("Anmeldedatum für Schüler %s erfolgreich auf %s aktualisiert.", student_uuid, date_iso)
            return True
        except Exception as exc:
            logger.error("Fehler beim Aktualisieren des Anmeldedatums für %s: %s", student_uuid, exc)
            return False

    async def update_schueler_klasse(
        self,
        student_uuid: str,
        b197: bool = True,
        target_klasse: str | None = None,
    ) -> dict[str, Any]:
        """Aktualisiert die Führerscheinklasse eines Schülers in FSM Cloud via PUT v1/schueler.

        Unterstützt insbesondere das Upgrade von Klasse B auf B197 (Schlüsselzahl 197).
        """
        kartei = await self.request("GET", f"v1/schueler/{student_uuid}")
        if not isinstance(kartei, dict):
            raise FsmException(f"Schüler {student_uuid} konnte nicht geladen werden.")

        is_b197 = b197 or (str(target_klasse or "").upper() == "B197")

        if is_b197:
            kartei["b197"] = True

            # 1. In erwerbendeKlassen Schlüsselzahl 197 hinterlegen
            erw = kartei.get("erwerbendeKlassen")
            if isinstance(erw, list):
                for entry in erw:
                    if isinstance(entry, dict):
                        sz = entry.get("schluesselzahlen")
                        if not isinstance(sz, list):
                            sz = []
                        if "197" not in [str(x) for x in sz]:
                            sz.append("197")
                        entry["schluesselzahlen"] = sz

            # 2. In ausbildungen Schlüsselzahl 197 und ggf. klasseAbkuerzung anpassen
            ausb = kartei.get("ausbildungen")
            if isinstance(ausb, list):
                for a in ausb:
                    if isinstance(a, dict):
                        sz = a.get("schluesselzahlen")
                        if not isinstance(sz, list):
                            sz = []
                        if "197" not in [str(x) for x in sz]:
                            sz.append("197")
                        a["schluesselzahlen"] = sz
                        k_abk = str(a.get("klasseAbkuerzung") or a.get("klasseKennung") or a.get("klasse") or "")
                        if "B" in k_abk and "197" not in k_abk:
                            a["klasseAbkuerzung"] = "B(197)"

            # 3. Im Root-Feld 'klassen'
            curr_kl = str(kartei.get("klassen") or "").strip()
            if "197" not in curr_kl:
                if "B" in curr_kl:
                    kartei["klassen"] = re.sub(r"\bB\b", "B(197)", curr_kl)
                elif curr_kl:
                    kartei["klassen"] = f"{curr_kl}, B(197)"
                else:
                    kartei["klassen"] = "B(197)"
        else:
            kartei["b197"] = False
            # Schlüsselzahl 197 entfernen
            erw = kartei.get("erwerbendeKlassen")
            if isinstance(erw, list):
                for entry in erw:
                    if isinstance(entry, dict):
                        sz = entry.get("schluesselzahlen")
                        if isinstance(sz, list):
                            entry["schluesselzahlen"] = [str(x) for x in sz if str(x) != "197"]

            ausb = kartei.get("ausbildungen")
            if isinstance(ausb, list):
                for a in ausb:
                    if isinstance(a, dict):
                        sz = a.get("schluesselzahlen")
                        if isinstance(sz, list):
                            a["schluesselzahlen"] = [str(x) for x in sz if str(x) != "197"]
                        if a.get("klasseAbkuerzung") == "B(197)":
                            a["klasseAbkuerzung"] = "B"

            curr_kl = str(kartei.get("klassen") or "").strip()
            kartei["klassen"] = curr_kl.replace("B(197)", "B")

        # In FSM Cloud persistieren via PUT v1/schueler
        res = await self.request("PUT", "v1/schueler", json_data={"viewModel": kartei})

        # Relevante Caches leeren
        await cache.delete_prefix(f"fsm:schueler:{student_uuid}")
        await cache.delete_prefix(f"schueler:details:{student_uuid}")
        await cache.delete_prefix(f"fsm:ausbildung:{student_uuid}")
        await cache.delete_prefix(f"schueler:ausbildung:{student_uuid}")
        await cache.delete_prefix(f"fsm:schueler:kartei:{student_uuid}")
        await cache.delete_prefix(f"schueler:kartei:{student_uuid}")
        await cache.delete_prefix("fsm:suche:")

        final_klasse = kartei.get("klassen") or ("B(197)" if is_b197 else "B")
        logger.info("FSM Klasse für Schüler %s erfolgreich auf %s aktualisiert.", student_uuid, final_klasse)
        return {
            "success": True,
            "student_uuid": student_uuid,
            "klasse": final_klasse,
            "b197": is_b197,
            "result": res,
        }

    async def update_schueler_fahrlehrer(
        self,
        student_uuid: str,
        fid_fahrlehrer1: str | None = None,
        fahrlehrer1: str | None = None,
        fid_fahrlehrer2: str | None = None,
        fahrlehrer2: str | None = None,
    ) -> dict[str, Any]:
        """Aktualisiert die zugewiesenen Fahrlehrer (Fahrlehrer 1 & 2) eines Schülers in FSM Cloud via PUT v1/schueler."""
        kartei = await self.request("GET", f"v1/schueler/{student_uuid}")
        if not isinstance(kartei, dict):
            raise FsmException(f"Schüler {student_uuid} konnte nicht geladen werden.")

        # Wenn Fahrlehrer 1 übergeben wird (auch leere Strings/None zum Leeren)
        if fid_fahrlehrer1 is not None:
            kartei["fidFahrlehrer1"] = fid_fahrlehrer1 or None
            kartei["fahrlehrer1"] = fahrlehrer1 or None

        if fid_fahrlehrer2 is not None:
            kartei["fidFahrlehrer2"] = fid_fahrlehrer2 or None
            kartei["fahrlehrer2"] = fahrlehrer2 or None

        # In FSM Cloud persistieren via PUT v1/schueler
        res = await self.request("PUT", "v1/schueler", json_data={"viewModel": kartei})

        # Relevante Caches leeren
        await cache.delete_prefix(f"fsm:schueler:{student_uuid}")
        await cache.delete_prefix(f"schueler:details:{student_uuid}")
        await cache.delete_prefix(f"fsm:schueler:kartei:{student_uuid}")
        await cache.delete_prefix(f"schueler:kartei:{student_uuid}")
        await cache.delete_prefix("fsm:suche:")

        logger.info(
            "Fahrlehrer für Schüler %s erfolgreich aktualisiert: FL1=%s (%s), FL2=%s (%s)",
            student_uuid,
            kartei.get("fahrlehrer1"),
            kartei.get("fidFahrlehrer1"),
            kartei.get("fahrlehrer2"),
            kartei.get("fidFahrlehrer2"),
        )
        return {
            "success": True,
            "student_uuid": student_uuid,
            "fidFahrlehrer1": kartei.get("fidFahrlehrer1"),
            "fahrlehrer1": kartei.get("fahrlehrer1"),
            "fidFahrlehrer2": kartei.get("fidFahrlehrer2"),
            "fahrlehrer2": kartei.get("fahrlehrer2"),
            "result": res,
        }

    async def get_ausbildungen(self, student_uuid: str, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert Ausbildungsstand & Sonderfahrten-Zähler für einen Schüler."""
        cache_key = f"fsm:ausbildung:{student_uuid}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", f"v1/ausbildungen/kunde/{student_uuid}")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.AUSBILDUNG_CACHE_TTL_SECONDS)
        return items

    async def get_karteikarte(self, student_uuid: str, fresh: bool = False) -> dict[str, Any]:
        """Liefert die digitale Karteikarte (Fahrlehrer-Zuweisung, Prüfauftrag) für einen Schüler."""
        cache_key = f"fsm:schueler:kartei:{student_uuid}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, dict):
                return cached

        res = await self.request("GET", f"v1/schueler/kartei/{student_uuid}")
        data: dict[str, Any] = res if isinstance(res, dict) else {}
        await cache.set(cache_key, data, ttl=settings.AUSBILDUNG_CACHE_TTL_SECONDS)
        return data

    async def get_theoriestunden(self, student_uuid: str, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle absolvierten Theoriestunden eines Schülers."""
        cache_key = f"fsm:theorie:{student_uuid}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", f"v2/theoriestunden/kunde/{student_uuid}", params={"skipDeleted": "true", "pagination.pageSize": 100})
        items: list[dict[str, Any]] = []
        if isinstance(res, dict) and "rows" in res:
            for row in res.get("rows", []):
                d = row.get("data") or {}
                if d:
                    items.append(d)
        elif isinstance(res, list):
            items = res

        await cache.set(cache_key, items, ttl=settings.THEORIE_CACHE_TTL_SECONDS)
        return items

    async def get_theoriekapitel(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert den Katalog aller Theoriekapitel / Themen."""
        cache_key = "fsm:theoriekapitel"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v2/theoriekapitel")
        items: list[dict[str, Any]] = []
        if isinstance(res, dict) and "rows" in res:
            for row in res.get("rows", []):
                d = row.get("data") or {}
                if d:
                    items.append(d)
        elif isinstance(res, list):
            items = res

        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_fahrzeuge(self, only_active: bool = True, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert die Fahrzeugliste (Fuhrpark) der Fahrschule."""
        cache_key = f"fsm:fahrzeuge:{only_active}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v1/fahrzeug", params={"onlyActive": "true" if only_active else "false"})
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.FUHRPARK_CACHE_TTL_SECONDS)
        return items

    async def get_filialen(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle Filialen / Standorte der Fahrschule."""
        cache_key = "fsm:filialen"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v1/filialen")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_klassen(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle Führerscheinklassen der Fahrschule."""
        cache_key = "fsm:klassen"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v1/klassen")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_leistungsarten(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert den Katalog aller Leistungsarten / Preise."""
        cache_key = "fsm:leistungsarten"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v1/leistungen/leistungsarten")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_treffpunkte(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle hinterlegten Treffpunkte für Fahrstunden."""
        cache_key = "fsm:treffpunkte"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v2/treffpunkte")
        items: list[dict[str, Any]] = []
        if isinstance(res, dict) and "rows" in res:
            for row in res.get("rows", []):
                d = row.get("data") or {}
                if d:
                    items.append(d)
        elif isinstance(res, list):
            items = res

        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_pruefungsstatistik(
        self,
        jahr: int = 2026,
        zeitraum: int = 1,
        quartal: int = 0,
        fresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Liefert Prüfungsstatistiken pro Fahrlehrer."""
        cache_key = f"fsm:statistiken:pruefungen:lehrer:{jahr}:{zeitraum}:{quartal}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request(
            "GET",
            "v2/statistiken/pruefungen/lehrer",
            params={"jahr": str(jahr), "zeitraum": str(zeitraum), "quartal": str(quartal)},
        )
        items: list[dict[str, Any]] = []
        if isinstance(res, dict) and "rows" in res:
            for row in res.get("rows", []):
                data = row.get("data") or {}
                vals = data.get("values") or {}
                lehrer = vals.get("Lehrer", {}).get("value", "")
                if lehrer:
                    anm_str = str(vals.get("Praxis Anmeldungen", {}).get("value", "0"))
                    best_str = str(vals.get("Praxis Bestanden", {}).get("value", "0"))
                    quote_str = str(vals.get("Praxis Erfolgsquote", {}).get("value", "0%")).replace("%", "")
                    try:
                        anm = int(anm_str)
                        best = int(best_str)
                        quote = float(quote_str.replace(",", "."))
                    except Exception:
                        anm, best, quote = 0, 0, 0.0
                    items.append({
                        "name": lehrer,
                        "anmeldungen": anm,
                        "bestanden": best,
                        "durchgefallen": max(0, anm - best),
                        "erfolgsquote_pct": quote,
                    })

        await cache.set(cache_key, items, ttl=settings.STATISTIKEN_CACHE_TTL_SECONDS)
        return items

    async def get_pruefungsstatistik_klassen(
        self,
        jahr: int = 2026,
        zeitraum: int = 1,
        quartal: int = 0,
        fresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Liefert Prüfungsstatistiken pro Führerscheinklasse."""
        cache_key = f"fsm:statistiken:pruefungen:klassen:{jahr}:{zeitraum}:{quartal}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request(
            "GET",
            "v2/statistiken/pruefungen/klassen",
            params={"jahr": str(jahr), "zeitraum": str(zeitraum), "quartal": str(quartal)},
        )
        items: list[dict[str, Any]] = []
        if isinstance(res, dict) and "rows" in res:
            for row in res.get("rows", []):
                data = row.get("data") or {}
                vals = data.get("values") or {}
                klasse = vals.get("Klasse", {}).get("value", "")
                if klasse:
                    anm_str = str(vals.get("Praxis Anmeldungen", {}).get("value", "0"))
                    best_str = str(vals.get("Praxis Bestanden", {}).get("value", "0"))
                    quote_str = str(vals.get("Praxis Erfolgsquote", {}).get("value", "0%")).replace("%", "")
                    try:
                        anm = int(anm_str)
                        best = int(best_str)
                        quote = float(quote_str.replace(",", "."))
                    except Exception:
                        anm, best, quote = 0, 0, 0.0
                    items.append({
                        "name": klasse,
                        "anmeldungen": anm,
                        "bestanden": best,
                        "durchgefallen": max(0, anm - best),
                        "erfolgsquote_pct": quote,
                    })

        await cache.set(cache_key, items, ttl=settings.STATISTIKEN_CACHE_TTL_SECONDS)
        return items

    async def get_kassenbuecher(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle Kassenbücher."""
        cache_key = "fsm:kassenbuecher"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v1/kassenbuecher")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.KASSENBUCH_CACHE_TTL_SECONDS)
        return items

    async def get_kassenbuchungen(
        self,
        kassenbuch_id: str,
        jahr: int,
        monat: int | None = None,
        fresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Liefert Kassenbuchungen eines Kassenbuchs."""
        cache_key = f"fsm:kassenbuchungen:{kassenbuch_id}:{jahr}:{monat}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        params: dict[str, Any] = {"fidKassenbuch": kassenbuch_id, "jahr": str(jahr)}
        if monat is not None:
            params["monat"] = str(monat)

        res = await self.request("GET", "v1/kassenbuecher/kassenbuchungen", params=params)
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.KASSENBUCH_CACHE_TTL_SECONDS)
        return items

    async def get_preislisten(self, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle Preislisten (read-only)."""
        cache_key = "fsm:preislisten"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", "v1/preislisten")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_preispositionen(self, preisliste_id: str, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert alle Preispositionen einer Preisliste (read-only)."""
        cache_key = f"fsm:preispositionen:{preisliste_id}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", f"v1/preislisten/preispositionen/{preisliste_id}")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_schueler_preisliste(self, student_uuid: str, fresh: bool = False) -> list[dict[str, Any]]:
        """Liefert die für den Schüler hinterlegten Preispositionen (read-only)."""
        cache_key = f"fsm:schueler:preisliste:{student_uuid}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, list):
                return cached

        res = await self.request("GET", f"v1/preislisten/schueler/{student_uuid}")
        items: list[dict[str, Any]] = res if isinstance(res, list) else []
        await cache.set(cache_key, items, ttl=settings.STAMMDATEN_CACHE_TTL_SECONDS)
        return items

    async def get_theoriestunde_vorlage(self, student_uuid: str) -> dict[str, Any]:
        """Holt die vorausgefüllte Erfassungsvorlage für eine Theoriestunde."""
        res = await self.request("GET", "v1/theoriestunden/vorlage", params={"fidkunde": student_uuid})
        return res if isinstance(res, dict) else {}

    async def create_theoriestunde(
        self,
        student_uuid: str,
        student_name: str,
        filiale_id: str,
        filiale_name: str | None,
        fahrlehrer_id: str,
        fahrlehrer_name: str | None,
        systemtheoriegruppe: str,
        kapitel: str,
        datum: str,
        von: str,
        bis: str,
        minuten: int = 90,
        kurs_start_datum: str | None = None,
    ) -> dict[str, Any]:
        """Erfasst / bucht eine Theoriestunde für einen Schüler in FSM Cloud."""
        # Automatisch Fahrlehrername ergänzen falls leer
        if not fahrlehrer_name:
            all_fl = await self.get_fahrlehrer()
            for fl in all_fl:
                if str(fl.get("id")) == str(fahrlehrer_id):
                    fahrlehrer_name = fl.get("voller_name") or fl.get("name") or "Fahrlehrer"
                    break

        # Automatisch Filialname ergänzen falls leer
        if not filiale_name:
            all_fil = await self.get_filialen()
            for fil in all_fil:
                if str(fil.get("id")) == str(filiale_id):
                    filiale_name = fil.get("name") or "Filiale"
                    break

        payload = {
            "viewModel": {
                "fidKunde": student_uuid,
                "kunde": student_name,
                "fidfiliale": filiale_id,
                "filiale": filiale_name or "Filiale",
                "fidFahrlehrer": fahrlehrer_id,
                "fahrlehrer": fahrlehrer_name or "Fahrlehrer",
                "fidSystemtheoriegruppe": systemtheoriegruppe or "*",
                "kapitel": kapitel,
                "datum": _normalize_iso_datetime(datum),
                "von": _normalize_iso_datetime(von),
                "bis": _normalize_iso_datetime(bis),
                "minuten": int(minuten),
                "isErfassung": False,
            }
        }

        try:
            res = await self.request("POST", "v1/theoriestunden", json_data=payload)
        except FsmApiError as exc:
            # FSM lehnt Buchungen ab, deren Datum vor dem Anmeldedatum des Schülers
            # liegt (z.B. wenn der Schüler erst nach Kursbeginn in FSM angelegt
            # wurde). Selbe Selbstheilung wie bei record_zahlung: Anmeldedatum auf
            # den ersten Kurstag vorverlegen (falls bekannt, sonst auf das
            # Stundendatum selbst) und einmal erneut versuchen.
            if "Anmeldedatum" in str(exc):
                # Ziel: frühestes Datum, das die FSM-Regel sicher erfüllt -
                # das frühere von Kursbeginn und Stundendatum (eine Lektion kann
                # vor dem nominellen Kursbeginn liegen, z.B. vorgezogene Theorie).
                stunden_datum = str(datum)[:10]
                if kurs_start_datum and str(kurs_start_datum)[:10] < stunden_datum:
                    target_date_str = str(kurs_start_datum)[:10]
                else:
                    target_date_str = stunden_datum
                logger.warning(
                    "FSM verweigerte Theoriestunde für %s wegen Anmeldedatum, "
                    "versuche Anmeldedatum auf %s vorzuverlegen: %s",
                    student_uuid, target_date_str, exc,
                )
                updated = await self.update_schueler_anmeldedatum(student_uuid, target_date_str)
                if not updated:
                    raise
                res = await self.request("POST", "v1/theoriestunden", json_data=payload)
            else:
                raise

        # Caches invalidieren (Schüler-Theorie, Ausbildungsstand und Karteikarte)
        await cache.delete_prefix(f"schueler:theorie:{student_uuid}")
        await cache.delete_prefix(f"schueler:ausbildung:{student_uuid}")
        await cache.delete_prefix(f"schueler:kartei:{student_uuid}")
        await cache.delete_prefix(f"fsm:theorie:{student_uuid}")
        await cache.delete_prefix(f"fsm:ausbildung:{student_uuid}")
        await cache.delete_prefix(f"fsm:schueler:kartei:{student_uuid}")

        return res if isinstance(res, (dict, list)) else {"success": True, "result": res}

    async def get_tagesbelegung(
        self,
        datum: dt.date | dt.datetime | str,
        filiale_id: str | None = None,
        fresh: bool = False,
    ) -> dict[str, Any]:
        """Liefert die Tagesbelegung (Auslastung Gesamt & Praxis) für ein Datum und eine Filiale."""
        date_iso = str(datum)[:10]
        if not filiale_id:
            filialen = await self.get_filialen()
            if filialen:
                filiale_id = str(filialen[0].get("id"))

        cache_key = f"fsm:termine:tagesbelegung:{filiale_id}:{date_iso}"
        if not fresh:
            cached = await cache.get(cache_key)
            if cached is not None and isinstance(cached, dict):
                return cached

        res = await self.request("GET", f"v1/termine/tagesbelegung/{filiale_id}", params={"date": f"{date_iso}T00:00:00.000Z"})
        data: dict[str, Any] = res if isinstance(res, dict) else {}
        data["datum"] = date_iso
        data["filiale_id"] = filiale_id
        await cache.set(cache_key, data, ttl=settings.CACHE_TTL_SECONDS)
        return data


# Global FSM client singleton
fsm_client = FSMClient()
