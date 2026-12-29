import unittest

from wan_cost_estimator import estimate_wan_cost, estimate_project_cost


class WanCostEstimatorTests(unittest.TestCase):
    def test_text_to_video_bills_output_only(self):
        result = estimate_wan_cost(
            mode="text_to_video", resolution="720p", output_seconds=10
        )
        self.assertEqual(result["billable_seconds"], 10.0)
        self.assertEqual(result["estimated_cost_usd"], "1.00")

    def test_reference_video_bills_input_plus_output(self):
        result = estimate_wan_cost(
            mode="reference_to_video", resolution="720p",
            input_video_seconds=20, output_seconds=10,
        )
        self.assertEqual(result["billable_seconds"], 30.0)
        self.assertEqual(result["estimated_cost_usd"], "3.00")

    def test_global_rate(self):
        result = estimate_wan_cost(
            mode="text_to_video", resolution="720p", output_seconds=10,
            region="global",
        )
        self.assertEqual(result["estimated_cost_usd"], "0.83")

    def test_project_total(self):
        result = estimate_project_cost([
            {"mode": "text_to_video", "resolution": "480p", "output_seconds": 5},
            {"mode": "reference_to_video", "resolution": "720p",
             "input_video_seconds": 10, "output_seconds": 5},
        ])
        self.assertEqual(result["estimated_total_usd"], "1.75")
        self.assertTrue(result["requires_explicit_approval"])

    def test_rejects_over_limit_input_plus_output(self):
        with self.assertRaises(ValueError):
            estimate_wan_cost(
                mode="reference_to_video", resolution="720p",
                input_video_seconds=25, output_seconds=10,
            )

    def test_rejects_input_duration_for_text_mode(self):
        with self.assertRaises(ValueError):
            estimate_wan_cost(
                mode="text_to_video", resolution="720p",
                input_video_seconds=1, output_seconds=5,
            )

    def test_rejects_invalid_duration(self):
        for value in (0, -1, float("inf"), float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                estimate_wan_cost(
                    mode="text_to_video", resolution="720p",
                    output_seconds=value,
                )


if __name__ == "__main__":
    unittest.main()
