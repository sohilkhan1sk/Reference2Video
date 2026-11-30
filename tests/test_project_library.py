import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import job_store
from project_library import (
    MAX_PROJECT_BYTES,
    ProjectPayloadError,
    is_valid_project_id,
    normalize_project_payload,
    parse_project_payload,
    serialize_project_payload,
)


def sample_project(project_id="r2v-test-1"):
    return {
        "schema_version": 1,
        "project_id": project_id,
        "name": "Test project",
        "created_at": 1760000000000,
        "updated_at": 1760000000000,
        "state": {
            "reference_file_name": "reference.mp4",
            "storyboard": {
                "ideas": [{
                    "title": "Concept",
                    "scenes": [{"time": "00:00-00:05", "video_prompt": "A sunrise"}]
                }]
            },
            "selected_idea": 0,
            "assembly": {"aspect_ratio": "16:9", "queue": ["clip_1"], "edits_by_id": {}},
            "audio": {"voiceover": {"file_name": "voice.wav"}, "music": {}, "sfx": []},
            "subtitles": {"enabled": True, "cues": [{"id": "c1", "start": 0, "end": 2, "text": "Hello"}]}
        }
    }


class ProjectPayloadTests(unittest.TestCase):
    def test_round_trip_and_secret_key_removal(self):
        project = sample_project()
        project["state"]["owner_token"] = "must-not-be-stored"
        project["state"]["storyboard"]["ideas"][0]["api_key"] = "also-secret"
        serialized = serialize_project_payload(project, "r2v-test-1")
        self.assertNotIn("must-not-be-stored", serialized)
        self.assertNotIn("also-secret", serialized)
        stored_updated_at = __import__("json").loads(serialized)["updated_at"]
        restored = parse_project_payload(serialized, "r2v-test-1")
        self.assertEqual(restored["updated_at"], stored_updated_at)
        self.assertEqual(restored["project_id"], "r2v-test-1")
        self.assertEqual(restored["state"]["storyboard"]["ideas"][0]["title"], "Concept")

    def test_rejects_project_id_mismatch(self):
        with self.assertRaises(ProjectPayloadError):
            normalize_project_payload(sample_project(), "different-id")

    def test_rejects_unsupported_schema(self):
        project = sample_project()
        project["schema_version"] = 2
        with self.assertRaises(ProjectPayloadError):
            normalize_project_payload(project, "r2v-test-1")

    def test_rejects_invalid_clip_reference(self):
        project = sample_project()
        project["state"]["assembly"]["queue"] = ["../private"]
        with self.assertRaises(ProjectPayloadError):
            normalize_project_payload(project, "r2v-test-1")

    def test_rejects_invalid_subtitle_timing(self):
        project = sample_project()
        project["state"]["subtitles"]["cues"][0]["end"] = 0
        with self.assertRaises(ProjectPayloadError):
            normalize_project_payload(project, "r2v-test-1")

    def test_rejects_oversized_project(self):
        project = sample_project()
        project["state"]["storyboard"]["large_text"] = "x" * (MAX_PROJECT_BYTES + 1)
        with self.assertRaises(ProjectPayloadError):
            serialize_project_payload(project, "r2v-test-1")

    def test_project_ids_are_strict(self):
        self.assertTrue(is_valid_project_id("r2v-123_ABC"))
        self.assertFalse(is_valid_project_id("../r2v"))
        self.assertFalse(is_valid_project_id("x" * 101))

    def test_rejects_malformed_cloud_audio_asset_references(self):
        project = sample_project()
        project["state"]["audio"]["voiceover"]["asset_id"] = "../private"
        with self.assertRaises(ProjectPayloadError):
            normalize_project_payload(project, "r2v-test-1")


class ProjectRecordStoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.backend_patch = patch.object(job_store, "_BACKEND", "sqlite")
        self.path_patch = patch.object(job_store, "_SQLITE_PATH", Path(self.tempdir.name) / "projects.sqlite3")
        self.backend_patch.start()
        self.path_patch.start()
        job_store.init_job_store()

    def tearDown(self):
        self.path_patch.stop()
        self.backend_patch.stop()
        self.tempdir.cleanup()

    def test_project_audio_assets_are_separate_and_block_project_delete_until_removed(self):
        job_store.save_project_record("r2v-assets", "Assets", "{}", 0)
        asset = job_store.save_project_asset_record(
            "asset-123", "r2v-assets", "voiceover", "main",
            "voice.wav", "audio/wav", 128, "s3://bucket/prefix/projects/r2v-assets/assets/asset-123.wav"
        )
        self.assertEqual(asset["asset_id"], "asset-123")
        self.assertEqual(job_store.count_project_assets("r2v-assets"), 1)
        self.assertEqual(len(job_store.list_project_asset_records("r2v-assets")), 1)
        self.assertEqual(
            job_store.get_project_asset_record("r2v-assets", "asset-123")["kind"],
            "voiceover",
        )
        with self.assertRaises(job_store.ProjectHasAssetsError):
            job_store.delete_project_record("r2v-assets", 1)
        self.assertTrue(job_store.delete_project_asset_record("r2v-assets", "asset-123"))
        self.assertEqual(job_store.count_project_assets("r2v-assets"), 0)
        self.assertTrue(job_store.delete_project_record("r2v-assets", 1))

    def test_create_update_conflict_list_and_delete(self):
        first = job_store.save_project_record("r2v-test-1", "Test", '{"schema_version":1}', 0)
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["name"], "Test")
        self.assertEqual(len(job_store.list_project_records()), 1)

        second = job_store.save_project_record("r2v-test-1", "Renamed", '{"schema_version":1}', 1)
        self.assertEqual(second["revision"], 2)
        self.assertEqual(second["name"], "Renamed")

        with self.assertRaises(job_store.ProjectRevisionConflict):
            job_store.save_project_record("r2v-test-1", "Stale", "{}", 1)
        with self.assertRaises(job_store.ProjectRevisionConflict):
            job_store.delete_project_record("r2v-test-1", 1)

        self.assertTrue(job_store.delete_project_record("r2v-test-1", 2))
        self.assertIsNone(job_store.get_project_record("r2v-test-1"))
        with self.assertRaises(job_store.ProjectNotFoundError):
            job_store.delete_project_record("r2v-test-1", 2)


if __name__ == "__main__":
    unittest.main()
