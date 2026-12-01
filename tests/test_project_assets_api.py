import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("VIDEO_GENERATION_ACCESS_TOKEN", "test-owner-token")

import app as app_module
import job_store
from project_library import serialize_project_payload


def sample_project(project_id):
    return {
        "schema_version": 1,
        "project_id": project_id,
        "name": "Audio asset test",
        "created_at": 1760000000000,
        "state": {
            "storyboard": {"ideas": [{"title": "Test", "scenes": []}]},
            "selected_idea": 0,
            "assembly": {"aspect_ratio": "16:9", "queue": [], "edits_by_id": {}},
            "audio": {
                "voiceover": {"file_name": "voice.wav", "asset_id": ""},
                "music": {"file_name": "", "asset_id": ""},
                "sfx": [],
            },
            "subtitles": {"enabled": False, "cues": []},
        },
    }


class ProjectAudioAssetApiTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.backend_patch = patch.object(job_store, "_BACKEND", "sqlite")
        self.path_patch = patch.object(
            job_store, "_SQLITE_PATH", Path(self.tempdir.name) / "assets.sqlite3"
        )
        self.backend_patch.start()
        self.path_patch.start()
        job_store.init_job_store()
        self.project_id = "r2v-audio-project"
        project = sample_project(self.project_id)
        job_store.save_project_record(
            self.project_id, project["name"],
            serialize_project_payload(project, self.project_id), 0
        )
        self.client = app_module.app.test_client()
        self.headers = {"X-Owner-Token": "test-owner-token"}
        self.storage_patch = patch.object(app_module, "media_storage_configured", return_value=True)
        self.backend_name_patch = patch.object(app_module, "media_storage_backend", return_value="s3")
        self.upload_patch = patch.object(
            app_module, "upload_project_asset_file",
            return_value="s3://private-bucket/reference2video/projects/r2v-audio-project/assets/fake.wav"
        )
        self.read_patch = patch.object(app_module, "read_project_asset_bytes", return_value=b"restored-audio")
        self.delete_patch = patch.object(app_module, "delete_project_asset_object", return_value=True)
        for item in (self.storage_patch, self.backend_name_patch, self.upload_patch, self.read_patch, self.delete_patch):
            item.start()

    def tearDown(self):
        for item in (self.storage_patch, self.backend_name_patch, self.upload_patch, self.read_patch, self.delete_patch):
            item.stop()
        self.path_patch.stop()
        self.backend_patch.stop()
        self.tempdir.cleanup()

    def upload_voiceover(self):
        return self.client.post(
            f"/api/projects/{self.project_id}/assets",
            headers=self.headers,
            data={
                "kind": "voiceover",
                "slot": "main",
                "file": (io.BytesIO(b"test-audio-bytes"), "voice.wav"),
            },
            content_type="multipart/form-data",
        )

    def test_owner_token_is_required_for_asset_operations(self):
        response = self.client.get(f"/api/projects/{self.project_id}/assets")
        self.assertEqual(response.status_code, 403)

    def test_upload_list_and_download_private_audio_asset(self):
        uploaded = self.upload_voiceover()
        self.assertEqual(uploaded.status_code, 201)
        asset = uploaded.get_json()["asset"]
        self.assertEqual(asset["kind"], "voiceover")
        self.assertEqual(asset["file_name"], "voice.wav")
        self.assertGreater(asset["size_bytes"], 0)

        listed = self.client.get(
            f"/api/projects/{self.project_id}/assets", headers=self.headers
        )
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.get_json()["assets"]), 1)

        downloaded = self.client.get(
            f"/api/projects/{self.project_id}/assets/{asset['asset_id']}/file",
            headers=self.headers,
        )
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data, b"restored-audio")
        self.assertEqual(downloaded.headers["Cache-Control"], "no-store")

    def test_rejects_unsupported_audio_extension_and_missing_storage(self):
        bad_file = self.client.post(
            f"/api/projects/{self.project_id}/assets",
            headers=self.headers,
            data={"kind": "voiceover", "slot": "main", "file": (io.BytesIO(b"x"), "voice.exe")},
            content_type="multipart/form-data",
        )
        self.assertEqual(bad_file.status_code, 400)

        with patch.object(app_module, "media_storage_configured", return_value=False):
            no_storage = self.upload_voiceover()
        self.assertEqual(no_storage.status_code, 503)

    def test_asset_references_are_validated_and_deletion_is_separate(self):
        uploaded = self.upload_voiceover()
        self.assertEqual(uploaded.status_code, 201)
        asset_id = uploaded.get_json()["asset"]["asset_id"]

        project = sample_project(self.project_id)
        project["state"]["audio"]["voiceover"]["asset_id"] = asset_id
        record = job_store.save_project_record(
            self.project_id, project["name"],
            serialize_project_payload(project, self.project_id), 1
        )
        self.assertEqual(record["revision"], 2)

        deleted_in_use = self.client.delete(
            f"/api/projects/{self.project_id}/assets/{asset_id}",
            headers=self.headers,
        )
        self.assertEqual(deleted_in_use.status_code, 409)
        deleted_project = self.client.delete(
            f"/api/projects/{self.project_id}",
            headers=self.headers,
            json={"expected_revision": 2},
        )
        self.assertEqual(deleted_project.status_code, 409)

        project["state"]["audio"]["voiceover"]["asset_id"] = ""
        record = job_store.save_project_record(
            self.project_id, project["name"],
            serialize_project_payload(project, self.project_id), 2
        )
        self.assertEqual(record["revision"], 3)
        deleted_asset = self.client.delete(
            f"/api/projects/{self.project_id}/assets/{asset_id}",
            headers=self.headers,
        )
        self.assertEqual(deleted_asset.status_code, 200)
        deleted_project = self.client.delete(
            f"/api/projects/{self.project_id}",
            headers=self.headers,
            json={"expected_revision": 3},
        )
        self.assertEqual(deleted_project.status_code, 200)

    def test_cloud_project_save_rejects_asset_from_another_project_or_missing_id(self):
        project = sample_project(self.project_id)
        project["state"]["audio"]["voiceover"]["asset_id"] = "missing-asset"
        response = self.client.put(
            f"/api/projects/{self.project_id}",
            headers=self.headers,
            json={"project": project, "expected_revision": 1},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("asset reference", response.get_json()["error"].lower())


    def test_assembly_uses_saved_project_cloud_audio_without_browser_upload(self):
        uploaded = self.upload_voiceover()
        self.assertEqual(uploaded.status_code, 201)
        asset_id = uploaded.get_json()["asset"]["asset_id"]
        project = sample_project(self.project_id)
        project["state"]["audio"]["voiceover"]["asset_id"] = asset_id
        job_store.save_project_record(
            self.project_id, project["name"],
            serialize_project_payload(project, self.project_id), 1
        )

        source_job_id = "a" * 32
        source_job = {
            "status": "COMPLETED",
            "duration": 5,
            "actual_duration_seconds": 5,
            "video_url": "s3://private-bucket/reference2video/clips/" + source_job_id + ".mp4",
        }
        captured = {}

        class CapturingThread:
            def __init__(self, target, args=(), daemon=False):
                captured["args"] = args
                captured["target"] = target

            def start(self):
                captured["started"] = True

        with tempfile.TemporaryDirectory() as folder:
            generated = Path(folder) / "generated"
            with patch.object(app_module, "GENERATED_DIR", generated), \
                 patch.object(app_module, "get_video_job_record", return_value=source_job), \
                 patch.object(app_module, "object_exists", return_value=True), \
                 patch.object(app_module, "media_storage_configured", return_value=True), \
                 patch.object(app_module.threading, "Thread", CapturingThread):
                response = self.client.post(
                    "/api/assemble",
                    headers=self.headers,
                    data={
                        "project_id": self.project_id,
                        "cloud_audio_assets": json.dumps({"voiceover": asset_id}),
                        "job_ids": json.dumps([source_job_id]),
                        "scene_edits": json.dumps([{
                            "trim_start_seconds": 0,
                            "trim_end_seconds": 0,
                            "transition_after": "cut",
                            "transition_duration_seconds": 0.5,
                        }]),
                        "aspect_ratio": "16:9",
                        "sound_effects": "[]",
                    },
                    content_type="multipart/form-data",
                )

        self.assertEqual(response.status_code, 202, response.get_json())
        payload = response.get_json()
        self.assertTrue(payload["has_voiceover"])
        self.assertEqual(payload["cloud_audio_assets_used"], 1)
        self.assertTrue(captured.get("started"))
        self.assertIsNone(captured["args"][3])
        self.assertEqual(captured["args"][-1]["voiceover"]["asset_id"], asset_id)

    def test_assembly_rejects_cloud_asset_not_linked_to_saved_project(self):
        uploaded = self.upload_voiceover()
        self.assertEqual(uploaded.status_code, 201)
        asset_id = uploaded.get_json()["asset"]["asset_id"]
        response = self.client.post(
            "/api/assemble",
            headers=self.headers,
            data={
                "project_id": self.project_id,
                "cloud_audio_assets": json.dumps({"voiceover": asset_id}),
                "job_ids": json.dumps(["a" * 32]),
                "aspect_ratio": "16:9",
                "sound_effects": "[]",
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("saved cloud project", response.get_json()["error"].lower())

if __name__ == "__main__":
    unittest.main()
