"""End-to-end cloud audio -> real FFmpeg -> private S3 MP4 export test.

This test uses Moto's in-process S3 implementation and the real bundled
ffmpeg-static/ffprobe binaries. It never calls Gemini, Wan, AI Gateway or any
other paid provider.
"""
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    import boto3
    from moto import mock_aws
except ImportError:  # Optional test dependency; CI installs requirements-test.txt.
    boto3 = None
    mock_aws = None

os.environ.setdefault("VIDEO_GENERATION_ACCESS_TOKEN", "cloud-audio-e2e-owner-token")

import app as app_module
import job_store
import media_store
from media_probe import probe_media
from project_library import serialize_project_payload


def _node_module_path(expression):
    node = shutil.which("node")
    if not node:
        return None
    try:
        result = subprocess.run(
            [node, "-e", expression],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    candidate = (result.stdout or "").strip()
    return candidate if result.returncode == 0 and candidate and Path(candidate).is_file() else None


def _ffmpeg_path():
    return (
        _node_module_path("process.stdout.write(require('ffmpeg-static') || '')")
        or shutil.which("ffmpeg")
    )


def _ffprobe_path():
    return (
        _node_module_path("process.stdout.write(require('@w6s/ffprobe-static').path || '')")
        or shutil.which("ffprobe")
    )


class CloudAudioRealFfmpegExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if mock_aws is None or boto3 is None:
            raise unittest.SkipTest(
                "Install requirements-test.txt to run the Moto-backed cloud-storage integration test."
            )
        cls.ffmpeg = _ffmpeg_path()
        cls.ffprobe = _ffprobe_path()
        if not cls.ffmpeg or not cls.ffprobe:
            raise unittest.SkipTest(
                "Install npm dependencies (ffmpeg-static and @w6s/ffprobe-static) or provide FFmpeg/ffprobe on PATH."
            )

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.generated = self.root / "generated"
        self.exports = self.root / "exports"
        self.generated.mkdir(parents=True)
        self.exports.mkdir(parents=True)

        self.env_patch = patch.dict(os.environ, {
            "VIDEO_GENERATION_ACCESS_TOKEN": "cloud-audio-e2e-owner-token",
            "S3_BUCKET": "r2v-cloud-audio-e2e",
            "S3_ACCESS_KEY_ID": "moto-access-key",
            "S3_SECRET_ACCESS_KEY": "moto-secret-key",
            "S3_ENDPOINT_URL": "",
            "S3_REGION": "us-east-1",
            "S3_PREFIX": "reference2video-e2e",
            "S3_PRESIGNED_URL_TTL_SECONDS": "900",
        })
        self.env_patch.start()
        self.s3_mock = mock_aws()
        self.s3_mock.start()

        self.backend_patch = patch.object(job_store, "_BACKEND", "sqlite")
        self.db_path_patch = patch.object(
            job_store, "_SQLITE_PATH", self.root / "jobs.sqlite3"
        )
        self.generated_patch = patch.object(app_module, "GENERATED_DIR", self.generated)
        self.exports_patch = patch.object(app_module, "ASSEMBLY_DIR", self.exports)
        self.ffmpeg_patch = patch.object(
            app_module, "ensure_ffmpeg", return_value=self.ffmpeg
        )
        for item in (
            self.backend_patch,
            self.db_path_patch,
            self.generated_patch,
            self.exports_patch,
            self.ffmpeg_patch,
        ):
            item.start()

        job_store.init_job_store()
        self.client = app_module.app.test_client()
        self.headers = {"X-Owner-Token": "cloud-audio-e2e-owner-token"}
        self.bucket = os.environ["S3_BUCKET"]
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=self.bucket)

        self.project_id = "c" * 32
        self.source_job_id = "a" * 32
        self._create_project()

    def tearDown(self):
        for item in (
            self.ffmpeg_patch,
            self.exports_patch,
            self.generated_patch,
            self.db_path_patch,
            self.backend_patch,
        ):
            item.stop()
        self.s3_mock.stop()
        self.env_patch.stop()
        self.tempdir.cleanup()

    def _run_media_command(self, command):
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=90, check=False
        )
        if result.returncode != 0:
            details = (result.stderr or result.stdout or "unknown media-tool error")[-3000:]
            self.fail("Media fixture/export command failed: " + details)

    def _create_project(self):
        project = {
            "schema_version": 1,
            "project_id": self.project_id,
            "name": "Cloud audio FFmpeg integration",
            "created_at": 1760000000000,
            "state": {
                "storyboard": {"ideas": [{"title": "Synthetic test", "scenes": []}]},
                "selected_idea": 0,
                "assembly": {
                    "aspect_ratio": "16:9",
                    "queue": [self.source_job_id],
                    "edits_by_id": {},
                },
                "audio": {
                    "voiceover": {"file_name": "voiceover.wav", "asset_id": ""},
                    "music": {"file_name": "music.wav", "asset_id": ""},
                    "sfx": [{
                        "id": "0",
                        "file_name": "impact.wav",
                        "asset_id": "",
                    }],
                },
                "subtitles": {"enabled": False, "cues": []},
            },
        }
        job_store.save_project_record(
            self.project_id,
            project["name"],
            serialize_project_payload(project, self.project_id),
            0,
        )
        self.project = project

    def _make_audio(self, destination, frequency, duration):
        self._run_media_command([
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i",
            "sine=frequency=" + str(frequency) + ":sample_rate=48000",
            "-t", str(duration), "-c:a", "pcm_s16le", str(destination),
        ])

    def _upload_asset(self, kind, slot, path):
        response = self.client.post(
            "/api/projects/" + self.project_id + "/assets",
            headers=self.headers,
            data={
                "kind": kind,
                "slot": slot,
                "file": (io.BytesIO(path.read_bytes()), path.name),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()["asset"]["asset_id"]

    def _wait_for_assembly(self, assembly_id):
        deadline = time.monotonic() + 60
        record = None
        while time.monotonic() < deadline:
            record = job_store.get_assembly_job_record(assembly_id)
            if record and record.get("status") in {"COMPLETED", "FAILED"}:
                break
            time.sleep(0.1)
        self.assertIsNotNone(record, "Assembly worker did not create a persistent job record.")
        self.assertEqual(
            record.get("status"),
            "COMPLETED",
            "Real FFmpeg assembly failed: " + str(record.get("error") or record.get("message")),
        )
        return record

    def _export_and_verify(self, aspect_ratio, expected_dimensions):
        class InlineAssemblyThread:
            def __init__(self, target, args=(), kwargs=None, daemon=False):
                self.target = target
                self.args = args
                self.kwargs = kwargs or {}

            def start(self):
                # Run the real worker inline so Moto's S3 backend and the test
                # database stay deterministic; boto3's own threads are untouched.
                self.target(*self.args, **self.kwargs)

        with patch.object(
            app_module, "threading",
            SimpleNamespace(Thread=InlineAssemblyThread),
        ):
            response = self.client.post(
                "/api/assemble",
                headers=self.headers,
                data={
                "project_id": self.project_id,
                "job_ids": json.dumps([self.source_job_id]),
                "aspect_ratio": aspect_ratio,
                "scene_edits": json.dumps([{
                    "trim_start_seconds": 0,
                    "trim_end_seconds": 0,
                    "transition_after": "cut",
                    "transition_duration_seconds": 0,
                }]),
                "cloud_audio_assets": json.dumps(self.cloud_asset_ids),
                "sound_effects": json.dumps([{
                    "field_name": "sfx_0",
                    "start_seconds": 0.25,
                    "gain": 0.35,
                }]),
                },
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 202, response.get_json())
        started = response.get_json()
        self.assertEqual(started["cloud_audio_assets_used"], 3)
        self.assertTrue(started["has_voiceover"])
        self.assertTrue(started["has_music"])
        self.assertTrue(started["has_sound_effects"])
        self.assertEqual(started["estimated_cost_usd"], 0)

        record = self._wait_for_assembly(started["assembly_id"])
        self.assertTrue(str(record.get("output_uri") or "").startswith("s3://"))
        self.assertTrue(media_store.object_exists(record["output_uri"]))

        status = self.client.get(
            "/api/assemble/" + started["assembly_id"], headers=self.headers
        )
        self.assertEqual(status.status_code, 200, status.get_json())
        self.assertEqual(status.get_json()["status"], "COMPLETED")
        self.assertTrue(status.get_json()["video_url"])
        self.assertEqual(status.get_json()["storage_backend"], "s3")

        local_export = self.root / ("final-" + aspect_ratio.replace(":", "-") + ".mp4")
        media_store.download_video_file(record["output_uri"], local_export)
        self.assertGreater(local_export.stat().st_size, 1024)

        metadata = probe_media(local_export, self.ffprobe)
        self.assertEqual(
            (metadata["actual_width"], metadata["actual_height"]),
            expected_dimensions,
        )
        self.assertTrue(metadata["actual_has_audio"])

        loudness = subprocess.run(
            [
                self.ffmpeg, "-hide_banner", "-i", str(local_export),
                "-af", "volumedetect", "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        diagnostic = (loudness.stderr or "") + (loudness.stdout or "")
        self.assertIn("mean_volume:", diagnostic)
        self.assertNotIn("mean_volume: -inf", diagnostic)

        work_dir = self.generated / "assembly_work" / started["assembly_id"]
        self.assertFalse(work_dir.exists(), "Temporary cloud audio/clip workspace was not cleaned up.")
        self.assertFalse(
            (self.exports / (started["assembly_id"] + ".mp4")).exists(),
            "Local export should be removed after durable private upload.",
        )
        return started["assembly_id"], metadata

    def test_cloud_voiceover_music_and_sfx_export_real_mp4_in_both_aspect_ratios(self):
        source_video = self.root / "synthetic-scene.mp4"
        self._run_media_command([
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x234567:s=320x180:r=30",
            "-t", "2", "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(source_video),
        ])

        voiceover = self.root / "voiceover.wav"
        music = self.root / "music.wav"
        impact = self.root / "impact.wav"
        self._make_audio(voiceover, 440, 2)
        self._make_audio(music, 220, 2)
        self._make_audio(impact, 880, 0.5)

        voice_id = self._upload_asset("voiceover", "main", voiceover)
        music_id = self._upload_asset("music", "main", music)
        sfx_id = self._upload_asset("sfx", "0", impact)
        self.cloud_asset_ids = {
            "voiceover": voice_id,
            "music": music_id,
            "sfx_0": sfx_id,
        }

        self.project["state"]["audio"]["voiceover"]["asset_id"] = voice_id
        self.project["state"]["audio"]["music"]["asset_id"] = music_id
        self.project["state"]["audio"]["sfx"][0]["asset_id"] = sfx_id
        job_store.save_project_record(
            self.project_id,
            self.project["name"],
            serialize_project_payload(self.project, self.project_id),
            1,
        )

        clip_uri = media_store.upload_video_file(source_video, self.source_job_id)
        job_store.create_video_job(
            self.source_job_id,
            status="COMPLETED",
            message="Synthetic integration fixture",
            provider="test-fixture",
            model="synthetic-video",
            duration=2,
            aspect_ratio="16:9",
            resolution="320x180",
            rate_per_second_usd=0,
            estimated_cost_usd=0,
            video_url=clip_uri,
            actual_duration_seconds=2,
            actual_width=320,
            actual_height=180,
            actual_frame_rate=30,
            actual_video_codec="h264",
            actual_has_audio=False,
        )

        for aspect_ratio, dimensions in (
            ("16:9", (1280, 720)),
            ("9:16", (720, 1280)),
        ):
            with self.subTest(aspect_ratio=aspect_ratio):
                assembly_id, metadata = self._export_and_verify(
                    aspect_ratio, dimensions
                )
                self.assertEqual(metadata["actual_width"], dimensions[0])
                self.assertEqual(metadata["actual_height"], dimensions[1])
                self.assertTrue(job_store.get_assembly_job_record(assembly_id)["output_uri"])


if __name__ == "__main__":
    unittest.main()
