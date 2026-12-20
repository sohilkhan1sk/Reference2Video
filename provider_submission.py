"""Submit one approved Wan request and persist its opaque operation immediately.

This module is deliberately one-shot: it never retries a provider submission.
Any ambiguous outcome is quarantined as SUBMISSION_UNKNOWN.
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

from job_store import update_video_job
from provider_operations import save_provider_operation

PROVIDER = "Vercel AI Gateway / Alibaba Cloud"
MODEL = "alibaba/wan-v3.0-video"


def submit_provider_operation(
    job_id,
    *,
    prompt,
    duration,
    aspect_ratio,
    resolution,
    generated_dir,
    script_path,
    node_binary="node",
    runner=subprocess.run,
    env=None,
    timeout_seconds=180,
):
    """Call startVideo exactly once, then persist its operation before returning.

    The caller must already have completed the owner-token, paid-generation,
    per-scene approval, cost-display, and idempotency checks.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("An approved non-empty prompt is required.")
    if isinstance(duration, bool) or not isinstance(duration, int) or not 2 <= duration <= 30:
        raise ValueError("Duration must be an integer from 2 to 30 seconds.")
    if aspect_ratio not in {"16:9", "4:3", "1:1", "3:4", "9:16"}:
        raise ValueError("Unsupported aspect ratio.")
    if resolution not in {"854x480", "1280x720", "1920x1080"}:
        raise ValueError("Unsupported resolution.")

    generated_dir = Path(generated_dir)
    generated_dir.mkdir(parents=True, exist_ok=True)
    fd, input_name = tempfile.mkstemp(
        prefix=f"{job_id}-submit-", suffix=".json", dir=generated_dir
    )
    os.close(fd)
    input_path = Path(input_name)
    payload = {
        "model": MODEL,
        "prompt": prompt.strip(),
        "duration": duration,
        "aspectRatio": aspect_ratio,
        "resolution": resolution,
    }

    try:
        input_path.write_text(json.dumps(payload), encoding="utf-8")
        completed = runner(
            [node_binary, str(script_path), "start", str(input_path)],
            cwd=str(Path(script_path).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=dict(env if env is not None else os.environ),
            check=False,
        )
        if completed.returncode != 0:
            details = (completed.stderr or completed.stdout or "Provider submission returned an unknown error.")[-2000:]
            raise RuntimeError(details)

        try:
            response = json.loads(completed.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("Provider submission returned a non-JSON response; acceptance is uncertain.") from exc

        operation = response.get("operation")
        if str(response.get("status", "")).upper() != "RUNNING" or not isinstance(operation, dict) or not operation:
            raise RuntimeError("Provider did not return a usable asynchronous operation; acceptance is uncertain.")

        # This is the critical durability boundary. Do not poll or start another
        # request until the original operation is safely recorded.
        save_provider_operation(job_id, PROVIDER, MODEL, operation)
        update_video_job(
            job_id,
            status="PROCESSING",
            message="Wan accepted the approved request; provider operation saved for recovery.",
            error=None,
        )
        return {"job_id": job_id, "status": "RUNNING", "operation_saved": True}

    except Exception as exc:
        # Even a subprocess error can occur after the provider accepted the job.
        # Keep the local job quarantined; never automatically resubmit.
        try:
            update_video_job(
                job_id,
                status="SUBMISSION_UNKNOWN",
                message="Provider submission outcome unknown",
                error=(
                    "The submission did not produce a confirmed, persisted provider operation. "
                    "The provider may have accepted a billable request. Check provider activity "
                    "before authorizing another generation. " + str(exc)[:1400]
                ),
            )
        except Exception:
            # Preserve the original exception for the caller's log.
            pass
        raise
    finally:
        input_path.unlink(missing_ok=True)
