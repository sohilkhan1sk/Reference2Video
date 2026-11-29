import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import job_store


class ProjectApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.backend_patch = patch.object(job_store, "_BACKEND", "sqlite")
        self.path_patch = patch.object(job_store, "_SQLITE_PATH", Path(self.tempdir.name) / "api.sqlite3")
        self.token_patch = patch.dict(os.environ, {"VIDEO_GENERATION_ACCESS_TOKEN": "test-owner-token"})
        self.backend_patch.start()
        self.path_patch.start()
        self.token_patch.start()
        import app as app_module
        self.app_module = app_module
        job_store.init_job_store()
        self.client = app_module.app.test_client()

    def tearDown(self):
        self.token_patch.stop()
        self.path_patch.stop()
        self.backend_patch.stop()
        self.tempdir.cleanup()

    def headers(self):
        return {"X-Owner-Token": "test-owner-token"}

    def project(self):
        return {
            "schema_version": 1,
            "project_id": "r2v-api-1",
            "name": "API project",
            "created_at": 1760000000000,
            "updated_at": 1760000000000,
            "state": {
                "storyboard": {"ideas": [{"title": "Concept", "scenes": [{"time": "0-5"}]}]},
                "selected_idea": 0,
                "assembly": {"queue": [], "edits_by_id": {}},
                "audio": {"sfx": []},
                "subtitles": {"cues": []}
            }
        }

    def test_owner_token_is_required(self):
        response = self.client.get("/api/projects")
        self.assertEqual(response.status_code, 403)

    def test_create_list_open_conflict_update_and_delete(self):
        response = self.client.put(
            "/api/projects/r2v-api-1",
            headers=self.headers(),
            json={"project": self.project(), "expected_revision": 0},
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["revision"], 1)

        listing = self.client.get("/api/projects", headers=self.headers())
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.get_json()["projects"][0]["project_id"], "r2v-api-1")

        opened = self.client.get("/api/projects/r2v-api-1", headers=self.headers())
        self.assertEqual(opened.status_code, 200)
        self.assertEqual(opened.get_json()["project"]["name"], "API project")

        conflict = self.client.put(
            "/api/projects/r2v-api-1",
            headers=self.headers(),
            json={"project": self.project(), "expected_revision": 0},
        )
        self.assertEqual(conflict.status_code, 409)

        updated_project = self.project()
        updated_project["name"] = "Updated project"
        updated = self.client.put(
            "/api/projects/r2v-api-1",
            headers=self.headers(),
            json={"project": updated_project, "expected_revision": 1},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.get_json()["revision"], 2)

        removed = self.client.delete(
            "/api/projects/r2v-api-1",
            headers=self.headers(),
            json={"expected_revision": 2},
        )
        self.assertEqual(removed.status_code, 200)
        missing = self.client.get("/api/projects/r2v-api-1", headers=self.headers())
        self.assertEqual(missing.status_code, 404)

    def test_invalid_project_payload_is_rejected(self):
        payload = self.project()
        payload["project_id"] = "some-other-id"
        response = self.client.put(
            "/api/projects/r2v-api-1",
            headers=self.headers(),
            json={"project": payload, "expected_revision": 0},
        )
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
