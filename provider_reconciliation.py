"""Reconcile an already-submitted AI Gateway video operation.

This module ONLY polls a persisted operation. It never calls startVideo.
"""
import json
import os
import subprocess
import tempfile
from pathlib import Path

from job_store import update_video_job
from provider_operations import (
    acquire_provider_operation_lease,
    get_provider_operation,
    record_provider_check,
    release_provider_operation_lease,
)
from media_store import media_storage_configured, upload_video_file
from job_store import get_video_job_record
from provider_media_validation import inspect_recovered_video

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

    If private object storage is configured, a recovered MP4 is uploaded before
    the job is marked complete. Upload failure leaves the validated local file
    available and still marks generation complete with an explicit warning.
    """
    saved = get_provider_operation(job_id)
    if not saved:
        raise KeyError(f"No persisted provider operation for job {job_id}")

    current = saved["provider_status"]
    if current in TERMINAL:
        return {"job_id": job_id, "status": current, "reused": True}

    lease_token = acquire_provider_operation_lease(job_id, lease_seconds=300)
    if not lease_token:
        return {"job_id": job_id, "status": current, "leased": True}

    generated_dir = Path(generated_dir)
    generated_dir.mkdir(parents=True, exist_ok=True)
    output_path = generated_dir / f"{job_id}.mp4"
    payload = {"model": saved["model"], "operation": saved["operation"]}

    input_fd, input_name = tempfile.mkstemp(
        prefix=f"{job_id}-status-", suffix=".json", dir=generated_dir
    )
    os.close(input_fd)
    input_path = Path(input_name)
    try:
        input_path.write_text(json.dumps(payload), encoding="utf-8")
        completed = runner(
            [node_binary, str(script_path), "status", str(input_path), str(output_path)],
            capture_output=True, text=True, timeout=timeout_seconds,
            env=dict(env if env is not None else os.environ), check=False,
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
                raise RuntimeError("Provider reported completion but no usable MP4 was saved.")

            job_record = get_video_job_record(job_id) or {}
            measured, probe_warning = inspect_recovered_video(
                output_path, job_record.get("aspect_ratio")
            )
            media_uri = None
            storage_warning = None
            if media_storage_configured():
                try:
                    media_uri = upload_video_file(output_path, job_id)
                except Exception as storage_error:
                    storage_warning = str(storage_error)[:1200]

            record_provider_check(job_id, "COMPLETED")
            if media_uri:
                message = "Video ready — recovered and saved in durable private object storage."
                video_url = media_uri
            elif storage_warning:
                message = "Video ready, but private storage upload failed. Download it before a server restart or redeploy."
                video_url = f"/api/generated/{job_id}"
            else:
                message = "Video ready — recovered to temporary server storage. Configure S3-compatible storage to retain it across redeploys."
                video_url = f"/api/generated/{job_id}"

            warnings = [item for item in (probe_warning, storage_warning) if item]
            if warnings:
                message += " Verification/storage warning: " + " ".join(warnings)
            update_video_job(
                job_id, status="COMPLETED", message=message,
                video_url=video_url,
                download_url=f"/api/generated/{job_id}?download=1",
                error="; ".join(warnings) or None,
                probe_error=probe_warning,
                **measured,
            )
            if media_uri:
                output_path.unlink(missing_ok=True)
            return {
                "job_id": job_id, "status": "COMPLETED", "reused": False,
                "durable": bool(media_uri),
            }

        if status == "FAILED":
            error = str(result.get("error") or "Provider generation failed.")[:2000]
            record_provider_check(job_id, "FAILED", error=error)
            update_video_job(job_id, status="FAILED", message="Video generation failed", error=error)
            return {"job_id": job_id, "status": "FAILED", "error": error}

        record_provider_check(job_id, "RUNNING")
        update_video_job(
            job_id, status="PROCESSING",
            message="Provider confirms that the approved video is still generating.",
            error=None,
        )
        return {"job_id": job_id, "status": "RUNNING", "reused": False}

    except Exception as exc:
        try:
            record_provider_check(job_id, "UNKNOWN", error=str(exc)[:2000])
            update_video_job(
                job_id, status="SUBMISSION_UNKNOWN",
                message="Provider status could not be confirmed",
                error=(
                    "The saved provider operation could not be reconciled. "
                    "No new generation was submitted. Retry status checking; "
                    "do not authorize another paid request until the provider outcome is known. "
                    + str(exc)[:1500]
                ),
            )
        except Exception:
            pass
        raise
    finally:
        input_path.unlink(missing_ok=True)
        release_provider_operation_lease(job_id, lease_token)
