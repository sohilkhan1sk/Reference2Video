"""Reconcile an already-submitted AI Gateway video operation.

This module ONLY polls a persisted operation. It never calls startVideo.
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

from job_store import update_video_job
from provider_operations import get_provider_operation, record_provider_check

TERMINAL = {"COMPLETED", "FAILED"}


def reconcile_provider_operation(
    job_id,
    *,
    generated_dir,
    script_path,
    node_binary="node",
    runner=subprocess.run,
    env=None,
    timeout_seconds=180,
):
    """Poll one saved operation and update its local job; never resubmit.

    Returns a small status object safe for an owner-authenticated API response.
    Provider operation JSON is never returned.
    """
    saved = get_provider_operation(job_id)
    if not saved:
        raise KeyError(f"No persisted provider operation for job {job_id}")

    current = saved["provider_status"]
    if current in TERMINAL:
        return {"job_id": job_id, "status": current, "reused": True}

    generated_dir = Path(generated_dir)
    generated_dir.mkdir(parents=True, exist_ok=True)
    output_path = generated_dir / f"{job_id}.mp4"

    payload = {
        "model": saved["model"],
        "operation": saved["operation"],
    }

    input_fd, input_name = tempfile.mkstemp(
        prefix=f"{job_id}-status-", suffix=".json", dir=generated_dir
    )
    os.close(input_fd)
    input_path = Path(input_name)
    try:
        input_path.write_text(json.dumps(payload), encoding="utf-8")
        completed = runner(
            [node_binary, str(script_path), "status", str(input_path), str(output_path)],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            env=dict(env if env is not None else os.environ),
            check=False,
        )
        if completed.returncode != 0:
            raise RuntimeError(
                (completed.stderr or completed.stdout or "Provider status check failed.")[-2000:]
            )
        result = json.loads(completed.stdout or "{}")
        status = str(result.get("status", "")).upper()
        if status not in {"RUNNING", "COMPLETED", "FAILED"}:
            raise ValueError("Provider status adapter returned an unsupported status.")

        if status == "COMPLETED":
            if not output_path.is_file() or output_path.stat().st_size < 1024:
                raise RuntimeError(
                    "Provider reported completion but no usable MP4 was saved."
                )
            record_provider_check(job_id, "COMPLETED")
            update_video_job(
                job_id,
                status="COMPLETED",
                message="Video ready — recovered from the saved provider operation.",
                video_url=f"/api/generated/{job_id}",
                download_url=f"/api/generated/{job_id}?download=1",
                error=None,
            )
            return {"job_id": job_id, "status": "COMPLETED", "reused": False}

        if status == "FAILED":
            error = str(result.get("error") or "Provider generation failed.")[:2000]
            record_provider_check(job_id, "FAILED", error=error)
            update_video_job(
                job_id, status="FAILED", message="Video generation failed",
                error=error,
            )
            return {"job_id": job_id, "status": "FAILED", "error": error}

        record_provider_check(job_id, "RUNNING")
        update_video_job(
            job_id,
            status="PROCESSING",
            message="Provider confirms that the approved video is still generating.",
            error=None,
        )
        return {"job_id": job_id, "status": "RUNNING", "reused": False}

    except Exception as exc:
        # A poll/network/adapter failure is not proof that generation failed.
        try:
            record_provider_check(job_id, "UNKNOWN", error=str(exc)[:2000])
            update_video_job(
                job_id,
                status="SUBMISSION_UNKNOWN",
                message="Provider status could not be confirmed",
                error=(
                    "The saved provider operation could not be reconciled. "
                    "No new generation was submitted. Retry status checking; "
                    "do not authorize another paid request until the provider outcome is known. "
                    + str(exc)[:1500]
                ),
            )
        except Exception:
            # Preserve the original exception; the caller logs the failed persistence attempt.
            pass
        raise
    finally:
        input_path.unlink(missing_ok=True)
