"""Tests for direct cloud-audio hydration inside the FFmpeg worker."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module


class CloudAudioAssemblyWorkerTests(unittest.TestCase):
    def test_worker_downloads_cloud_tracks_and_passes_local_temp_paths_to_ffmpeg(self):
        assembly_id = "b" * 32
        source_job_id = "a" * 32
        cloud_assets = {
            "voiceover": {
                "storage_uri": "s3://private-bucket/reference2video/projects/p/assets/v.wav",
                "file_name": "voice.wav",
                "kind": "voiceover",
                "size_bytes": 12,
            },
            "sfx_2": {
                "storage_uri": "s3://private-bucket/reference2video/projects/p/assets/sfx.mp3",
                "file_name": "impact.mp3",
                "kind": "sfx",
                "size_bytes": 10,
            },
        }
        downloads = []
        captured = {}

        def fake_download(storage_uri, destination, max_bytes):
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"fake-cloud-audio")
            downloads.append((storage_uri, destination, max_bytes))
            return destination

        def fake_assemble(source_paths, output_path, aspect_ratio, ffmpeg_path, work_dir, **kwargs):
            captured["source_paths"] = source_paths
            captured["kwargs"] = kwargs
            output_path = Path(output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"x" * 2048)
            return output_path

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            generated = root / "generated"
            generated.mkdir()
            (generated / f"{source_job_id}.mp4").write_bytes(b"source-video")
            exports = root / "exports"
            sound_effects = [{
                "path": None,
                "field_name": "sfx_2",
                "cloud_asset_field": "sfx_2",
                "start_seconds": 1,
                "gain": 0.5,
                "trim_start_seconds": 0,
                "trim_end_seconds": 0,
                "fade_in_seconds": 0,
                "fade_out_start_seconds": 0,
                "fade_out_seconds": 0,
            }]

            with patch.object(app_module, "GENERATED_DIR", generated), \
                 patch.object(app_module, "ASSEMBLY_DIR", exports), \
                 patch.object(app_module, "get_video_job_record", return_value={"status": "COMPLETED"}), \
                 patch.object(app_module, "ensure_ffmpeg", return_value="ffmpeg"), \
                 patch.object(app_module, "download_project_asset_file", side_effect=fake_download), \
                 patch.object(app_module, "assemble_clips", side_effect=fake_assemble), \
                 patch.object(app_module, "update_assembly_job"), \
                 patch.object(app_module, "media_storage_configured", return_value=False):
                app_module.run_assembly_job(
                    assembly_id,
                    [source_job_id],
                    "16:9",
                    sound_effects=sound_effects,
                    cloud_audio_assets=cloud_assets,
                )

            self.assertTrue((exports / f"{assembly_id}.mp4").is_file())
            self.assertEqual(len(downloads), 2)
            self.assertTrue(any(item[2] == app_module.MAX_AUDIO_FILE_BYTES for item in downloads))
            self.assertTrue(any(item[2] == app_module.MAX_SFX_FILE_BYTES for item in downloads))
            kwargs = captured["kwargs"]
            self.assertTrue(str(kwargs["voiceover_path"]).endswith("voiceover.wav"))
            self.assertTrue(str(kwargs["sound_effects"][0]["path"]).endswith("sfx_2.mp3"))
            self.assertNotIn("cloud_asset_field", kwargs["sound_effects"][0])
            self.assertFalse((generated / "assembly_work" / assembly_id).exists())


if __name__ == "__main__":
    unittest.main()
