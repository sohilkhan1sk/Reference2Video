import os
import unittest
from unittest.mock import patch

from app import app


class VideoPricingApiTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_returns_three_server_side_quotes_without_enabling_generation(self):
        with patch.dict(os.environ, {"WAN_PRICING_REGION": "international", "ENABLE_PAID_VIDEO_GENERATION": "false"}):
            response = self.client.get("/api/video-pricing?duration=5")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["model"], "alibaba/wan-v3.0-video")
        self.assertEqual(payload["quotes"]["854x480"]["estimated_cost_usd"], "0.25")
        self.assertEqual(payload["quotes"]["1280x720"]["estimated_cost_usd"], "0.50")
        self.assertEqual(payload["quotes"]["1920x1080"]["estimated_cost_usd"], "1.00")
        self.assertFalse(payload["paid_generation_enabled"])
        self.assertTrue(payload["requires_explicit_approval"])

    def test_global_region_uses_global_list_rates(self):
        with patch.dict(os.environ, {"WAN_PRICING_REGION": "global"}):
            response = self.client.get("/api/video-pricing?duration=10")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["quotes"]["1280x720"]["estimated_cost_usd"],
            "0.83",
        )

    def test_rejects_duration_outside_model_limit(self):
        for duration in ("1", "31", "abc"):
            with self.subTest(duration=duration):
                response = self.client.get("/api/video-pricing", query_string={"duration": duration})
                self.assertEqual(response.status_code, 400)

    def test_existing_generation_cost_helper_uses_same_estimator(self):
        from app import estimate_video_cost
        with patch.dict(os.environ, {"WAN_PRICING_REGION": "international"}):
            rate, total = estimate_video_cost(5, "1280x720")
        self.assertEqual(rate, 0.1)
        self.assertEqual(total, 0.5)


if __name__ == "__main__":
    unittest.main()
