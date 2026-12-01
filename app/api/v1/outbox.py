"""Outbox / Write-Queue management API endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, status

from app.core.outbox import VALID_STATUSES, outbox_queue

router = APIRouter(prefix="/outbox", tags=["Outbox Queue"])


@router.get("", summary="Outbox-Queue Jobs & Statistiken abrufen")
async def list_outbox_jobs(
    job_status: str | None = Query(default=None, alias="status", description="Filter: pending, processing, completed, dead_letter"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    if job_status and job_status not in VALID_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Ungültiger Status '{job_status}'. Erlaubt: {', '.join(sorted(VALID_STATUSES))}",
        )
    stats = await outbox_queue.get_stats()
    jobs = await outbox_queue.list_jobs(status=job_status, limit=limit)
    return {
        "stats": stats,
        "count": len(jobs),
        "jobs": jobs,
    }


@router.get("/{job_id}", summary="Einzelnen Outbox-Job abrufen")
async def get_outbox_job(job_id: str) -> dict[str, Any]:
    job = await outbox_queue.get_job(job_id.strip())
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Outbox-Job nicht gefunden.")
    return job


@router.post("/process", summary="Fällige Outbox-Jobs sofort verarbeiten")
async def process_outbox_now(limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
    counts = await outbox_queue.process_due_jobs(limit=limit)
    stats = await outbox_queue.get_stats()
    return {"success": True, **counts, "stats": stats}


@router.post("/retry-dead-letter", summary="Alle Dead-Letter-Jobs erneut einreihen")
async def retry_all_dead_letter() -> dict[str, Any]:
    count = await outbox_queue.retry_all_dead_letter()
    return {
        "success": True,
        "retried_count": count,
        "message": f"{count} Dead-Letter-Job(s) wieder in die Queue eingereiht.",
    }


@router.post("/{job_id}/retry", summary="Bestimmten Outbox-Job erneut versuchen")
async def retry_outbox_job(job_id: str) -> dict[str, Any]:
    job = await outbox_queue.retry_job(job_id.strip())
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job nicht gefunden oder bereits abgeschlossen.",
        )
    return {"success": True, "job": job}


@router.delete("/{job_id}", summary="Outbox-Job löschen")
async def delete_outbox_job(job_id: str) -> dict[str, Any]:
    deleted = await outbox_queue.delete_job(job_id.strip())
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Outbox-Job nicht gefunden.")
    return {"success": True, "deleted_id": job_id.strip()}
