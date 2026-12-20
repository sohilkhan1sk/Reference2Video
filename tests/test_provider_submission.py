import json
import tempfile
import unittest
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock, patch

import provider_submission


class ProviderSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.script = self.root / "wan-async.mjs"
        self.script.write_text("// mocked by runner", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def call(self, runner):
        return provider_submission.submit_provider_operation(
            "a" * 32,
            prompt="A cinematic original scene",
            duration=5,
            aspect_ratio="9:16",
            resolution="1280x720",
            generated_dir=self.root / "generated",
            script_path=self.script,
            runner=runner,
            env={"AI_GATEWAY_API_KEY": "test-only"},
        )

    @patch.object(provider_submission, "update_video_job")
    @patch.object(provider_submission, "save_provider_operation")
    def test_submits_once_and_persists_operation_before_return(self, save, update):
        runner = Mock(return_value=Mock(
            returncode=0,
            stdout=json.dumps({"status": "RUNNING", "operation": {"id": "op-123"}}),
            stderr="",
        ))
        result = self.call(runner)

        self.assertEqual(result["status"], "RUNNING")
        self.assertTrue(result["operation_saved"])
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0][2], "start")
        save.assert_called_once_with(
            "a" * 32,
            provider_submission.PROVIDER,
            provider_submission.MODEL,
            {"id": "op-123"},
        )
        self.assertEqual(update.call_args.kwargs["status"], "PROCESSING")

    @patch.object(provider_submission, "update_video_job")
    @patch.object(provider_submission, "save_provider_operation")
    def test_timeout_is_quarantined_and_never_retried(self, save, update):
        runner = Mock(side_effect=TimeoutExpired(cmd="node wan-async.mjs", timeout=180))
        with self.assertRaises(TimeoutExpired):
            self.call(runner)

        runner.assert_called_once()
        save.assert_not_called()
        self.assertEqual(update.call_args.kwargs["status"], "SUBMISSION_UNKNOWN")
        self.assertIn("may have accepted", update.call_args.kwargs["error"])

    @patch.object(provider_submission, "update_video_job")
    @patch.object(provider_submission, "save_provider_operation")
    def test_malformed_provider_response_is_unknown_not_failed(self, save, update):
        runner = Mock(return_value=Mock(returncode=0, stdout="not-json", stderr=""))
        with self.assertRaisesRegex(RuntimeError, "non-JSON"):
            self.call(runner)

        runner.assert_called_once()
        save.assert_not_called()
        self.assertEqual(update.call_args.kwargs["status"], "SUBMISSION_UNKNOWN")

    @patch.object(provider_submission, "update_video_job")
    @patch.object(provider_submission, "save_provider_operation")
    def test_operation_persistence_conflict_is_not_overwritten(self, save, update):
        save.side_effect = ValueError("different operation already recorded")
        runner = Mock(return_value=Mock(
            returncode=0,
            stdout=json.dumps({"status": "RUNNING", "operation": {"id": "new-op"}}),
            stderr="",
        ))
        with self.assertRaisesRegex(ValueError, "different operation"):
            self.call(runner)

        runner.assert_called_once()
        self.assertEqual(update.call_args.kwargs["status"], "SUBMISSION_UNKNOWN")
        self.assertEqual(save.call_count, 1)

    def test_invalid_duration_is_rejected_before_provider_call(self):
        runner = Mock()
        with self.assertRaisesRegex(ValueError, "2 to 30"):
            provider_submission.submit_provider_operation(
                "a" * 32,
                prompt="Scene",
                duration=60,
                aspect_ratio="9:16",
                resolution="1280x720",
                generated_dir=self.root / "generated",
                script_path=self.script,
                runner=runner,
            )
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
