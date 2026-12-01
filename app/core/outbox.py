"""Durable SQLite-backed Outbox / Write-Queue with exponential backoff & Dead-Letter handling."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.core.cache import cache
from app.core.client import (
    FsmApiError,
    FsmAuthError,
    FsmConfigError,
    FsmException,
    FsmUpstreamBlockedError,
    fsm_client,
)
from app.core.config import settings

logger = logging.getLogger("fsm_gateway.outbox")

OutboxHandler = Callable[[dict[str, Any]], Awaitable[Any]]

STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_COMPLETED = "completed"
STATUS_DEAD_LETTER = "dead_letter"
VALID_STATUSES = {STATUS_PENDING, STATUS_PROCESSING, STATUS_COMPLETED, STATUS_DEAD_LETTER}


def is_transient_fsm_error(exc: Exception) -> bool:
    """Returns True if an FSM error is transient and safe to retry via the outbox queue."""
    if isinstance(exc, FsmConfigError):
        return False
    if isinstance(exc, FsmUpstreamBlockedError):
        return True
    if isinstance(exc, FsmApiError):
        return exc.status_code == 429 or exc.status_code >= 500
    if isinstance(exc, FsmAuthError):
        return True
    if isinstance(exc, FsmException):
        return True
    return False


def resolve_outbox_mode(header_value: str | None) -> str:
    """Resolves X-Outbox-Mode header into 'sync', 'async', or 'fallback'."""
    if not settings.OUTBOX_ENABLED:
        return "sync"
    raw = (header_value or "").strip().lower()
    if raw in ("sync", "off", "false", "0"):
        return "sync"
    if raw in ("async", "queue", "enqueue"):
        return "async"
    return "fallback"


async def _invalidate_student_caches(student_uuid: str) -> None:
    clean_uuid = student_uuid.strip()
    await cache.delete_prefix(f"schueler:leistungen:{clean_uuid}")
    await cache.delete_prefix(f"schueler:details:{clean_uuid}")
    await cache.delete_prefix(f"schueler:fahrstunden:{clean_uuid}")
    await cache.delete_prefix(f"fsm:schueler:{clean_uuid}")
    await cache.delete_prefix(f"fsm:leistungen:{clean_uuid}")
    await cache.delete_prefix(f"fsm:fahrstunden:{clean_uuid}")


async def _handle_create_zahlung(payload: dict[str, Any]) -> dict[str, Any]:
    student_uuid = str(payload["student_uuid"]).strip()
    await fsm_client.create_zahlung(
        student_uuid=student_uuid,
        betrag=float(payload["betrag"]),
        datum=payload["datum"],
        zahlungsart=payload["zahlungsart"],
        text=payload["text"],
        belegnummer=payload.get("belegnummer"),
    )
    await _invalidate_student_caches(student_uuid)
    return {"student_uuid": student_uuid, "betrag": float(payload["betrag"])}


async def _handle_sumup_webhook_zahlung(payload: dict[str, Any]) -> dict[str, Any]:
    student_uuid = str(payload["student_uuid"]).strip()
    betrag = float(payload["betrag"])
    await fsm_client.create_zahlung(
        student_uuid=student_uuid,
        betrag=betrag,
        datum=payload["datum"],
        zahlungsart=payload.get("zahlungsart", "SumUp / Kartenzahlung"),
        text=payload["text"],
        belegnummer=payload.get("belegnummer"),
    )
    event_key = payload.get("event_key")
    if event_key:
        await cache.set(
            f"fsm:webhook:processed:{event_key}",
            {"student_uuid": student_uuid, "betrag": betrag},
            ttl=172800,
        )
    await _invalidate_student_caches(student_uuid)
    return {"student_uuid": student_uuid, "betrag": betrag, "event_key": event_key}


async def _handle_create_theoriestunde(payload: dict[str, Any]) -> Any:
    student_uuid = str(payload["student_uuid"]).strip()
    student_name = payload.get("student_name")
    if not student_name:
        details = await fsm_client.get_schueler_details(student_uuid=student_uuid)
        student_name = "Schüler"
        if isinstance(details, dict):
            vn = (details.get("vorname") or "").strip()
            nn = (details.get("nachname") or "").strip()
            student_name = f"{vn} {nn}".strip() or str(details.get("name") or "Schüler")

    return await fsm_client.create_theoriestunde(
        student_uuid=student_uuid,
        student_name=student_name,
        filiale_id=payload.get("filiale_id"),
        filiale_name=payload.get("filiale_name"),
        fahrlehrer_id=payload.get("fahrlehrer_id"),
        fahrlehrer_name=payload.get("fahrlehrer_name"),
        systemtheoriegruppe=payload["systemtheoriegruppe"],
        kapitel=payload["kapitel"],
        datum=payload["datum"],
        von=payload["von"],
        bis=payload["bis"],
        minuten=int(payload["minuten"]),
        kurs_start_datum=payload.get("kurs_start_datum"),
    )


async def _handle_create_termin(payload: dict[str, Any]) -> dict[str, Any]:
    clean_fl_id = str(payload["fahrlehrer_id"]).strip()
    created_ids = await fsm_client.create_termin(
        fahrlehrer_id=clean_fl_id,
        von=dt.datetime.fromisoformat(payload["von"]),
        bis=dt.datetime.fromisoformat(payload["bis"]),
        titel=payload["titel"],
        leistungsart_id=payload.get("leistungsart_id"),
        terminart=payload.get("terminart", "PX"),
        schueler_id=payload.get("schueler_id"),
        fahrzeug_id=payload.get("fahrzeug_id"),
        gebucht=bool(payload.get("gebucht", False)),
    )
    await cache.delete_prefix(f"kalender:{clean_fl_id}")
    await cache.delete_prefix(f"fsm:kalender:{clean_fl_id}")
    return {"created_ids": created_ids, "count": len(created_ids)}


async def _handle_update_termin(payload: dict[str, Any]) -> dict[str, Any]:
    clean_tid = str(payload["termin_id"]).strip()
    clean_fl_id = str(payload.get("fahrlehrer_id") or "").strip()
    success = await fsm_client.update_termin(
        termin_id=clean_tid,
        fahrlehrer_id=clean_fl_id,
        von=dt.datetime.fromisoformat(payload["von"]),
        bis=dt.datetime.fromisoformat(payload["bis"]),
        titel=payload["titel"],
        leistungsart_id=payload.get("leistungsart_id"),
        terminart=payload.get("terminart", "PX"),
        schueler_id=payload.get("schueler_id"),
        fahrzeug_id=payload.get("fahrzeug_id"),
        gebucht=bool(payload.get("gebucht", False)),
    )
    if clean_fl_id:
        await cache.delete_prefix(f"kalender:{clean_fl_id}")
        await cache.delete_prefix(f"fsm:kalender:{clean_fl_id}")
    else:
        await cache.delete_prefix("kalender:")
        await cache.delete_prefix("fsm:kalender:")
    return {"success": success, "termin_id": clean_tid}


async def _handle_delete_termin(payload: dict[str, Any]) -> dict[str, Any]:
    clean_tid = str(payload["termin_id"]).strip()
    success = await fsm_client.delete_termin(termin_id=clean_tid)
    await cache.delete_prefix("kalender:")
    await cache.delete_prefix("fsm:kalender:")
    return {"success": success, "deleted_id": clean_tid}


DEFAULT_HANDLERS: dict[str, OutboxHandler] = {
    "create_zahlung": _handle_create_zahlung,
    "sumup_webhook_zahlung": _handle_sumup_webhook_zahlung,
    "create_theoriestunde": _handle_create_theoriestunde,
    "create_termin": _handle_create_termin,
    "update_termin": _handle_update_termin,
    "delete_termin": _handle_delete_termin,
}


class OutboxQueue:
    """Persistent SQLite outbox queue with exponential backoff and dead-letter support."""

    def __init__(self, db_path: str | None = None):
        self._db_path = db_path or settings.OUTBOX_DB_PATH
        self._conn: sqlite3.Connection | None = None
        self._lock = asyncio.Lock()
        self._process_lock = asyncio.Lock()
        self._wake_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None
        self._handlers: dict[str, OutboxHandler] = dict(DEFAULT_HANDLERS)

    def register_handler(self, operation: str, handler: OutboxHandler) -> None:
        """Registers or overrides an async handler for an outbox operation."""
        self._handlers[operation] = handler

    def _ensure_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            path = Path(self._db_path)
            if str(path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS outbox_jobs (
                    id TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    idempotency_key TEXT UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 10,
                    next_attempt_at REAL NOT NULL,
                    last_error TEXT,
                    result_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outbox_status_next ON outbox_jobs (status, next_attempt_at)"
            )
            conn.commit()
            self._conn = conn
        return self._conn

    async def init(self, db_path: str | None = None) -> None:
        """Initializes SQLite schema and recovers any jobs interrupted mid-processing."""
        async with self._lock:
            if db_path is not None and db_path != self._db_path:
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
                self._db_path = db_path
            conn = self._ensure_conn()
            now = time.time()
            cur = conn.execute(
                "UPDATE outbox_jobs SET status = ?, updated_at = ? WHERE status = ?",
                (STATUS_PENDING, now, STATUS_PROCESSING),
            )
            conn.commit()
            if cur.rowcount:
                logger.warning("Outbox: %s unterbrochene Jobs beim Start zurück auf 'pending' gesetzt.", cur.rowcount)

    async def close(self) -> None:
        """Stops the worker and closes the SQLite connection."""
        await self.stop_worker()
        async with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    async def start_worker(self) -> None:
        """Starts the background retry worker loop."""
        if not settings.OUTBOX_ENABLED:
            return
        if self._worker_task and not self._worker_task.done():
            return
        await self.init()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="fsm-outbox-worker")
        logger.info("Outbox Worker gestartet (Poll-Intervall: %ss).", settings.OUTBOX_POLL_INTERVAL_SECONDS)

    async def stop_worker(self) -> None:
        """Stops the background retry worker loop cleanly."""
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        self._worker_task = None

    async def _worker_loop(self) -> None:
        while True:
            try:
                await self.process_due_jobs()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Outbox Worker Durchlauf fehlgeschlagen: %s", exc)

            try:
                self._wake_event.clear()
                await asyncio.wait_for(
                    self._wake_event.wait(),
                    timeout=max(1.0, float(settings.OUTBOX_POLL_INTERVAL_SECONDS)),
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        payload: Any = None
        result: Any = None
        try:
            payload = json.loads(row["payload_json"])
        except Exception:
            payload = row["payload_json"]
        if row["result_json"]:
            try:
                result = json.loads(row["result_json"])
            except Exception:
                result = row["result_json"]
        return {
            "id": row["id"],
            "operation": row["operation"],
            "payload": payload,
            "idempotency_key": row["idempotency_key"],
            "status": row["status"],
            "attempts": row["attempts"],
            "max_attempts": row["max_attempts"],
            "next_attempt_at": row["next_attempt_at"],
            "last_error": row["last_error"],
            "result": result,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    async def enqueue(
        self,
        operation: str,
        payload: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        max_attempts: int | None = None,
        delay_seconds: float | None = None,
        last_error: str | None = None,
    ) -> dict[str, Any]:
        """Enqueues a write operation durably. Deduplicates by idempotency_key if provided."""
        now = time.time()
        effective_delay = (
            float(delay_seconds)
            if delay_seconds is not None
            else (float(settings.OUTBOX_INITIAL_BACKOFF_SECONDS) if last_error else 0.0)
        )
        next_at = now + max(0.0, effective_delay)
        max_att = max(1, int(max_attempts or settings.OUTBOX_MAX_ATTEMPTS))
        payload_json = json.dumps(payload, default=str, ensure_ascii=False)

        async with self._lock:
            conn = self._ensure_conn()
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM outbox_jobs WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    job = self._row_to_dict(existing)
                    job["deduplicated"] = True
                    return job

            job_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO outbox_jobs (
                    id, operation, payload_json, idempotency_key,
                    status, attempts, max_attempts, next_attempt_at,
                    last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    operation,
                    payload_json,
                    idempotency_key,
                    STATUS_PENDING,
                    0,
                    max_att,
                    next_at,
                    last_error,
                    now,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM outbox_jobs WHERE id = ?", (job_id,)).fetchone()
            job = self._row_to_dict(row)
            job["deduplicated"] = False

        logger.warning(
            "Outbox: Job %s eingereiht (operation=%s, delay=%ss, idempotency=%s).",
            job["id"],
            operation,
            round(effective_delay),
            idempotency_key or "-",
        )
        if effective_delay <= 0:
            self._wake_event.set()
        return job

    async def process_due_jobs(self, limit: int = 20) -> dict[str, int]:
        """Processes all due pending jobs once. Safe to call concurrently."""
        counts = {"processed": 0, "completed": 0, "retried": 0, "dead_letter": 0}
        async with self._process_lock:
            now = time.time()
            async with self._lock:
                conn = self._ensure_conn()
                rows = conn.execute(
                    """
                    SELECT * FROM outbox_jobs
                    WHERE status = ? AND next_attempt_at <= ?
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (STATUS_PENDING, now, limit),
                ).fetchall()
                due_jobs = [self._row_to_dict(r) for r in rows]

            for job in due_jobs:
                job_id = job["id"]
                operation = job["operation"]
                handler = self._handlers.get(operation)
                counts["processed"] += 1

                async with self._lock:
                    conn = self._ensure_conn()
                    conn.execute(
                        "UPDATE outbox_jobs SET status = ?, updated_at = ? WHERE id = ?",
                        (STATUS_PROCESSING, time.time(), job_id),
                    )
                    conn.commit()

                if handler is None:
                    await self._mark_dead_letter(job_id, job["attempts"] + 1, f"Unbekannte Operation: {operation}")
                    counts["dead_letter"] += 1
                    continue

                try:
                    result = await handler(job["payload"])
                    result_json = json.dumps(result, default=str, ensure_ascii=False) if result is not None else None
                    done_at = time.time()
                    async with self._lock:
                        conn = self._ensure_conn()
                        conn.execute(
                            """
                            UPDATE outbox_jobs
                            SET status = ?, attempts = ?, result_json = ?, last_error = NULL,
                                updated_at = ?, completed_at = ?
                            WHERE id = ?
                            """,
                            (STATUS_COMPLETED, job["attempts"] + 1, result_json, done_at, done_at, job_id),
                        )
                        conn.commit()
                    counts["completed"] += 1
                    logger.info("Outbox: Job %s (%s) erfolgreich ausgeführt.", job_id, operation)

                except Exception as exc:
                    attempts = job["attempts"] + 1
                    err_msg = str(exc)
                    if is_transient_fsm_error(exc) and attempts < job["max_attempts"]:
                        backoff = min(
                            settings.OUTBOX_INITIAL_BACKOFF_SECONDS * (2 ** (attempts - 1)),
                            settings.OUTBOX_MAX_BACKOFF_SECONDS,
                        )
                        if isinstance(exc, FsmUpstreamBlockedError):
                            backoff = max(backoff, exc.retry_after_seconds)
                        retry_at = time.time() + backoff
                        async with self._lock:
                            conn = self._ensure_conn()
                            conn.execute(
                                """
                                UPDATE outbox_jobs
                                SET status = ?, attempts = ?, next_attempt_at = ?,
                                    last_error = ?, updated_at = ?
                                WHERE id = ?
                                """,
                                (STATUS_PENDING, attempts, retry_at, err_msg, time.time(), job_id),
                            )
                            conn.commit()
                        counts["retried"] += 1
                        logger.warning(
                            "Outbox: Job %s (%s) Versuch %s/%s fehlgeschlagen – erneuter Versuch in %ss: %s",
                            job_id,
                            operation,
                            attempts,
                            job["max_attempts"],
                            backoff,
                            err_msg,
                        )
                    else:
                        await self._mark_dead_letter(job_id, attempts, err_msg)
                        counts["dead_letter"] += 1
                        logger.error(
                            "Outbox: Job %s (%s) nach Versuch %s/%s in Dead-Letter verschoben: %s",
                            job_id,
                            operation,
                            attempts,
                            job["max_attempts"],
                            err_msg,
                        )

        return counts

    async def _mark_dead_letter(self, job_id: str, attempts: int, error_msg: str) -> None:
        async with self._lock:
            conn = self._ensure_conn()
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = ?, attempts = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (STATUS_DEAD_LETTER, attempts, error_msg, time.time(), job_id),
            )
            conn.commit()

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        async with self._lock:
            conn = self._ensure_conn()
            row = conn.execute("SELECT * FROM outbox_jobs WHERE id = ?", (job_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    async def list_jobs(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(500, int(limit)))
        async with self._lock:
            conn = self._ensure_conn()
            if status and status in VALID_STATUSES:
                rows = conn.execute(
                    "SELECT * FROM outbox_jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM outbox_jobs ORDER BY created_at DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    async def get_stats(self) -> dict[str, int]:
        stats = {
            STATUS_PENDING: 0,
            STATUS_PROCESSING: 0,
            STATUS_COMPLETED: 0,
            STATUS_DEAD_LETTER: 0,
            "total": 0,
        }
        async with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM outbox_jobs GROUP BY status").fetchall()
            for r in rows:
                if r["status"] in stats:
                    stats[r["status"]] = int(r["cnt"])
                stats["total"] += int(r["cnt"])
        return stats

    async def retry_job(self, job_id: str) -> dict[str, Any] | None:
        now = time.time()
        async with self._lock:
            conn = self._ensure_conn()
            cur = conn.execute(
                """
                UPDATE outbox_jobs
                SET status = ?, attempts = 0, next_attempt_at = ?, updated_at = ?
                WHERE id = ? AND status IN (?, ?)
                """,
                (STATUS_PENDING, now, now, job_id, STATUS_DEAD_LETTER, STATUS_PENDING),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM outbox_jobs WHERE id = ?", (job_id,)).fetchone()
            job = self._row_to_dict(row) if row else None
        if job:
            self._wake_event.set()
        return job

    async def retry_all_dead_letter(self) -> int:
        now = time.time()
        async with self._lock:
            conn = self._ensure_conn()
            cur = conn.execute(
                """
                UPDATE outbox_jobs
                SET status = ?, attempts = 0, next_attempt_at = ?, updated_at = ?
                WHERE status = ?
                """,
                (STATUS_PENDING, now, now, STATUS_DEAD_LETTER),
            )
            conn.commit()
            count = cur.rowcount
        if count > 0:
            self._wake_event.set()
        return count

    async def delete_job(self, job_id: str) -> bool:
        async with self._lock:
            conn = self._ensure_conn()
            cur = conn.execute("DELETE FROM outbox_jobs WHERE id = ?", (job_id,))
            conn.commit()
            return cur.rowcount > 0

    async def clear(self) -> int:
        async with self._lock:
            conn = self._ensure_conn()
            cur = conn.execute("DELETE FROM outbox_jobs")
            conn.commit()
            return cur.rowcount

    async def cleanup_old_completed(self, retention_days: int | None = None) -> int:
        days = retention_days if retention_days is not None else settings.OUTBOX_RETENTION_DAYS
        cutoff = time.time() - max(1, int(days)) * 86400
        async with self._lock:
            conn = self._ensure_conn()
            cur = conn.execute(
                "DELETE FROM outbox_jobs WHERE status = ? AND completed_at IS NOT NULL AND completed_at < ?",
                (STATUS_COMPLETED, cutoff),
            )
            conn.commit()
            return cur.rowcount


outbox_queue = OutboxQueue()
