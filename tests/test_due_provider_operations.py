import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import job_store
import provider_operations


class DueProviderOperationsTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.backend = patch.object(job_store, "_BACKEND", "sqlite")
        self.path = patch.object(job_store, "_SQLITE_PATH", Path(self.tempdir.name) / "db.sqlite")
        self.backend.start()
        self.path.start()
        job_store.init_job_store()
        provider_operations.init_provider_operations()

    def tearDown(self):
        self.path.stop()
        self.backend.stop()
        self.tempdir.cleanup()

    def _job(self, job_id, submitted_at=None, status="RUNNING", last_checked_at=None):
        job_store.create_video_job(job_id, provider="gateway", model="wan", status="PROCESSING")
        now = time.time()
        with job_store._connection() as conn:
            job_store._execute(conn, """INSERT INTO provider_operations
                (job_id, provider, model, operation_json, submitted_at,
                 last_checked_at, provider_status, last_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL)""",
                (job_id, "gateway", "wan", '{"id":"' + job_id + '" }',
                 submitted_at if submitted_at is not None else now - 3600,
                 last_checked_at, status))

    def test_lists_due_running_and_unknown_only(self):
        self._job("running")
        self._job("unknown", status="UNKNOWN")
        self._job("completed", status="COMPLETED")
        self._job("failed", status="FAILED")
        ids = {row["job_id"] for row in provider_operations.list_due_provider_operations()}
        self.assertEqual(ids, {"running", "unknown"})

    def test_skips_recently_checked_and_expired_operations(self):
        now = time.time()
        self._job("recent-check", last_checked_at=now - 5)
        self._job("expired", submitted_at=now - 90000)
        self._job("due", last_checked_at=now - 120)
        ids = {row["job_id"] for row in provider_operations.list_due_provider_operations()}
        self.assertEqual(ids, {"due"})

    def test_rejects_invalid_limits(self):
        for kwargs in ({"limit": 0}, {"limit": 51}, {"older_than_seconds": -1}, {"max_age_seconds": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                provider_operations.list_due_provider_operations(**kwargs)


if __name__ == "__main__":
    unittest.main()
