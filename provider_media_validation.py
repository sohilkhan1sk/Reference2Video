"""Probe recovered provider MP4s and compare measured orientation with the approved job."""
import os
import shutil

from media_probe import probe_media


def inspect_recovered_video(path, expected_aspect_ratio=None, runner=None):
    """Return measured metadata plus a non-fatal warning when inspection fails."""
    ffprobe = os.getenv("FFPROBE_PATH", "").strip() or shutil.which("ffprobe") or "ffprobe"
    kwargs = {"ffprobe_path": ffprobe}
    if runner is not None:
        kwargs["runner"] = runner
    try:
        metadata = probe_media(path, **kwargs)
    except Exception as exc:
        return {}, ("FFprobe could not verify the recovered clip: " + str(exc))[:1200]

    warning = None
    ratios = {"16:9": 16 / 9, "9:16": 9 / 16}
    expected = ratios.get(str(expected_aspect_ratio or "").strip())
    if expected:
        actual = metadata["actual_width"] / metadata["actual_height"]
        if abs(actual - expected) / expected > 0.05:
            warning = (
                f"Generated clip dimensions {metadata['actual_width']}x{metadata['actual_height']} "
                f"do not match the approved {expected_aspect_ratio} aspect ratio."
            )
    return metadata, warning
