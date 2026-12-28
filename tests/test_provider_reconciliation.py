import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import provider_reconciliation as reconciliation


class ProviderReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.generated = Path(self.temp.name)
        self.saved = {
            "provider_status": "RUNNING",
            "model": "alibaba/wan-v3.0-video",
            "operation": {"id": "opaque-task"},
        }

    def tearDown(self):
        self.temp.cleanup()

    def run_poll(self, status, output_bytes=0):
        def runner(args, **kwargs):
            output_path = Path(args[-1])
            if output_bytes:
                output_path.write_bytes(b"x" * output_bytes)
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"status": status}), stderr=""
            )
        return runner

    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    def test_running_poll_does_not_resubmit(self, update, record, get):
        get.return_value = self.saved
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            runner=self.run_poll("RUNNING"),
        )
        self.assertEqual(result["status"], "RUNNING")
        record.assert_called_once_with("job-1", "RUNNING")
        self.assertEqual(update.call_args.kwargs["status"], "PROCESSING")

    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    @patch.object(reconciliation, "media_storage_configured", return_value=False)
    def test_completed_poll_keeps_local_clip_without_cloud_storage(self, configured, update, record, get):
        get.return_value = self.saved
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            runner=self.run_poll("COMPLETED", 2048),
        )
        self.assertEqual(result["status"], "COMPLETED")
        self.assertFalse(result["durable"])
        self.assertTrue((self.generated / "job-1.mp4").is_file())
        self.assertEqual(update.call_args.kwargs["video_url"], "/api/generated/job-1")
        record.assert_called_once_with("job-1", "COMPLETED")

    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    @patch.object(reconciliation, "object_exists", return_value=True)
    @patch.object(reconciliation, "upload_video_file", return_value="s3://private-bucket/reference2video/clips/job-1.mp4")
    @patch.object(reconciliation, "media_storage_configured", return_value=True)
    def test_completed_recovery_verifies_private_media_before_completion(self, configured, upload, exists, update, record, get):
        get.return_value = self.saved
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            runner=self.run_poll("COMPLETED", 2048),
        )
        self.assertTrue(result["durable"])
        upload.assert_called_once()
        exists.assert_called_once_with("s3://private-bucket/reference2video/clips/job-1.mp4")
        self.assertEqual(update.call_args.kwargs["video_url"], "s3://private-bucket/reference2video/clips/job-1.mp4")
        self.assertEqual(update.call_args.kwargs["status"], "COMPLETED")
        self.assertFalse((self.generated / "job-1.mp4").exists())
        record.assert_called_once_with("job-1", "COMPLETED")

    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    @patch.object(reconciliation, "upload_video_file", side_effect=RuntimeError("object store unavailable"))
    @patch.object(reconciliation, "media_storage_configured", return_value=True)
    def test_storage_failure_keeps_local_clip_and_completes_with_warning(self, configured, upload, update, record, get):
        get.return_value = self.saved
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            runner=self.run_poll("COMPLETED", 2048),
        )
        self.assertFalse(result["durable"])
        self.assertTrue((self.generated / "job-1.mp4").is_file())
        self.assertEqual(update.call_args.kwargs["status"], "COMPLETED")
        self.assertIn("object store unavailable", update.call_args.kwargs["error"])
        record.assert_called_once_with("job-1", "COMPLETED")


    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    @patch.object(reconciliation, "object_exists", return_value=False)
    @patch.object(reconciliation, "upload_video_file", return_value="s3://private-bucket/reference2video/clips/job-1.mp4")
    @patch.object(reconciliation, "media_storage_configured", return_value=True)
    def test_unverified_cloud_upload_keeps_local_clip(self, configured, upload, exists, update, record, get):
        get.return_value = self.saved
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            runner=self.run_poll("COMPLETED", 2048),
        )
        self.assertFalse(result["durable"])
        self.assertTrue((self.generated / "job-1.mp4").is_file())
        self.assertEqual(update.call_args.kwargs["status"], "COMPLETED")
        self.assertIn("could not be verified", update.call_args.kwargs["error"])
        exists.assert_called_once()
        record.assert_called_once_with("job-1", "COMPLETED")

    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    def test_provider_failure_is_terminal(self, update, record, get):
        get.return_value = self.saved
        def runner(args, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout='{"status":"FAILED","error":"rejected"}',
                stderr="",
            )
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            runner=runner,
        )
        self.assertEqual(result["status"], "FAILED")
        record.assert_called_once_with("job-1", "FAILED", error="rejected")
        self.assertEqual(update.call_args.kwargs["status"], "FAILED")

    @patch.object(reconciliation, "get_provider_operation")
    def test_missing_operation_is_rejected(self, get):
        get.return_value = None
        with self.assertRaises(KeyError):
            reconciliation.reconcile_provider_operation(
                "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
            )

    @patch.object(reconciliation, "get_provider_operation")
    @patch.object(reconciliation, "record_provider_check")
    @patch.object(reconciliation, "update_video_job")
    def test_terminal_operation_is_not_polled_again(self, update, record, get):
        get.return_value = {**self.saved, "provider_status": "COMPLETED"}
        result = reconciliation.reconcile_provider_operation(
            "job-1", generated_dir=self.generated, script_path="wan-async.mjs",
        )
        self.assertTrue(result["reused"])
        record.assert_not_called()
        update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
