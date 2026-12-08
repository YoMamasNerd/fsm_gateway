# FSM-Gateway 🚗⚡

Zentraler **FastAPI-Microservice** (Python ≥ 3.12) zur performanten, typisierten und ausfallsicheren Anbindung der **Fahrschulmanager (FSM) REST-API** für das gesamte Fahrschul-Ökosystem:

* `schalti_termine` (Terminbuchung, Fahrlehrer, Kalender-Synchronisation, Blocker, Tagesbelegung)
* `schalti_theorie` (Kurse, Kursteilnehmer, Theorietermine, Theoriebuchungen)
* `django_rechn` (Rechnungsstellung, Fahrstunden, Leistungskonto, Preislisten, Kassenbuch)
* `django_diacard` (Schülerkartei, Ausbildungsstand, digitale Karteikarte, Klassen)
* `schalti_sumup` / SumUp-Webhooks (idempotentes Einbuchen von Kartenzahlungen)

---

## 🎯 Kernfunktionen & Architektur

1. **Zentrale Auth & Upstream-Resilienz**:
   * OAuth2 PKCE Login gegen `login.fahren-lernen.de` mit proaktivem Token-Refresh (`FSM_TOKEN_MAX_AGE_SECONDS`, Standard: 11,5 Stunden) und automatischem Re-Login bei `401`/`403` bzw. Login-Redirect.
   * Browser-`User-Agent` auf allen FSM-Anfragen (Azure Front Door WAF) sowie **Per-Host Circuit Breaker** bei WAF- oder App-Version-Blocks (`503 Service Unavailable` inkl. `Retry-After` und `azure_ref`).
2. **Persistenter Valkey-Cache & SWR**:
   * Primär **Valkey 9** (`VALKEY_URL`) mit automatischem In-Memory-LRU-Fallback (`AsyncTTLCache`).
   * Ressourcenspezifische TTLs (60 s für Kontrolle/Leistungen bis 24 h für Stammdaten) sowie **Stale-While-Revalidate (SWR)** für Kalenderabfragen (`CALENDAR_SWR_MAX_AGE_SECONDS`).
   * Transparenter Cache-Status über Response-Header `X-Cache-Hit: 1|0` und Bypass via `?refresh=1` oder `X-Refresh-Cache: 1`.
3. **Durable Outbox / Write-Queue**:
   * Persistente SQLite-Queue (`data/outbox.db`, WAL-Modus) mit Hintergrund-Retry-Worker, exponentiellem Backoff, Dead-Letter-Handling und Idempotenz (`Idempotency-Key`, `X-Outbox-Mode`).
   * Schützt Schreiboperationen (Termine `POST`/`PUT`/`DELETE`, Zahlungen, SumUp-Webhook, Theoriestunden) gegen temporäre FSM-Ausfälle oder WAF-Blocks.
4. **Sicherheit & Netzwerk-Isolation**:
   * Alle API-Routen, `/docs`, `/redoc`, `/openapi.json` und `/metrics` sind strikt auf private Netze beschränkt (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8`; hinter einem privaten Reverse-Proxy anhand der letzten IP in `X-Forwarded-For`).
   * Zusätzlich optionaler `GATEWAY_API_KEY` (`X-API-Key` oder `Authorization: Bearer`).
5. **Monitoring-Dashboard & Observability**:
   * Web-UI unter `/dashboard` und `/dashboard/errors` (Alias: `/dashboard/fehler`) mit Live-Traffic, Cache-/Valkey-Metriken, Circuit-Breaker-Reset, Outbox-Verwaltung und Fehlerprotokollen.
   * Fail-closed abgesichert über **VoidAuth OIDC SSO** und/oder `DASHBOARD_PASSWORD` (Session-Cookie / HTTP Basic Auth).
   * Persistente SQLite-Request-/Fehlermetriken (`data/metrics.db`) und Prometheus-Endpoint `/metrics`.
6. **Smart-Features & FSM-Routing**:
   * Automatisches Termin-/Blocker-Chunking bei Dauern > 600 Minuten.
   * Parallele Schülersuche mit Mehrwort-Splits und Umlaut-Fallbacks (`ä`/`ae`, `ö`/`oe`, `ü`/`ue`, `ß`/`ss`).
   * Pydantic-v2-Typisierung (`http://localhost:8090/docs`) und transparentes internes Routing über den Portal-BFF (`portal.fahrschulmanager.de/bff/api`).

---

## 🌐 Endpunkt-Übersicht

> **Hinweis:** Alle `/v1/...`-Routen sind aus Kompatibilitätsgründen zusätzlich auch ohne `/v1`-Präfix erreichbar (z. B. `/fahrlehrer` → `/v1/fahrlehrer`).

### System & Authentifizierung

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/health` | System-Healthcheck (Cache-Backend, Token-Alter, Circuit Breaker, Outbox-Stats) |
| `GET` | `/metrics` | Prometheus-Metriken (nur privates Netz) |
| `GET` | `/v1/auth/status` | Prüft FSM-Session, Token-Status & Gültigkeit |
| `POST` | `/v1/auth/refresh` | Erzwingt neuen Auto-Login-Handshake gegen FSM |
| `POST` | `/v1/auth/login` | Manueller FSM-Login mit optionalen Zugangsdaten |

### Fahrlehrer & Cache

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/v1/fahrlehrer` | Liefert aktive/alle Fahrlehrer (Standard-TTL: 12 h) |
| `POST` | `/v1/fahrlehrer/refresh-cache` | Invalidiert Fahrlehrer-Cache und lädt Liste neu |
| `POST` | `/v1/fahrlehrer/cache/clear` | Leert den gesamten Gateway-Cache |

### Kalender, Termine & Kontrolle

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/v1/kalender/{fahrlehrer_id}` | Normalisierte Kalender-Events inkl. SWR-Caching (Fahrstunden, Theorie, Blocker) |
| `POST` | `/v1/termine` | Erstellt Termin/Blocker in FSM (zerlegt > 600 Min., Outbox-fähig) |
| `PUT` | `/v1/termine/{termin_id}` | Aktualisiert Termin in FSM (Outbox-fähig) |
| `DELETE` | `/v1/termine/{termin_id}` | Löscht Termin aus FSM (Outbox-fähig) |
| `GET` | `/v1/termine/tagesbelegung` | Tagesbelegung / Auslastung (gesamt & Praxis) je Datum und optionaler Filiale |
| `GET` | `/v1/kontrolle/{fahrlehrer_id}` | Verbuchte Leistungen eines Fahrlehrers pro Tag (FSM „Kontrolle“-Ansicht) — Details s. u. |

### Kurse & Theorietermine

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/v1/kurse` | Listet Kurs-Container aus FSM |
| `GET` | `/v1/kurse/{kurs_id}` | Liefert Stammdaten eines einzelnen Kurses |
| `POST` | `/v1/kurse` | Legt einen Kurs-Container (z. B. Theoriekurs) in FSM an |
| `DELETE` | `/v1/kurse/{kurs_id}` | Löscht einen Kurs-Container aus FSM |
| `GET` | `/v1/kurse/{kurs_id}/teilnehmer` | Listet die eingetragenen Kursteilnehmer |
| `POST` | `/v1/kurse/{kurs_id}/teilnehmer` | Fügt einen oder mehrere Schüler (unter Erhalt bestehender Teilnehmer) hinzu |
| `GET` | `/v1/kurse/{kurs_id}/theorietermine` | Liefert den geplanten Tagesplan eines Kurses |
| `POST` | `/v1/kurse/{kurs_id}/theorietermine` | Legt den Tagesplan (einen oder mehrere Theorietermine) an |
| `PUT` | `/v1/theorietermine/{termin_id}` | Aktualisiert einen einzelnen Theorietermin |
| `DELETE` | `/v1/theorietermine/{termin_id}` | Löscht einen einzelnen Theorietermin |

### Schüler, Ausbildung & Theorie

| Methode | Pfad | Beschreibung |
|---|---|---|
| `POST` | `/v1/schueler/suche` | Schülersuche mit Pagination, Statusfiltern, Mehrwort- & Umlaut-Varianten |
| `GET` | `/v1/schueler/suche` | Schülersuche per Query-Parametern |
| `GET` | `/v1/schueler/{student_uuid}` | Vollständige Schülerkartei, Kontaktdaten & Klassen |
| `GET` | `/v1/schueler/{student_uuid}/ausbildung` | Ausbildungsstand & Sonderfahrten-Zähler |
| `GET` | `/v1/schueler/{student_uuid}/kartei` | Digitale Karteikarte des Schülers |
| `GET` | `/v1/schueler/{student_uuid}/theorie` | Besuchte Theoriestunden des Schülers |
| `GET` | `/v1/schueler/{student_uuid}/theorie/vorlage` | Vorlage zur Theorieunterricht-Erfassung |
| `POST` | `/v1/schueler/{student_uuid}/theorie` | Theorieunterricht für Schüler buchen (Outbox-fähig) |
| `GET` | `/v1/schueler/{student_uuid}/preise` | Individuelle Schüler-Preisliste (Read-Only) |
| `PUT` | `/v1/schueler/{student_uuid}/klasse` | Führerscheinklasse aktualisieren (z. B. Upgrade auf B197) |
| `PUT` | `/v1/schueler/{student_uuid}/fahrlehrer` | Zugewiesene Fahrlehrer (1 & 2) aktualisieren |

### Finanzen, Preislisten, Kassenbuch & Webhooks

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/v1/schueler/{student_uuid}/fahrstunden` | Fahrstunden-Historie & Bezahlstatus |
| `GET` | `/v1/schueler/{student_uuid}/leistungen` | Leistungskonto, Grundbetrag, Gebühren & Zahlungen |
| `POST` | `/v1/schueler/{student_uuid}/zahlung` | Bucht Zahlung in FSM ein (Outbox-fähig) |
| `GET` | `/v1/preislisten` | Alle Preislisten abrufen (Read-Only) |
| `GET` | `/v1/preislisten/{preisliste_id}/positionen` | Positionen einer Preisliste abrufen (Read-Only) |
| `GET` | `/v1/preislisten/schueler/{student_uuid}` | Individuelle Schülerpreisliste abrufen (Read-Only) |
| `GET` | `/v1/kassenbuecher` | Kassenbücher abrufen |
| `GET` | `/v1/kassenbuecher/{kassenbuch_id}/buchungen` | Buchungen eines Kassenbuchs abrufen |
| `POST` | `/v1/webhooks/sumup` | SumUp-Webhook zur idempotenten Zahlungseinbuchung (Outbox-fähig) |

### Stammdaten, Fuhrpark & Statistiken

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/v1/stammdaten/filialen` | Filialen / Standorte abrufen |
| `GET` | `/v1/stammdaten/klassen` | Führerscheinklassen abrufen |
| `GET` | `/v1/stammdaten/leistungsarten` | Leistungsarten-Katalog abrufen |
| `GET` | `/v1/stammdaten/theoriekapitel` | Theoriekapitel / Themenkatalog abrufen |
| `GET` | `/v1/stammdaten/treffpunkte` | Treffpunkte für Fahrstunden abrufen |
| `GET` | `/v1/fuhrpark` | Fuhrpark / Fahrzeuge abrufen |
| `GET` | `/v1/statistiken/pruefungen/lehrer` | Prüfungsstatistiken nach Fahrlehrern |
| `GET` | `/v1/statistiken/pruefungen/klassen` | Prüfungsstatistiken nach Führerscheinklassen |

### Outbox-Queue & Fehlerprotokolle

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/v1/outbox` | Outbox-Queue Jobs & Statistiken (`?status=pending\|processing\|completed\|dead_letter`) |
| `GET` | `/v1/outbox/{job_id}` | Einzelnen Outbox-Job abrufen |
| `POST` | `/v1/outbox/process` | Fällige Outbox-Jobs sofort verarbeiten |
| `POST` | `/v1/outbox/retry-dead-letter` | Alle Dead-Letter-Jobs erneut einreihen |
| `POST` | `/v1/outbox/{job_id}/retry` | Bestimmten Outbox-Job erneut versuchen |
| `DELETE` | `/v1/outbox/{job_id}` | Outbox-Job löschen |
| `GET` | `/v1/errors` | Fehlerprotokoll mit Begründungen (Alias: `/v1/fehler`) |
| `GET` | `/v1/errors/last` | Letzter Fehler mit Begründung (Aliase: `/v1/fehler/last`, `/v1/fehler/letzter`) |
| `DELETE` | `/v1/errors` | Fehlerprotokoll zurücksetzen (Alias: `/v1/fehler`) |

### Dashboard & OpenAPI-Dokumentation

| Methode | Pfad | Beschreibung |
|---|---|---|
| `GET` | `/dashboard` | Monitoring-Dashboard (`/` leitet per `302` hierher um) |
| `GET` | `/dashboard/errors` | Fehlerprotokoll-Ansicht im Dashboard (Alias: `/dashboard/fehler`) |
| `GET` | `/docs` | Swagger UI (nur aus privatem Netz) |
| `GET` | `/redoc` | ReDoc UI (nur aus privatem Netz) |
| `GET` | `/openapi.json` | OpenAPI-Schema (nur aus privatem Netz) |

---

## 🧾 Wichtige HTTP-Header

| Header | Richtung | Bedeutung |
|---|---|---|
| `X-API-Key` / `Authorization: Bearer <key>` | Request | Authentifizierung gegen den Gateway-Key (`GATEWAY_API_KEY`, falls gesetzt) |
| `X-Refresh-Cache: 1` | Request | Erzwingt Live-Abruf von FSM und überspringt den Cache (alternativ `?refresh=1`) |
| `X-Cache-Hit` | Response | `1` bei Cache-Treffer, `0` bei frischem FSM-Abruf |
| `X-Outbox-Mode` | Request | Steuert Outbox-Verhalten bei Schreiboperationen: `fallback` (Standard: synchron, bei transientem Fehler in Queue), `async` / `queue` / `enqueue` (sofort einreihen), `sync` / `off` (kein Queue-Fallback) |
| `Idempotency-Key` | Request | Verhindert doppelte Outbox-Jobs bei Wiederholungen |

---

## 📋 Kontrolle-Endpoint (verbuchte Leistungen je Fahrlehrer/Tag)

**Route:** `GET /v1/kontrolle/{fahrlehrer_id}?datum=YYYY-MM-DD[&refresh=1]`

Liefert den **Leistungs-Layer** eines Fahrlehrers für einen konkreten Tag — also das, was in der FSM-Web-App unter „Kontrolle“ steht: alle **verbuchten Leistungen** (nicht Kalender-Termine). Beide Layer können divergieren: Eine Fahrstunde kann im Kalender als `ist_blocker` stehen, aber als Leistung gebucht sein — oder umgekehrt.

**Für die FSM-Tageslimit-Prüfung (600 Minuten) ist dieser Endpoint die korrekte Datenbasis:**
FSM prüft bei Buchungen `arbeitszeit.praxis + arbeitszeit.sonstiges + neue Buchung` gegen 600.

### Parameter

| Param | Pflicht | Beschreibung |
|---|---|---|
| `datum` | ✅ | `YYYY-MM-DD` (auch `YYYY-MM-DDTHH:MM:SS` möglich) |
| `refresh` | ❌ | `refresh=1` (oder Header `X-Refresh-Cache: 1`) umgeht den Cache (60 s TTL, `KONTROLLE_CACHE_TTL_SECONDS`) |

### Response

```json
{
  "fahrlehrer_id": "11111111-1111-4111-8111-111111111101",
  "datum": "2026-07-30",
  "leistungen": [
    {
      "id": "…",
      "leistungsart": "ST",
      "minuten": 45.0,
      "displayname": "…",
      "datum": "2026-07-30T04:45:00"
    }
  ],
  "count": 40,
  "minuten_praktisch": 365.0,
  "minuten_sonstige": 540.0,
  "minuten_total": 905.0,
  "arbeitszeit": {
    "lehrer": "Beispiel Alex",
    "praxis": 275.0,
    "sonstiges": 270.0,
    "total": 0.0
  }
}
```

- `minuten_*` = Summen über die verbuchten Leistungen (Leistungs-Layer)
- `arbeitszeit` = FSMs eigene Tagesauswertung (`/v1/lehrer/arbeitszeit/{id}`) — **identische Basis wie die 600-Min-Prüfung bei Buchungen**; kann bei API-Ausfall `null` sein (Kontrolle liefert dann trotzdem)

### Wichtig für Agenten

- **Cache:** 60 s TTL mit `X-Cache-Hit`-Header (`1` oder `0`). Nach frischen Buchungen ggf. `refresh=1` mitsenden.
- **FSM-Host:** Die Kontrolle-Routen laufen wie alle übrigen Endpunkte über den **Portal-BFF** (`portal.fahrschulmanager.de/bff/api`) über `v2/leistungen/kontrolle/{datum}/{datum}`, `v2/theoriestunden/kontrolle/{datum}/{datum}` und `v1/lehrer/arbeitszeit/{id}` (clientseitig nach `fidFahrlehrer` gefiltert). `mapi.fahrschulmanager.de` (`FSM_MAPI_URL`) wird nicht mehr aufgerufen.
- **Zeitraum:** Der Endpoint ist tageweise. Für einen Zeitraum den Endpoint pro Tag aufrufen (Cache macht wiederholte Abfragen billig).
- **Typischer Anwendungsfall:** Tageslimit-Check vor Theorie-Buchung (`minuten_total + neue Theorie-Minuten > 600` ⇒ FSM wird die Buchung ablehnen).

---

## ⚙️ Konfiguration (Umgebungsvariablen)

Alle Einstellungen werden über `.env` bzw. Umgebungsvariablen geladen ([`app/core/config.py`](app/core/config.py)):

| Bereich | Wichtige Variablen (Auswahl & Defaults) |
|---|---|
| **FSM Auth & Hosts** | `FSM_EMAIL`, `FSM_PASSWORD`, `FSM_BASE_URL` (`https://api.fahrschulmanager.de`), `FSM_MAPI_URL` (`https://mapi.fahrschulmanager.de`), `FSM_AUTH_URL` (`https://login.fahren-lernen.de`), `FSM_PORTAL_URL` (`https://portal.fahrschulmanager.de`), `FSM_BFF_URL`, `FSM_AUTH_TOKEN`, `FSM_API_KEY`, `FSM_TOKEN_MAX_AGE_SECONDS` (`41400`) |
| **Gateway & Sicherheit** | `GATEWAY_HOST` (`0.0.0.0`), `GATEWAY_PORT` (`8090`), `GATEWAY_API_KEY`, `HTTP_TIMEOUT` (`20.0`), `LOG_LEVEL` (`INFO`), `TIMEZONE` (`Europe/Berlin`) |
| **Valkey & Cache-TTLs** | `VALKEY_URL` (z. B. `redis://fsm-valkey:6379/0`), `CACHE_TTL_SECONDS` (`300`), `CALENDAR_CACHE_TTL_SECONDS` (`600`), `CALENDAR_SWR_MAX_AGE_SECONDS` (`86400`), `FAHRLEHRER_CACHE_TTL_SECONDS` (`43200`), `SCHUELER_CACHE_TTL_SECONDS` (`21600`), `KONTROLLE_CACHE_TTL_SECONDS` (`60`), `STAMMDATEN_CACHE_TTL_SECONDS` (`86400`) |
| **Circuit Breaker** | `FSM_CIRCUIT_BREAKER_INITIAL_SECONDS` (`60`), `FSM_CIRCUIT_BREAKER_MAX_SECONDS` (`900`) |
| **Outbox-Queue** | `OUTBOX_ENABLED` (`true`), `OUTBOX_DB_PATH` (`data/outbox.db`), `OUTBOX_POLL_INTERVAL_SECONDS` (`15.0`), `OUTBOX_MAX_ATTEMPTS` (`10`), `OUTBOX_INITIAL_BACKOFF_SECONDS` (`30`), `OUTBOX_MAX_BACKOFF_SECONDS` (`1800`), `OUTBOX_RETENTION_DAYS` (`30`) |
| **Dashboard & Metriken** | `DASHBOARD_PASSWORD`, `VOIDAUTH_CLIENT_ID`, `VOIDAUTH_CLIENT_SECRET`, `VOIDAUTH_ISSUER_URL` (z. B. `https://auth.example.com/oidc`), `VOIDAUTH_REDIRECT_URI`, `METRICS_DB_PATH` (`data/metrics.db`), `METRICS_RETENTION_DAYS` (`60`) |

---

## 🚀 Schnellstart & Lokale Entwicklung

### 1. Umgebungsvariablen konfigurieren
```bash
cp .env.example .env
```

### 2. Abhängigkeiten installieren (mit `uv` oder `pip`)
```bash
uv sync --extra dev
# alternativ mit venv + pip:
# python3 -m venv .venv && source .venv/bin/activate && pip install -e ".[dev]"
```

### 3. Server starten
```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8090 --reload
```
Swagger-UI ist (aus dem lokalen/privaten Netz) erreichbar unter [http://localhost:8090/docs](http://localhost:8090/docs), das Monitoring-Dashboard unter [http://localhost:8090/dashboard](http://localhost:8090/dashboard).

### 4. Linting & Tests ausführen
```bash
uv run ruff check .
uv run pytest -v
```

---

## 🐳 Docker Deployment

Die [`docker-compose.yml`](docker-compose.yml) startet einen Zwei-Container-Stack:
* **`fsm-valkey`** (`valkey/valkey:9-alpine`, persistent über Volume `fsm_valkey_data`)
* **`fsm-gateway`** (Port `127.0.0.1:8090:8090`, persistentes Volume `./data:/app/data` für `metrics.db` & `outbox.db`, externes Docker-Netzwerk `fsm-network`, integrierter Healthcheck)

```bash
docker compose up -d --build
```

---

## 📄 Lizenz & Haftungsausschluss

Dieses Projekt steht unter der [MIT-Lizenz](LICENSE).

* **Inoffizielles Integrationsprojekt**: `fsm_gateway` steht in keiner Verbindung zum Hersteller von *Fahrschulmanager* und wird von diesem weder unterstützt noch zertifiziert. Alle genannten Marken- und Produktnamen gehören den jeweiligen Rechteinhabern.
* **Eigenverantwortliche Nutzung**: Die Nutzung erfolgt auf eigene Verantwortung mit eigenen gültigen FSM-Zugangsdaten und unter Beachtung der jeweils geltenden Nutzungsbedingungen von Fahrschulmanager. Für Änderungen an der Upstream-API oder daraus resultierende Inkompatibilitäten wird keine Gewähr übernommen.

