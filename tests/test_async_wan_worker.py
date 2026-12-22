import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app as app_module


class AsyncWanWorkerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.generated = Path(self.temp.name)
        self.job_id = "a" * 32

    def tearDown(self):
        self.temp.cleanup()

    @patch.object(app_module, "ensure_video_sdk")
    @patch.object(app_module, "submit_provider_operation")
    @patch.object(app_module, "reconcile_provider_operation")
    @patch.object(app_module, "update_video_job")
    @patch.object(app_module, "probe_media", return_value={"actual_duration_seconds": 5.0})
    @patch.object(app_module, "ensure_ffprobe", return_value="/usr/bin/ffprobe")
    @patch.object(app_module, "media_storage_configured", return_value=False)
    @patch.object(app_module, "time")
    @patch.object(app_module, "shutil")
    def test_submits_once_then_polls_saved_operation_until_mp4_ready(
        self, shutil_mock, time_mock, storage_configured, ffprobe,
        probe, update, reconcile, submit, ensure_sdk
    ):
        time_mock.monotonic.side_effect = [100.0, 101.0, 102.0, 103.0]
        time_mock.sleep.return_value = None
        shutil_mock.which.return_value = "/usr/bin/node"
        app_module.GENERATED_DIR = self.generated
        script = app_module.ROOT / "scripts" / "wan-async.mjs"
        self.assertTrue(script.is_file())

        def complete_on_second_poll(*args, **kwargs):
            if reconcile.call_count == 1:
                return {"status": "RUNNING"}
            (self.generated / f"{self.job_id}.mp4").write_bytes(b"x" * 2048)
            return {"status": "COMPLETED"}

        reconcile.side_effect = complete_on_second_poll
        submit.return_value = {"status": "RUNNING", "operation_saved": True}

        app_module.run_video_job(self.job_id, "Approved scene", 5, "9:16", "1280x720")

        submit.assert_called_once()
        self.assertEqual(reconcile.call_count, 2)
        self.assertEqual(reconcile.call_args.kwargs["timeout_seconds"], 180)
        self.assertEqual(update.call_args.kwargs["status"], "COMPLETED")
        self.assertEqual(update.call_args.kwargs["video_url"], f"/api/generated/{self.job_id}")

    @patch.object(app_module, "ensure_video_sdk")
    @patch.object(app_module, "submit_provider_operation", side_effect=RuntimeError("uncertain submission"))
    @patch.object(app_module, "get_video_job_record", return_value={"status": "SUBMISSION_UNKNOWN"})
    @patch.object(app_module, "update_video_job")
    def test_ambiguous_submit_is_not_overwritten_as_failed(
        self, update, get_job, submit, ensure_sdk
    ):
        app_module.run_video_job(self.job_id, "Approved scene", 5, "9:16", "1280x720")
        submit.assert_called_once()
        # The worker may publish a harmless progress message before submitting.
        # It must not overwrite the submission service's uncertain state with a
        # terminal FAILED/COMPLETED result when the upstream outcome is unknown.
        terminal_updates = [
            call for call in update.call_args_list
            if call.kwargs.get("status") in {"FAILED", "COMPLETED"}
        ]
        self.assertEqual(terminal_updates, [])

    @patch.object(app_module, "ensure_video_sdk")
    @patch.object(app_module, "submit_provider_operation")
    @patch.object(app_module, "reconcile_provider_operation")
    @patch.object(app_module, "update_video_job")
    @patch.object(app_module, "get_video_job_record", return_value={"status": "SUBMISSION_UNKNOWN"})
    @patch.object(app_module, "time")
    @patch.object(app_module, "shutil")
    def test_poll_error_does_not_trigger_second_submission(
        self, shutil_mock, time_mock, get_job, update, reconcile, submit, ensure_sdk
    ):
        time_mock.monotonic.side_effect = [10.0, 11.0, 12.0]
        time_mock.sleep.return_value = None
        shutil_mock.which.return_value = "/usr/bin/node"
        app_module.GENERATED_DIR = self.generated
        reconcile.side_effect = [RuntimeError("temporary status outage"), {"status": "FAILED"}]

        app_module.run_video_job(self.job_id, "Approved scene", 5, "9:16", "1280x720")

        submit.assert_called_once()
        self.assertEqual(reconcile.call_count, 2)


if __name__ == "__main__":
    unittest.main()
