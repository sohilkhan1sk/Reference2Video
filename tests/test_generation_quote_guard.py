import os
import unittest
from unittest.mock import patch

from app import app


class GenerationQuoteGuardTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def _payload(self, quote):
        return {
            "request_id": "a" * 32,
            "prompt": "A cinematic original scene, slow dolly-in.",
            "duration": 5,
            "aspect_ratio": "9:16",
            "resolution": "1280x720",
            "approved": True,
            "owner_token": "test-owner-token",
            "approved_quote": quote,
        }

    def test_missing_quote_is_rejected_before_job_creation(self):
        env = {
            "ENABLE_PAID_VIDEO_GENERATION": "true",
            "VIDEO_GENERATION_ACCESS_TOKEN": "test-owner-token",
            "AI_GATEWAY_API_KEY": "test-key",
            "WAN_PRICING_REGION": "international",
        }
        with patch.dict(os.environ, env):
            response = self.client.post("/api/generate", json=self._payload(None))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["code"], "stale_quote")
        self.assertEqual(
            response.get_json()["current_quote"]["estimated_cost_usd"], "0.50"
        )

    def test_quote_from_another_region_is_rejected(self):
        env = {
            "ENABLE_PAID_VIDEO_GENERATION": "true",
            "VIDEO_GENERATION_ACCESS_TOKEN": "test-owner-token",
            "AI_GATEWAY_API_KEY": "test-key",
            "WAN_PRICING_REGION": "international",
        }
        quote = {
            "pricing_region": "global",
            "duration_seconds": 5,
            "resolution": "1280x720",
            "estimated_cost_usd": "0.41",
        }
        with patch.dict(os.environ, env):
            response = self.client.post("/api/generate", json=self._payload(quote))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["code"], "stale_quote")

    def test_matching_quote_passes_quote_guard_without_starting_thread(self):
        env = {
            "ENABLE_PAID_VIDEO_GENERATION": "true",
            "VIDEO_GENERATION_ACCESS_TOKEN": "test-owner-token",
            "AI_GATEWAY_API_KEY": "test-key",
            "WAN_PRICING_REGION": "international",
        }
        quote = {
            "pricing_region": "international",
            "duration_seconds": 5,
            "resolution": "1280x720",
            "estimated_cost_usd": "0.50",
        }
        # Stop at the job-store boundary: this proves the quote guard accepts the
        # exact quote without launching the background provider worker.
        with patch.dict(os.environ, env), patch("app.create_video_job_once", return_value=(False, "b" * 32)):
            response = self.client.post("/api/generate", json=self._payload(quote))
        self.assertNotEqual(response.status_code, 409)
        self.assertNotEqual(response.get_json().get("code"), "stale_quote")


if __name__ == "__main__":
    unittest.main()
