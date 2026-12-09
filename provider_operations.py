"""Durable storage for Vercel AI Gateway asynchronous video operations.

The operation object is opaque provider state. Store it encrypted-at-rest through
the database provider's normal controls; never expose it to the browser.
"""
import json
import time

import job_store


def init_provider_operations():
    with job_store._connection() as conn:
        job_store._execute(conn, """
            CREATE TABLE IF NOT EXISTS provider_operations (
                job_id TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                operation_json TEXT NOT NULL,
                submitted_at DOUBLE PRECISION NOT NULL,
                last_checked_at DOUBLE PRECISION,
                provider_status TEXT NOT NULL,
                last_error TEXT
            )
        """)
        job_store._execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_provider_operations_status
            ON provider_operations (provider_status, submitted_at)
        """)


def save_provider_operation(job_id, provider, model, operation):
    """Persist the first provider operation; never replace an accepted operation.

    Replays with identical data are safe. A different operation for the same
    local job is a conflict and must be reconciled manually, not overwritten.
    """
    if not isinstance(operation, dict) or not operation:
        raise ValueError("Provider operation must be a non-empty JSON object.")
    serialized = json.dumps(operation, separators=(",", ":"), sort_keys=True)
    if len(serialized) > 256_000:
        raise ValueError("Provider operation exceeds the 256 KB persistence limit.")
    now = time.time()
    with job_store._connection() as conn:
        job = job_store._execute(
            conn, "SELECT job_id FROM video_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if not job:
            raise KeyError(f"Video job not found: {job_id}")
        job_store._execute(
            conn,
            """INSERT INTO provider_operations
               (job_id, provider, model, operation_json, submitted_at,
                provider_status, last_error)
               VALUES (?, ?, ?, ?, ?, 'RUNNING', NULL)
               ON CONFLICT (job_id) DO NOTHING""",
            (job_id, provider, model, serialized, now),
        )
        existing = job_store._execute(
            conn,
            """SELECT provider, model, operation_json
               FROM provider_operations WHERE job_id = ?""",
            (job_id,),
        ).fetchone()
        if not existing:
            raise RuntimeError("Provider operation reservation could not be read back.")
        if (
            existing["provider"] != provider
            or existing["model"] != model
            or existing["operation_json"] != serialized
        ):
            raise ValueError(
                "A different provider operation is already recorded for this job. "
                "The existing operation was preserved; reconcile it before proceeding."
            )
    return get_provider_operation(job_id)


def get_provider_operation(job_id):
    with job_store._connection() as conn:
        row = job_store._execute(
            conn, "SELECT * FROM provider_operations WHERE job_id = ?", (job_id,)
        ).fetchone()
    if not row:
        return None
    result = dict(row)
    result["operation"] = json.loads(result.pop("operation_json"))
    return result


def record_provider_check(job_id, status, error=None):
    allowed = {"RUNNING", "COMPLETED", "FAILED", "UNKNOWN"}
    if status not in allowed:
        raise ValueError("Unsupported provider status.")
    with job_store._connection() as conn:
        cursor = job_store._execute(
            conn,
            """UPDATE provider_operations
               SET provider_status=?, last_checked_at=?, last_error=?
               WHERE job_id=?""",
            (status, time.time(), str(error)[:2000] if error else None, job_id),
        )
        if cursor.rowcount != 1:
            raise KeyError(f"Provider operation not found: {job_id}")
    return get_provider_operation(job_id)
