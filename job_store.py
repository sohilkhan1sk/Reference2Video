"""Small DB-backed store for video-generation job metadata.

DATABASE_URL selects PostgreSQL (Render Postgres); otherwise the app uses a
local SQLite file. Generated MP4 bytes remain on the app filesystem.
"""
import os
import sqlite3
import time
from contextlib import contextmanager
from dotenv import load_dotenv

load_dotenv()
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
_BACKEND = "postgres" if _DATABASE_URL else "sqlite"
_SQLITE_PATH = Path(os.getenv("JOB_DB_PATH", str(ROOT / "reference2video.sqlite3")))

_ALLOWED_FIELDS = {
    "status", "message", "created_at", "updated_at", "approved_at",
    "provider", "model", "duration", "aspect_ratio", "resolution",
    "rate_per_second_usd", "estimated_cost_usd", "video_url",
    "download_url", "error", "actual_duration_seconds", "actual_width",
    "actual_height", "actual_frame_rate", "actual_video_codec",
    "actual_has_audio", "probe_error",
}


def job_store_backend():
    return _BACKEND


def _connect():
    if _BACKEND == "postgres":
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL is set but psycopg is not installed. "
                "Install requirements.txt before starting the app."
            ) from exc
        dsn = _DATABASE_URL
        if dsn.startswith("postgres://"):
            dsn = "postgresql://" + dsn[len("postgres://"):]
        return psycopg.connect(dsn, connect_timeout=8, row_factory=dict_row)

    _SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(_SQLITE_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def _connection():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _execute(conn, sql, params=()):
    if _BACKEND == "postgres":
        sql = sql.replace("?", "%s")
    return conn.execute(sql, params)


def _as_dict(row):
    if row is None:
        return None
    return dict(row)


def init_job_store():
    with _connection() as conn:
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS video_jobs (
                job_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                approved_at DOUBLE PRECISION,
                provider TEXT,
                model TEXT,
                duration INTEGER,
                aspect_ratio TEXT,
                resolution TEXT,
                rate_per_second_usd DOUBLE PRECISION,
                estimated_cost_usd DOUBLE PRECISION,
                video_url TEXT,
                download_url TEXT,
                error TEXT,
                actual_duration_seconds DOUBLE PRECISION,
                actual_width INTEGER,
                actual_height INTEGER,
                actual_frame_rate DOUBLE PRECISION,
                actual_video_codec TEXT,
                actual_has_audio BOOLEAN,
                probe_error TEXT
            )
        """)
        video_migrations = {
            "actual_duration_seconds": "DOUBLE PRECISION",
            "actual_width": "INTEGER",
            "actual_height": "INTEGER",
            "actual_frame_rate": "DOUBLE PRECISION",
            "actual_video_codec": "TEXT",
            "actual_has_audio": "BOOLEAN",
            "probe_error": "TEXT",
        }
        if _BACKEND == "postgres":
            for column, sql_type in video_migrations.items():
                _execute(conn, f"ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS {column} {sql_type}")
        else:
            video_columns = {
                row["name"] for row in
                _execute(conn, "PRAGMA table_info(video_jobs)").fetchall()
            }
            for column, sql_type in video_migrations.items():
                if column not in video_columns:
                    _execute(conn, f"ALTER TABLE video_jobs ADD COLUMN {column} {sql_type}")
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS generation_requests (
                request_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                job_id TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
        """)
        _execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_generation_requests_created_at
            ON generation_requests (created_at)
        """)
        _execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_video_jobs_created_at
            ON video_jobs (created_at)
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS assembly_jobs (
                assembly_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                aspect_ratio TEXT NOT NULL,
                source_job_ids TEXT NOT NULL,
                output_uri TEXT,
                error TEXT,
                audio_tracks TEXT
            )
        """)
        if _BACKEND == "postgres":
            _execute(conn, "ALTER TABLE assembly_jobs ADD COLUMN IF NOT EXISTS audio_tracks TEXT")
        else:
            columns = {row["name"] for row in _execute(conn, "PRAGMA table_info(assembly_jobs)").fetchall()}
            if "audio_tracks" not in columns:
                _execute(conn, "ALTER TABLE assembly_jobs ADD COLUMN audio_tracks TEXT")
        _execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_assembly_jobs_created_at
            ON assembly_jobs (created_at)
        """)

        _execute(conn, """
            CREATE TABLE IF NOT EXISTS saved_projects (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                revision INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            )
        """)
        _execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_saved_projects_updated_at
            ON saved_projects (updated_at)
        """)
        _execute(conn, """
            CREATE TABLE IF NOT EXISTS project_assets (
                asset_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                slot TEXT NOT NULL,
                file_name TEXT NOT NULL,
                content_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                storage_uri TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL
            )
        """)
        _execute(conn, """
            CREATE INDEX IF NOT EXISTS idx_project_assets_project_created
            ON project_assets (project_id, created_at)
        """)


def create_video_job(job_id, **fields):
    now = time.time()
    record = {"job_id": job_id, **fields}
    record.setdefault("updated_at", now)
    record.setdefault("created_at", now)
    record.setdefault("status", "PROCESSING")
    record.setdefault("message", "Preparing your approved generation…")
    unknown = set(record) - (_ALLOWED_FIELDS | {"job_id"})
    if unknown:
        raise ValueError("Unsupported video job fields: " + ", ".join(sorted(unknown)))
    columns = list(record)
    placeholders = ", ".join(["?"] * len(columns))
    sql = (
        "INSERT INTO video_jobs (" + ", ".join(columns) + ") VALUES ("
        + placeholders + ")"
    )
    with _connection() as conn:
        _execute(conn, sql, tuple(record[column] for column in columns))


def create_video_job_once(request_id, fingerprint, job_id, **fields):
    """Atomically reserve an approval request and create its job exactly once.

    Returns (created, job_id). A reused key with a different payload raises
    ValueError. Reservation and job insertion share one DB transaction.
    """
    if not isinstance(request_id, str) or len(request_id) != 32 or any(
        char not in "0123456789abcdef" for char in request_id.lower()
    ):
        raise ValueError("Generation request ID must be 32 hexadecimal characters.")
    if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(
        char not in "0123456789abcdef" for char in fingerprint.lower()
    ):
        raise ValueError("Generation request fingerprint is invalid.")
    now = time.time()
    record = {"job_id": job_id, **fields}
    record.setdefault("updated_at", now)
    record.setdefault("created_at", now)
    record.setdefault("status", "PROCESSING")
    record.setdefault("message", "Preparing your approved generation…")
    unknown = set(record) - (_ALLOWED_FIELDS | {"job_id"})
    if unknown:
        raise ValueError("Unsupported video job fields: " + ", ".join(sorted(unknown)))
    with _connection() as conn:
        inserted = _execute(
            conn,
            """INSERT INTO generation_requests (request_id, fingerprint, job_id, created_at)
               VALUES (?, ?, ?, ?) ON CONFLICT (request_id) DO NOTHING""",
            (request_id.lower(), fingerprint.lower(), job_id, now),
        )
        if inserted.rowcount == 0:
            existing = _execute(
                conn, "SELECT fingerprint, job_id FROM generation_requests WHERE request_id = ?",
                (request_id.lower(),),
            ).fetchone()
            if not existing or existing["fingerprint"] != fingerprint.lower():
                raise ValueError("This generation request ID was already used for a different prompt or configuration. Create a new approval.")
            return False, existing["job_id"]
        columns = list(record)
        placeholders = ", ".join(["?"] * len(columns))
        _execute(
            conn,
            "INSERT INTO video_jobs (" + ", ".join(columns) + ") VALUES (" + placeholders + ")",
            tuple(record[column] for column in columns),
        )
    return True, job_id


def update_video_job(job_id, **fields):
    if not fields:
        return
    unknown = set(fields) - _ALLOWED_FIELDS
    if unknown:
        raise ValueError("Unsupported video job fields: " + ", ".join(sorted(unknown)))
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{column} = ?" for column in fields)
    params = tuple(fields.values()) + (job_id,)
    with _connection() as conn:
        cursor = _execute(
            conn,
            f"UPDATE video_jobs SET {assignments} WHERE job_id = ?",
            params,
        )
        if cursor.rowcount == 0:
            raise KeyError(f"Video job not found: {job_id}")


def get_video_job_record(job_id):
    with _connection() as conn:
        row = _execute(
            conn, "SELECT * FROM video_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    return _as_dict(row)


def list_video_job_records(limit=20):
    limit = max(1, min(int(limit), 50))
    with _connection() as conn:
        rows = _execute(
            conn,
            "SELECT * FROM video_jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_as_dict(row) for row in rows]


def mark_stale_video_jobs(stale_after_seconds=1200):
    """Move abandoned provider submissions to an ambiguous state, never FAILED.

    A worker can disappear after the provider accepted and billed a request.
    Until an upstream task can be reconciled, stale PROCESSING jobs must not
    look like definitive failures or invite an automatic paid retry.
    """
    cutoff = time.time() - max(60, int(stale_after_seconds))
    message = (
        "The generation worker stopped before confirming the provider outcome. "
        "The provider may still be processing this request. Check provider activity "
        "before authorizing any new generation."
    )
    with _connection() as conn:
        cursor = _execute(
            conn,
            """UPDATE video_jobs
               SET status = 'SUBMISSION_UNKNOWN',
                   message = 'Provider submission outcome unknown',
                   error = ?,
                   updated_at = ?
               WHERE status = 'PROCESSING' AND updated_at < ?""",
            (message, time.time(), cutoff),
        )
        return cursor.rowcount


_ASSEMBLY_FIELDS = {
    "status", "message", "created_at", "updated_at", "aspect_ratio",
    "source_job_ids", "output_uri", "error", "audio_tracks",
}


def create_assembly_job(assembly_id, **fields):
    now = time.time()
    record = {"assembly_id": assembly_id, **fields}
    record.setdefault("updated_at", now)
    record.setdefault("created_at", now)
    record.setdefault("status", "PROCESSING")
    record.setdefault("message", "Preparing the video export…")
    unknown = set(record) - (_ASSEMBLY_FIELDS | {"assembly_id"})
    if unknown:
        raise ValueError("Unsupported assembly job fields: " + ", ".join(sorted(unknown)))
    columns = list(record)
    placeholders = ", ".join(["?"] * len(columns))
    sql = (
        "INSERT INTO assembly_jobs (" + ", ".join(columns) + ") VALUES ("
        + placeholders + ")"
    )
    with _connection() as conn:
        _execute(conn, sql, tuple(record[column] for column in columns))


def update_assembly_job(assembly_id, **fields):
    if not fields:
        return
    unknown = set(fields) - _ASSEMBLY_FIELDS
    if unknown:
        raise ValueError("Unsupported assembly job fields: " + ", ".join(sorted(unknown)))
    fields["updated_at"] = time.time()
    assignments = ", ".join(f"{column} = ?" for column in fields)
    params = tuple(fields.values()) + (assembly_id,)
    with _connection() as conn:
        cursor = _execute(
            conn,
            f"UPDATE assembly_jobs SET {assignments} WHERE assembly_id = ?",
            params,
        )
        if cursor.rowcount == 0:
            raise KeyError(f"Assembly job not found: {assembly_id}")


def get_assembly_job_record(assembly_id):
    with _connection() as conn:
        row = _execute(
            conn, "SELECT * FROM assembly_jobs WHERE assembly_id = ?", (assembly_id,)
        ).fetchone()
    return _as_dict(row)


def list_assembly_job_records(limit=20):
    limit = max(1, min(int(limit), 50))
    with _connection() as conn:
        rows = _execute(
            conn,
            "SELECT * FROM assembly_jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_as_dict(row) for row in rows]


def mark_stale_assembly_jobs(stale_after_seconds=1800):
    """Fail exports abandoned by a restart after 30 minutes."""
    cutoff = time.time() - max(60, int(stale_after_seconds))
    message = "The assembly worker stopped before the export finished. Start a new export."
    with _connection() as conn:
        cursor = _execute(
            conn,
            """UPDATE assembly_jobs
               SET status = 'FAILED',
                   message = 'Export interrupted',
                   error = ?,
                   updated_at = ?
               WHERE status = 'PROCESSING' AND updated_at < ?""",
            (message, time.time(), cutoff),
        )
        return cursor.rowcount


class ProjectRevisionConflict(RuntimeError):
    """Raised when a project save is based on an obsolete revision."""


class ProjectLimitExceeded(RuntimeError):
    """Raised when the owner project library has reached its limit."""


class ProjectNotFoundError(RuntimeError):
    """Raised when a project is missing or was deleted."""


class ProjectHasAssetsError(RuntimeError):
    """Raised when a cloud project still owns separately managed media assets."""


def list_project_records(limit=50):
    limit = max(1, min(int(limit), 100))
    with _connection() as conn:
        rows = _execute(
            conn,
            "SELECT project_id, name, created_at, updated_at, revision "
            "FROM saved_projects ORDER BY updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_as_dict(row) for row in rows]


def get_project_record(project_id):
    with _connection() as conn:
        row = _execute(
            conn, "SELECT * FROM saved_projects WHERE project_id = ?", (project_id,)
        ).fetchone()
    return _as_dict(row)


def save_project_record(project_id, name, payload_json, expected_revision):
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        raise ValueError("Expected project revision must be a non-negative integer.")
    now = time.time()
    with _connection() as conn:
        row = _execute(
            conn, "SELECT revision, created_at FROM saved_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if row is None:
            if expected_revision != 0:
                raise ProjectRevisionConflict("This project no longer exists. Refresh the cloud library before saving.")
            count = _execute(conn, "SELECT COUNT(*) AS total FROM saved_projects").fetchone()["total"]
            if int(count) >= 50:
                raise ProjectLimitExceeded("The private project library is full (50 projects). Delete an old project before saving another.")
            cursor = _execute(
                conn,
                """INSERT INTO saved_projects
                   (project_id, name, created_at, updated_at, revision, payload_json)
                   VALUES (?, ?, ?, ?, 1, ?)
                   ON CONFLICT (project_id) DO NOTHING""",
                (project_id, name, now, now, payload_json),
            )
            if cursor.rowcount != 1:
                raise ProjectRevisionConflict("This project was created by another session. Refresh and open it before saving.")
        else:
            current_revision = int(row["revision"])
            if expected_revision != current_revision:
                raise ProjectRevisionConflict(
                    "Cloud project changed since it was opened. Refresh and open the latest version before saving."
                )
            cursor = _execute(
                conn,
                """UPDATE saved_projects
                   SET name = ?, updated_at = ?, revision = ?, payload_json = ?
                   WHERE project_id = ? AND revision = ?""",
                (name, now, current_revision + 1, payload_json, project_id, current_revision),
            )
            if cursor.rowcount != 1:
                raise ProjectRevisionConflict("Another session saved this project first. Refresh and open the latest version.")
    return get_project_record(project_id)


def delete_project_record(project_id, expected_revision):
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
        raise ValueError("Expected project revision must be a positive integer.")
    with _connection() as conn:
        row = _execute(
            conn, "SELECT revision FROM saved_projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if row is None:
            raise ProjectNotFoundError("Cloud project was not found.")
        current_revision = int(row["revision"])
        if expected_revision != current_revision:
            raise ProjectRevisionConflict("Cloud project changed before deletion. Refresh the library and try again.")
        asset_count = _execute(
            conn, "SELECT COUNT(*) AS total FROM project_assets WHERE project_id = ?",
            (project_id,),
        ).fetchone()["total"]
        if int(asset_count):
            raise ProjectHasAssetsError(
                "Delete this project's audio assets separately before deleting the cloud project."
            )
        cursor = _execute(
            conn,
            "DELETE FROM saved_projects WHERE project_id = ? AND revision = ?",
            (project_id, current_revision),
        )
        if cursor.rowcount != 1:
            raise ProjectRevisionConflict("Cloud project changed before deletion. Refresh the library and try again.")
    return True


def save_project_asset_record(asset_id, project_id, kind, slot, file_name,
                              content_type, size_bytes, storage_uri):
    if kind not in {"voiceover", "music", "sfx"}:
        raise ValueError("Invalid project audio asset kind.")
    if not isinstance(slot, str) or not slot or len(slot) > 20:
        raise ValueError("Invalid project audio asset slot.")
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 1:
        raise ValueError("Invalid project audio asset size.")
    now = time.time()
    with _connection() as conn:
        project = _execute(
            conn, "SELECT project_id FROM saved_projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if project is None:
            raise ProjectNotFoundError("Save the cloud project before uploading its audio assets.")
        count = _execute(
            conn, "SELECT COUNT(*) AS total FROM project_assets WHERE project_id = ?",
            (project_id,),
        ).fetchone()["total"]
        if int(count) >= 30:
            raise ProjectLimitExceeded("This project already has 30 stored audio assets. Delete an unused asset first.")
        _execute(
            conn,
            """INSERT INTO project_assets
               (asset_id, project_id, kind, slot, file_name, content_type,
                size_bytes, storage_uri, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (asset_id, project_id, kind, slot, file_name, content_type,
             size_bytes, storage_uri, now),
        )
    return get_project_asset_record(project_id, asset_id)


def list_project_asset_records(project_id, limit=30):
    limit = max(1, min(int(limit), 50))
    with _connection() as conn:
        rows = _execute(
            conn,
            """SELECT asset_id, project_id, kind, slot, file_name, content_type,
                      size_bytes, created_at
               FROM project_assets WHERE project_id = ?
               ORDER BY created_at DESC LIMIT ?""",
            (project_id, limit),
        ).fetchall()
    return [_as_dict(row) for row in rows]


def get_project_asset_record(project_id, asset_id):
    with _connection() as conn:
        row = _execute(
            conn,
            "SELECT * FROM project_assets WHERE project_id = ? AND asset_id = ?",
            (project_id, asset_id),
        ).fetchone()
    return _as_dict(row)


def count_project_assets(project_id):
    with _connection() as conn:
        row = _execute(
            conn, "SELECT COUNT(*) AS total FROM project_assets WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    return int(row["total"])


def delete_project_asset_record(project_id, asset_id):
    with _connection() as conn:
        cursor = _execute(
            conn, "DELETE FROM project_assets WHERE project_id = ? AND asset_id = ?",
            (project_id, asset_id),
        )
        if cursor.rowcount != 1:
            raise ProjectNotFoundError("Project audio asset was not found.")
    return True
