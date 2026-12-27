import unittest
from unittest.mock import patch

import provider_media_validation as validation


class RecoveredMediaValidationTests(unittest.TestCase):
    @patch.object(validation, "probe_media")
    def test_returns_measured_metadata_for_matching_landscape_clip(self, probe):
        measured = {
            "actual_duration_seconds": 5.0,
            "actual_width": 1280,
            "actual_height": 720,
            "actual_frame_rate": 30.0,
            "actual_video_codec": "h264",
            "actual_has_audio": True,
        }
        probe.return_value = measured
        result, warning = validation.inspect_recovered_video("clip.mp4", "16:9")
        self.assertEqual(result, measured)
        self.assertIsNone(warning)

    @patch.object(validation, "probe_media")
    def test_flags_wrong_orientation_without_discarding_clip(self, probe):
        probe.return_value = {
            "actual_duration_seconds": 5.0,
            "actual_width": 1280,
            "actual_height": 720,
            "actual_frame_rate": 30.0,
            "actual_video_codec": "h264",
            "actual_has_audio": False,
        }
        result, warning = validation.inspect_recovered_video("clip.mp4", "9:16")
        self.assertEqual(result["actual_width"], 1280)
        self.assertIn("do not match", warning)

    @patch.object(validation, "probe_media", side_effect=RuntimeError("ffprobe unavailable"))
    def test_probe_failure_is_reported_as_warning(self, probe):
        result, warning = validation.inspect_recovered_video("clip.mp4", "16:9")
        self.assertEqual(result, {})
        self.assertIn("ffprobe unavailable", warning)


if __name__ == "__main__":
    unittest.main()
