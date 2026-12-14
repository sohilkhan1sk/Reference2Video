"""Durable storage for Vercel AI Gateway asynchronous video operations.

The operation object is opaque provider state. Store it encrypted-at-rest through
the database provider's normal controls; never expose it to the browser.
"""
import json
import time

import job_store


_TERMINAL_PROVIDER_STATUSES = {"COMPLETED", "FAILED"}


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
    saved = get_provider_operation(job_id)
    if (
        saved["provider"] != provider
        or saved["model"] != model
        or saved["operation"] != operation
    ):
        raise ValueError(
            "A different provider operation is already recorded for this job; "
            "the accepted operation cannot be replaced."
        )
    return saved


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
    """Record a poll without allowing a late response to undo a terminal result.

    The SQL CASE is atomic across concurrent pollers. Poll timestamps continue
    updating after completion, but terminal status/error remain authoritative.
    """
    allowed = {"RUNNING", "COMPLETED", "FAILED", "UNKNOWN"}
    if status not in allowed:
        raise ValueError("Unsupported provider status.")
    terminal = tuple(sorted(_TERMINAL_PROVIDER_STATUSES))
    placeholders = ", ".join(["?"] * len(terminal))
    checked_at = time.time()
    normalized_error = str(error)[:2000] if error else None
    with job_store._connection() as conn:
        cursor = job_store._execute(
            conn,
            f"""UPDATE provider_operations
                SET provider_status = CASE
                        WHEN provider_status IN ({placeholders}) THEN provider_status
                        ELSE ?
                    END,
                    last_checked_at = ?,
                    last_error = CASE
                        WHEN provider_status IN ({placeholders}) THEN last_error
                        ELSE ?
                    END
                WHERE job_id = ?""",
            terminal + (status, checked_at) + terminal + (normalized_error, job_id),
        )
        if cursor.rowcount != 1:
            raise KeyError(f"Provider operation not found: {job_id}")
    return get_provider_operation(job_id)
