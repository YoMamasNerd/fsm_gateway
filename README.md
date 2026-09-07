# FSM-Gateway 🚗⚡

Zentraler **FastAPI-Microservice** zur performanten und typisierten Anbindung der **Fahrschulmanager (FSM) REST-API** für das gesamte Fahrschul-Ökosystem:
* `schalti_termine` (Terminbuchung, Fahrlehrer, Kalender-Synchronisation, Blocker)
* `django_rechn` (Rechnungsstellung, unbezahlte Fahrstunden, Leistungskonto)
* `django_diacard` (Schülerkartei, Ausbildungsstatus, Klassen)
* `SumUp-Webhooks` (Automatisches Einbuchen von Kartenzahlungen)

---

## 🎯 Kernfunktionen
1. **Single Source of Truth**: Zentraler OAuth2 PKCE Login & Session-Pooling mit automatischem Re-Login bei `401 Unauthorized`.
2. **Smart In-Memory Caching**: 5-Minuten TTL-Cache für Fahrlehrer und statische Stammdaten.
3. **Pydantic v2 Typisierung**: Vollständige OpenAPI & Swagger-Dokumentation unter `http://localhost:8090/docs`.
4. **Intelligentes Chunking**: Automatische Zerlegung von Terminen/Blockern > 600 Minuten in Teilblöcke.
5. **Zero Downtime Hotfixing**: Bei API-Änderungen von FSM muss nur dieser Microservice angepasst werden.

---

## 🌐 Endpunkt-Übersicht

| Gateway-Route | Methode | Beschreibung |
|---|---|---|
| `GET /v1/auth/status` | `GET` | Prüft FSM Session, Token-Status & Gültigkeit |
| `POST /v1/auth/refresh` | `POST` | Erzwingt neuen Login-Handshake gegen FSM |
| `GET /v1/fahrlehrer` | `GET` | Liefert Fahrlehrer-Liste (5 Min. gecached) |
| `POST /v1/fahrlehrer/refresh-cache` | `POST` | Invalidiert Fahrlehrer-Cache und lädt neu |
| `GET /v1/kalender/{fahrlehrer_id}` | `GET` | Normalisierte Kalender-Events (Fahrstunden, Theorie, Blocker) |
| `POST /v1/termine` | `POST` | Erstellt Termin/Blocker in FSM (zerlegt > 600 Min.) |
| `PUT /v1/termine/{termin_id}` | `PUT` | Aktualisiert Termin in FSM |
| `DELETE /v1/termine/{termin_id}` | `DELETE` | Löscht Termin aus FSM |
| `GET /v1/kurse` | `GET` | Listet Kurs-Container aus FSM (Stammdaten) |
| `GET /v1/kurse/{kurs_id}` | `GET` | Liefert die Stammdaten eines einzelnen Kurses |
| `POST /v1/kurse` | `POST` | Legt einen Kurs-Container (z.B. Theoriekurs) in FSM an |
| `DELETE /v1/kurse/{kurs_id}` | `DELETE` | Löscht einen Kurs-Container aus FSM |
| `GET /v1/kurse/{kurs_id}/teilnehmer` | `GET` | Listet die in FSM eingetragenen Kursteilnehmer |
| `POST /v1/kurse/{kurs_id}/teilnehmer` | `POST` | Fügt einen oder mehrere Schüler zu einem Kurs hinzu |
| `GET /v1/kurse/{kurs_id}/theorietermine` | `GET` | Liefert den geplanten Tagesplan (Datum/Uhrzeit/Kapitel) eines Kurses |
| `POST /v1/kurse/{kurs_id}/theorietermine` | `POST` | Legt den Tagesplan (einen oder mehrere Termine) eines Kurses an |
| `PUT /v1/theorietermine/{termin_id}` | `PUT` | Aktualisiert einen einzelnen Theorietermin |
| `DELETE /v1/theorietermine/{termin_id}` | `DELETE` | Löscht einen einzelnen Theorietermin |
| `POST /v1/schueler/suche` | `POST` | Schülersuche mit Pagination & Statusfiltern |
| `GET /v1/schueler/{student_uuid}` | `GET` | Vollständige Schülerkartei, Kontaktdaten & Klassen |
| `GET /v1/schueler/{student_uuid}/fahrstunden` | `GET` | Fahrstunden-Historie & Bezahlstatus |
| `GET /v1/schueler/{student_uuid}/leistungen` | `GET` | Leistungskonto, Grundbetrag, Gebühren & Zahlungen |
| `POST /v1/schueler/{student_uuid}/zahlung` | `POST` | Bucht Zahlung in FSM ein (Kartenzahlung/SumUp/Bar) |
| `GET /v1/kontrolle/{fahrlehrer_id}` | `GET` | Verbuchte Leistungen eines Fahrlehrers für einen Tag (FSM „Kontrolle"-Ansicht) — Details siehe unten |
| `POST /v1/webhooks/sumup` | `POST` | SumUp Webhook zur automatischen Zahlungseinbuchung |
| `GET /health` | `GET` | System-Healthcheck & Cache-Status |

---

## 📋 Kontrolle-Endpoint (verbuchte Leistungen je Fahrlehrer/Tag)

**Route:** `GET /v1/kontrolle/{fahrlehrer_id}?datum=YYYY-MM-DD[&refresh=1]`

Liefert den **Leistungs-Layer** eines Fahrlehrers für einen konkreten Tag — also das, was in der
FSM-Web-App unter „Kontrolle" steht: alle **verbuchten Leistungen** (nicht Kalender-Termine!).
Beide Layer divergieren regelmäßig: Eine Fahrstunde kann im Kalender als `ist_blocker` stehen,
aber als Leistung gebucht sein — oder umgekehrt.

**Für die FSM-Tageslimit-Prüfung (600 Minuten) ist dieser Endpoint die korrekte Datenbasis:**
FSM prüft bei Buchungen `arbeitszeit.praxis + arbeitszeit.sonstiges + neue Buchung` gegen 600.

### Parameter

| Param | Pflicht | Beschreibung |
|---|---|---|
| `datum` | ✅ | `YYYY-MM-DD` (auch `YYYY-MM-DDTHH:MM:SS` möglich) |
| `refresh` | ❌ | `refresh=1` umgeht den Cache (60s TTL, `KONTROLLE_CACHE_TTL_SECONDS`) |

### Response

```json
{
  "fahrlehrer_id": "11111111-1111-4111-8111-111111111101",
  "datum": "2026-07-30",
  "leistungen": [ { "id": "…", "leistungsart": "ST", "minuten": 45.0, "schueler_name": "…", "datum": "2026-07-30T04:45:00" } ],
  "count": 40,
  "minuten_praktisch": 365.0,
  "minuten_sonstige": 540.0,
  "minuten_total": 905.0,
  "arbeitszeit": { "lehrer": "Beispiel Alex", "praxis": 275.0, "sonstiges": 270.0, "total": 0.0 },
  "cache_hit": false
}
```

- `minuten_*` = Summen über die verbuchten Leistungen (Leistungs-Layer)
- `arbeitszeit` = FSMs eigene Tagesauswertung (`/v1/lehrer/arbeitszeit/{id}`) — **identische Basis
  wie die 600-Min-Prüfung bei Buchungen**; kann bei API-Ausfall `null` sein (Kontrolle liefert dann trotzdem)

### Wichtig für Agenten

- **Cache:** 60s TTL mit `X-Cache-Hit`-Header. Nach frischen Buchungen ggf. `refresh=1` mitsenden.
- **FSM-Host:** Die Kontrolle-Routen existieren **nur auf dem Portal-Host** `mapi.fahrschulmanager.de`
  (`FSM_MAPI_URL`), nicht auf `api.fahrschulmanager.de` — das regelt der Gateway intern.
- **Zeitraum:** Der Endpoint ist tageweise. Für einen Zeitraum den Endpoint pro Tag aufrufen
  (Cache macht wiederholte Abfragen billig).
- **Typischer Anwendungsfall:** Tageslimit-Check vor Theorie-Buchung
  (`minuten_total + neue Theorie-Minuten > 600` ⇒ FSM wird die Buchung ablehnen).

---

## 🚀 Schnellstart & Lokale Ausführung

### 1. Umgebungsvariablen konfigurieren
Kopiere `.env.example` nach `.env` und trage die FSM-Zugangsdaten ein:
```bash
cp .env.example .env
```

### 2. Virtuelle Umgebung & Abhängigkeiten
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Server starten
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8090 --reload
```
Swagger Doku ist erreichbar unter: [http://localhost:8090/docs](http://localhost:8090/docs)

### 4. Tests ausführen
```bash
pytest -v
```

---

## 🐳 Docker Deployment

### Docker Compose
```bash
docker compose up -d --build
```
Der Container lauscht auf Port `8090` und verfügt über einen integrierten Healthcheck.
