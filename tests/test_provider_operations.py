import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import job_store
import provider_operations


class ProviderOperationStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.backend = patch.object(job_store, "_BACKEND", "sqlite")
        self.path = patch.object(job_store, "_SQLITE_PATH", Path(self.tempdir.name) / "db.sqlite")
        self.backend.start()
        self.path.start()
        job_store.init_job_store()
        provider_operations.init_provider_operations()
        job_store.create_video_job("job-1", provider="Vercel AI Gateway", model="alibaba/wan-v3.0-video")

    def tearDown(self):
        self.path.stop()
        self.backend.stop()
        self.tempdir.cleanup()

    def test_startup_migration_is_idempotent(self):
        provider_operations.init_provider_operations()
        provider_operations.init_provider_operations()
        saved = provider_operations.save_provider_operation(
            "job-1", "gateway", "model", {"id": "startup-safe"}
        )
        self.assertEqual(saved["operation"], {"id": "startup-safe"})

    def test_operation_is_persisted_and_reloaded(self):
        operation = {"id": "opaque-task", "pollUrl": "https://gateway.example/status"}
        saved = provider_operations.save_provider_operation(
            "job-1", "Vercel AI Gateway", "alibaba/wan-v3.0-video", operation
        )
        self.assertEqual(saved["operation"], operation)
        self.assertEqual(saved["provider_status"], "RUNNING")
        self.assertIsNotNone(saved["submitted_at"])

    def test_operation_size_is_bounded(self):
        with self.assertRaisesRegex(ValueError, "256 KB"):
            provider_operations.save_provider_operation(
                "job-1", "gateway", "model", {"payload": "x" * 270_000}
            )

    def test_status_updates_are_auditable(self):
        provider_operations.save_provider_operation("job-1", "gateway", "model", {"id": "x"})
        checked = provider_operations.record_provider_check("job-1", "RUNNING")
        self.assertIsNotNone(checked["last_checked_at"])
        self.assertEqual(checked["provider_status"], "RUNNING")

    def test_unknown_job_is_rejected(self):
        with self.assertRaises(KeyError):
            provider_operations.save_provider_operation("missing", "gateway", "model", {"id": "x"})

    def test_identical_replay_preserves_original_status_and_timestamp(self):
        operation = {"id": "opaque-task"}
        first = provider_operations.save_provider_operation(
            "job-1", "gateway", "model", operation
        )
        provider_operations.record_provider_check("job-1", "COMPLETED")
        replay = provider_operations.save_provider_operation(
            "job-1", "gateway", "model", operation
        )
        self.assertEqual(replay["operation"], operation)
        self.assertEqual(replay["provider_status"], "COMPLETED")
        self.assertEqual(replay["submitted_at"], first["submitted_at"])

    def test_conflicting_replay_cannot_replace_original_operation(self):
        original = {"id": "accepted-task"}
        provider_operations.save_provider_operation(
            "job-1", "gateway", "model", original
        )
        with self.assertRaisesRegex(ValueError, "cannot be replaced"):
            provider_operations.save_provider_operation(
                "job-1", "gateway", "model", {"id": "different-task"}
            )
        saved = provider_operations.get_provider_operation("job-1")
        self.assertEqual(saved["operation"], original)

    def test_provider_or_model_change_is_rejected(self):
        provider_operations.save_provider_operation(
            "job-1", "gateway", "model", {"id": "accepted-task"}
        )
        with self.assertRaises(ValueError):
            provider_operations.save_provider_operation(
                "job-1", "other-gateway", "model", {"id": "accepted-task"}
            )

    def test_late_running_poll_cannot_downgrade_completed_operation(self):
        provider_operations.save_provider_operation(
            "job-1", "gateway", "model", {"id": "accepted-task"}
        )
        provider_operations.record_provider_check("job-1", "COMPLETED")
        checked = provider_operations.record_provider_check(
            "job-1", "RUNNING", error="stale response"
        )
        self.assertEqual(checked["provider_status"], "COMPLETED")
        self.assertIsNone(checked["last_error"])
        self.assertIsNotNone(checked["last_checked_at"])

    def test_late_unknown_poll_cannot_downgrade_failed_operation(self):
        provider_operations.save_provider_operation(
            "job-1", "gateway", "model", {"id": "accepted-task"}
        )
        provider_operations.record_provider_check(
            "job-1", "FAILED", error="provider rejected request"
        )
        checked = provider_operations.record_provider_check(
            "job-1", "UNKNOWN", error="temporary status outage"
        )
        self.assertEqual(checked["provider_status"], "FAILED")
        self.assertEqual(checked["last_error"], "provider rejected request")


if __name__ == "__main__":
    unittest.main()
