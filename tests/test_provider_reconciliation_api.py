import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
import job_store
import provider_operations


class ProviderReconciliationApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.backend_patch = patch.object(job_store, "_BACKEND", "sqlite")
        self.path_patch = patch.object(
            job_store, "_SQLITE_PATH", Path(self.temp.name) / "api.sqlite3"
        )
        self.backend_patch.start()
        self.path_patch.start()
        self.env_patch = patch.dict(os.environ, {
            "VIDEO_GENERATION_ACCESS_TOKEN": "test-owner-token",
            "AI_GATEWAY_API_KEY": "test-gateway-key",
        })
        self.env_patch.start()
        job_store.init_job_store()
        provider_operations.init_provider_operations()
        self.client = app_module.app.test_client()
        self.job_id = "a" * 32
        job_store.create_video_job(
            self.job_id,
            status="SUBMISSION_UNKNOWN",
            message="Provider submission outcome unknown",
            provider="Vercel AI Gateway / Alibaba Cloud",
            model="alibaba/wan-v3.0-video",
            created_at=1,
        )

    def tearDown(self):
        self.env_patch.stop()
        self.path_patch.stop()
        self.backend_patch.stop()
        self.temp.cleanup()

    def headers(self):
        return {"X-Owner-Token": "test-owner-token"}

    def save_operation(self):
        provider_operations.save_provider_operation(
            self.job_id,
            "Vercel AI Gateway / Alibaba Cloud",
            "alibaba/wan-v3.0-video",
            {"id": "opaque-operation"},
        )

    def test_requires_owner_token(self):
        response = self.client.post(
            f"/api/generation-requests/{self.job_id}/reconcile"
        )
        self.assertEqual(response.status_code, 403)

    def test_rejects_invalid_job_id(self):
        response = self.client.post(
            "/api/generation-requests/not-valid/reconcile",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 400)

    def test_missing_job_is_not_found(self):
        response = self.client.post(
            f"/api/generation-requests/{'b' * 32}/reconcile",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 404)

    def test_missing_provider_operation_does_not_resubmit(self):
        response = self.client.post(
            f"/api/generation-requests/{self.job_id}/reconcile",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["status"], "SUBMISSION_UNKNOWN")

    @patch.object(app_module, "reconcile_provider_operation")
    def test_existing_operation_is_polled_and_running_status_returned(self, reconcile):
        self.save_operation()

        def mark_running(job_id, **kwargs):
            job_store.update_video_job(
                job_id, status="PROCESSING",
                message="Provider confirms that the approved video is still generating.",
                error=None,
            )
            return {"job_id": job_id, "status": "RUNNING", "reused": False}

        reconcile.side_effect = mark_running
        response = self.client.post(
            f"/api/generation-requests/{self.job_id}/reconcile",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "RUNNING")
        reconcile.assert_called_once()
        self.assertEqual(reconcile.call_args.args[0], self.job_id)
        self.assertEqual(reconcile.call_args.kwargs["timeout_seconds"], 180)

    @patch.object(app_module, "reconcile_provider_operation")
    def test_poll_error_is_reported_without_paid_retry(self, reconcile):
        self.save_operation()
        reconcile.side_effect = RuntimeError("temporary provider status outage")
        response = self.client.post(
            f"/api/generation-requests/{self.job_id}/reconcile",
            headers=self.headers(),
        )
        self.assertEqual(response.status_code, 503)
        self.assertIn("No new generation was submitted", response.get_json()["error"])
        reconcile.assert_called_once()


if __name__ == "__main__":
    unittest.main()
