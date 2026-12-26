"""Shared input validation helpers to prevent upstream path traversal and injection."""

from __future__ import annotations

import datetime as dt
import re
import uuid as uuid_mod

from fastapi import HTTPException, status

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_safe_id(value: str, label: str = "ID") -> str:
    """Validate an upstream identifier against a strict safe-character allowlist."""
    cleaned = (value or "").strip()
    if not SAFE_ID_RE.fullmatch(cleaned):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Ungültige {label} '{cleaned}'. Erlaubt sind nur A-Z, a-z, 0-9, '_' und '-' (max. 64 Zeichen).",
        )
    return cleaned


def validate_uuid(value: str, label: str = "UUID") -> str:
    """Validate that value is a valid UUID string."""
    cleaned = (value or "").strip()
    try:
        uuid_mod.UUID(cleaned)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Ungültige {label} '{cleaned}' – erwartet wird eine FSM-UUID.",
        )
    return cleaned


def validate_iso_date(value: str, label: str = "Datum") -> str:
    """Validate that value is a valid ISO date (YYYY-MM-DD)."""
    cleaned = (value or "").strip()
    try:
        return dt.date.fromisoformat(cleaned).isoformat()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Ungültiges {label} '{cleaned}' – erwartet wird YYYY-MM-DD.",
        )
