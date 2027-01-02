"""Durable storage for Vercel AI Gateway asynchronous video operations.

The operation object is opaque provider state. Store it encrypted-at-rest through
the database provider's normal controls; never expose it to the browser.
"""
import json
import time
import uuid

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
        job_store._execute(conn, """
            CREATE TABLE IF NOT EXISTS provider_operation_leases (
                job_id TEXT PRIMARY KEY,
                lease_token TEXT NOT NULL,
                lease_until DOUBLE PRECISION NOT NULL,
                claimed_at DOUBLE PRECISION NOT NULL
            )
        """)
        job_store._execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_provider_operation_leases_until
            ON provider_operation_leases (lease_until)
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


def list_due_provider_operations(*, older_than_seconds=45, limit=10, max_age_seconds=82800):
    """List persisted non-terminal operations due for a polling-only recovery pass.

    The 23-hour age bound leaves a safety margin before the documented 24-hour
    task-ID validity window. This function never contacts the provider.
    """
    import time

    if isinstance(older_than_seconds, bool) or int(older_than_seconds) < 0:
        raise ValueError("older_than_seconds must be zero or greater")
    if isinstance(limit, bool) or not 1 <= int(limit) <= 50:
        raise ValueError("limit must be between 1 and 50")
    if isinstance(max_age_seconds, bool) or int(max_age_seconds) <= 0:
        raise ValueError("max_age_seconds must be greater than zero")
    now = time.time()
    due_before = now - int(older_than_seconds)
    submitted_after = now - int(max_age_seconds)
    with job_store._connection() as conn:
        rows = job_store._execute(
            conn,
            """SELECT job_id, provider, model, submitted_at, last_checked_at,
                      provider_status
               FROM provider_operations
               WHERE provider_status IN ('RUNNING', 'UNKNOWN')
                 AND submitted_at >= ?
                 AND (last_checked_at IS NULL OR last_checked_at <= ?)
               ORDER BY COALESCE(last_checked_at, submitted_at) ASC
               LIMIT ?""",
            (submitted_after, due_before, int(limit)),
        ).fetchall()
    return [dict(row) for row in rows]


def acquire_provider_operation_lease(job_id, *, lease_seconds=300):
    """Atomically acquire a short lease shared by cron and manual reconciliation.

    Returns an opaque token on success, or None when another worker owns a
    non-expired lease. Expired leases are reclaimable after a worker crash.
    """
    if isinstance(lease_seconds, bool) or not 30 <= int(lease_seconds) <= 1800:
        raise ValueError("lease_seconds must be between 30 and 1800")
    now = time.time()
    token = uuid.uuid4().hex
    with job_store._connection() as conn:
        row = job_store._execute(
            conn,
            """INSERT INTO provider_operation_leases
                   (job_id, lease_token, lease_until, claimed_at)
               SELECT job_id, ?, ?, ?
               FROM provider_operations
               WHERE job_id = ?
                 AND provider_status IN ('RUNNING', 'UNKNOWN')
               ON CONFLICT (job_id) DO UPDATE SET
                   lease_token = excluded.lease_token,
                   lease_until = excluded.lease_until,
                   claimed_at = excluded.claimed_at
               WHERE provider_operation_leases.lease_until <= ?
               RETURNING job_id""",
            (token, now + int(lease_seconds), now, job_id, now),
        ).fetchone()
    return token if row else None


def release_provider_operation_lease(job_id, lease_token):
    """Release only the lease owned by this caller."""
    if not isinstance(lease_token, str) or not lease_token:
        return False
    with job_store._connection() as conn:
        cursor = job_store._execute(
            conn,
            "DELETE FROM provider_operation_leases WHERE job_id = ? AND lease_token = ?",
            (job_id, lease_token),
        )
    return cursor.rowcount == 1
