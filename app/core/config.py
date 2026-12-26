"""Application configuration via pydantic-settings."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central configuration for FSM-Gateway."""

    # FSM Credentials & Endpoints
    FSM_EMAIL: str = Field(default="", description="FSM Login E-Mail")
    FSM_PASSWORD: str = Field(default="", description="FSM Login Password")
    FSM_BASE_URL: str = Field(
        default="https://api.fahrschulmanager.de",
        description="FSM Base API URL (without trailing slash)",
    )
    FSM_MAPI_URL: str = Field(
        default="https://mapi.fahrschulmanager.de",
        description="Legacy/deprecated FSM Mobile API host (all active routes use the Portal-BFF)",
    )
    FSM_AUTH_URL: str = Field(
        default="https://login.fahren-lernen.de",
        description="FSM SSO / Identity Provider URL",
    )
    FSM_PORTAL_URL: str = Field(
        default="https://portal.fahrschulmanager.de",
        description="FSM Web Portal URL",
    )
    FSM_BFF_URL: str = Field(
        default="",
        description="BFF-Proxy für API-Aufrufe (Default: {FSM_PORTAL_URL}/bff/api). "
        "Tests setzen ihn auf api.fahrschulmanager.de, damit Mocks greifen.",
    )
    FSM_API_KEY: str = Field(
        default="",
        description="FSM Portal X-FSM-ApiKey header value (falls gesetzt, wird er als Bootstrap/Fallback genutzt; zur Laufzeit wird der Key normalerweise aus der FSM-Session via set_api_key() bezogen)",
    )
    FSM_AUTH_TOKEN: str = Field(
        default="",
        description="Optional static or pre-seeded Auth Bearer Token",
    )
    FSM_TOKEN_MAX_AGE_SECONDS: int = Field(
        default=41400,
        description="Proactive re-login threshold for tokes older than this (default: 11.5h, 30 min before the 12h cache TTL)",
    )
    FSM_CIRCUIT_BREAKER_INITIAL_SECONDS: int = Field(
        default=60,
        description="Initial backoff in seconds when upstream WAF / client block is detected",
    )
    FSM_CIRCUIT_BREAKER_MAX_SECONDS: int = Field(
        default=900,
        description="Maximum backoff in seconds for exponential circuit breaker on repeated upstream blocks",
    )
    FSM_DEFAULT_LEISTUNGSART_ID: str = Field(
        default="4330ec51-91b9-45f1-a3fb-88179db000ce",
        description="Standard Leistungsart-UUID for calendar blocks",
    )
    FSM_DEFAULT_FILIALE_ID: str = Field(
        default="1a8f1403-93ca-4127-962b-ab7c4c917154",
        description="Standard Filialen-UUID für neu angelegte Kurse",
    )

    # Gateway Server Settings
    GATEWAY_HOST: str = Field(default="0.0.0.0", description="Host to bind server")
    GATEWAY_PORT: int = Field(default=8090, description="Port to bind server")
    GATEWAY_API_KEY: str = Field(
        default="",
        description="Optional secret key to require for inbound requests to this Gateway",
    )
    VALKEY_URL: str = Field(
        default="",
        description="Optional Valkey / Redis connection URL (e.g. redis://fsm-valkey:6379/0). If empty or unreachable, falls back to memory cache.",
    )
    CACHE_TTL_SECONDS: int = Field(
        default=300,
        description="Default TTL in seconds for general cached entities",
    )
    CALENDAR_CACHE_TTL_SECONDS: int = Field(
        default=600,
        description="Optimistic TTL in seconds for instructor calendar responses (default: 10 minutes / 600s)",
    )
    CALENDAR_SWR_MAX_AGE_SECONDS: int = Field(
        default=86400,
        description="Maximum stale window in seconds for Stale-While-Revalidate background refresh (default: 24 hours)",
    )
    FAHRLEHRER_CACHE_TTL_SECONDS: int = Field(
        default=43200,
        description="TTL in seconds for instructor list cache (default: 12 hours / 43200s)",
    )
    SCHUELER_CACHE_TTL_SECONDS: int = Field(
        default=21600,
        description="TTL in seconds for student details/profile cache (default: 6 hours / 21600s)",
    )
    SCHUELER_SUCHE_CACHE_TTL_SECONDS: int = Field(
        default=300,
        description="TTL in seconds for student search cache (default: 5 minutes / 300s)",
    )
    FAHRSTUNDEN_CACHE_TTL_SECONDS: int = Field(
        default=300,
        description="TTL in seconds for student driving lessons history cache (default: 5 minutes / 300s)",
    )
    LEISTUNGEN_CACHE_TTL_SECONDS: int = Field(
        default=60,
        description="TTL in seconds for student services/balance cache (default: 1 minute / 60s)",
    )
    AUSBILDUNG_CACHE_TTL_SECONDS: int = Field(
        default=3600,
        description="TTL in seconds for student training status/classes cache (default: 1 hour / 3600s)",
    )
    THEORIE_CACHE_TTL_SECONDS: int = Field(
        default=3600,
        description="TTL in seconds for theory lessons/chapters cache (default: 1 hour / 3600s)",
    )
    FUHRPARK_CACHE_TTL_SECONDS: int = Field(
        default=43200,
        description="TTL in seconds for fleet/vehicles cache (default: 12 hours / 43200s)",
    )
    STAMMDATEN_CACHE_TTL_SECONDS: int = Field(
        default=86400,
        description="TTL in seconds for branches/classes/services master data (default: 24 hours / 86400s)",
    )
    STATISTIKEN_CACHE_TTL_SECONDS: int = Field(
        default=1800,
        description="TTL in seconds for exam performance statistics cache (default: 30 minutes / 1800s)",
    )
    KASSENBUCH_CACHE_TTL_SECONDS: int = Field(
        default=300,
        description="TTL in seconds for cashbook data cache (default: 5 minutes / 300s)",
    )
    KONTROLLE_CACHE_TTL_SECONDS: int = Field(
        default=60,
        description="TTL in seconds for instructor daily services (Kontrolle) cache (default: 1 minute / 60s)",
    )
    HTTP_TIMEOUT: float = Field(
        default=20.0,
        description="Timeout for external HTTP requests in seconds",
    )
    LOG_LEVEL: str = Field(default="INFO", description="Log level")
    ENVIRONMENT: str = Field(default="production", description="Environment name")
    TIMEZONE: str = Field(
        default="Europe/Berlin",
        description="Application timezone for formatting dates and metrics",
    )

    # Metrics & Dashboard Settings
    DASHBOARD_PASSWORD: str = Field(
        default="",
        description="Optional fallback password to protect /dashboard alongside or instead of VoidAuth SSO",
    )
    DASHBOARD_SESSION_SECRET: str = Field(
        default="",
        description="HMAC secret for signing dashboard session cookies (auto-generated per process if empty)",
    )
    CORS_ALLOWED_ORIGINS: str = Field(
        default="",
        description="Comma-separated list of allowed CORS origins (disabled when empty)",
    )
    SUMUP_WEBHOOK_SECRET: str = Field(
        default="",
        description="Optional HMAC-SHA256 shared secret for verifying SumUp webhook signatures",
    )
    METRICS_DB_PATH: str = Field(
        default="data/metrics.db",
        description="Path to SQLite metrics database file",
    )
    METRICS_RETENTION_DAYS: int = Field(
        default=60,
        description="Number of days to retain detailed request metrics in SQLite",
    )

    # Durable Outbox / Write-Queue Settings
    OUTBOX_ENABLED: bool = Field(
        default=True,
        description="Enable durable SQLite outbox fallback queue for FSM write operations",
    )
    OUTBOX_DB_PATH: str = Field(
        default="data/outbox.db",
        description="Path to SQLite outbox database file",
    )
    OUTBOX_POLL_INTERVAL_SECONDS: float = Field(
        default=15.0,
        description="Interval in seconds between background outbox worker polls",
    )
    OUTBOX_MAX_ATTEMPTS: int = Field(
        default=10,
        description="Maximum delivery attempts before moving a job to dead_letter",
    )
    OUTBOX_INITIAL_BACKOFF_SECONDS: int = Field(
        default=30,
        description="Initial retry backoff in seconds after a failed write",
    )
    OUTBOX_MAX_BACKOFF_SECONDS: int = Field(
        default=1800,
        description="Maximum exponential retry backoff in seconds (default: 30 min)",
    )
    OUTBOX_RETENTION_DAYS: int = Field(
        default=30,
        description="Number of days to retain completed outbox jobs before cleanup",
    )

    # VoidAuth SSO for Dashboard
    VOIDAUTH_CLIENT_ID: str = Field(default="", description="VoidAuth OIDC Client ID")
    VOIDAUTH_CLIENT_SECRET: str = Field(default="", description="VoidAuth OIDC Client Secret")
    VOIDAUTH_ISSUER_URL: str = Field(
        default="",
        description="VoidAuth OIDC Issuer URL (e.g. https://auth.example.com/oidc)",
    )
    VOIDAUTH_REDIRECT_URI: str = Field(
        default="",
        description="Custom Redirect URI override (optional)",
    )
    VOIDAUTH_ADMIN_GROUPS: str = Field(
        default="buero,admin,office,leitung",
        description="Comma-separated VoidAuth groups allowed to access the dashboard (fail-closed if non-empty)",
    )

    @property
    def allowed_admin_groups(self) -> set[str]:
        return {g.strip().lower() for g in self.VOIDAUTH_ADMIN_GROUPS.split(",") if g.strip()}

    @property
    def cors_allowed_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ALLOWED_ORIGINS.split(",") if o.strip()]

    @property
    def VOIDAUTH_ENABLED(self) -> bool:
        return bool(self.VOIDAUTH_CLIENT_ID and self.VOIDAUTH_CLIENT_SECRET and self.VOIDAUTH_ISSUER_URL)

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
