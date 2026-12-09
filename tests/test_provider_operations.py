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


    def test_identical_replay_does_not_reset_status_or_submission_time(self):
        operation = {"id": "accepted-task"}
        first = provider_operations.save_provider_operation(
            "job-1", "gateway", "model", operation
        )
        completed = provider_operations.record_provider_check("job-1", "COMPLETED")
        replay = provider_operations.save_provider_operation(
            "job-1", "gateway", "model", operation
        )
        self.assertEqual(replay["provider_status"], "COMPLETED")
        self.assertEqual(replay["submitted_at"], first["submitted_at"])
        self.assertEqual(replay["last_checked_at"], completed["last_checked_at"])

    def test_different_operation_cannot_overwrite_existing_operation(self):
        original = {"id": "accepted-task"}
        provider_operations.save_provider_operation(
            "job-1", "gateway", "model", original
        )
        with self.assertRaisesRegex(ValueError, "different provider operation"):
            provider_operations.save_provider_operation(
                "job-1", "gateway", "model", {"id": "replacement-task"}
            )
        saved = provider_operations.get_provider_operation("job-1")
        self.assertEqual(saved["operation"], original)

if __name__ == "__main__":
    unittest.main()
