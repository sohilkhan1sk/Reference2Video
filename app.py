import os, json, uuid, threading, subprocess, time, shutil, hmac, math, mimetypes
from io import BytesIO
from pathlib import Path
from flask import Flask, render_template, request, jsonify, send_file, redirect
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from google import genai
from assembly import assemble_clips, normalize_scene_edits, scene_edit_summary, ensure_subtitles_filter
from subtitle_tracks import normalize_subtitles, write_srt_file
from media_probe import probe_media
from project_library import (
    MAX_PROJECT_BYTES, is_valid_project_id, normalize_project_payload,
    serialize_project_payload, parse_project_payload, ProjectPayloadError,
)
from job_store import (
    init_job_store, create_video_job, create_video_job_once, update_video_job,
    get_video_job_record, list_video_job_records, mark_stale_video_jobs,
    create_assembly_job, update_assembly_job, get_assembly_job_record,
    mark_stale_assembly_jobs, job_store_backend,
    list_project_records, get_project_record, save_project_record, delete_project_record,
    ProjectRevisionConflict, ProjectLimitExceeded, ProjectNotFoundError, ProjectHasAssetsError,
    save_project_asset_record, list_project_asset_records, get_project_asset_record,
    delete_project_asset_record,
)
from media_store import (
    media_storage_configured, media_storage_backend, upload_video_file,
    upload_assembly_file, download_video_file, object_exists, presigned_video_url,
    upload_project_asset_file, read_project_asset_bytes, download_project_asset_file,
    delete_project_asset_object,
)
from provider_operations import init_provider_operations, get_provider_operation
from provider_reconciliation import reconcile_provider_operation
from provider_submission import submit_provider_operation
from wan_cost_estimator import estimate_wan_cost

load_dotenv()
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024

@app.errorhandler(413)
def request_too_large(_error):
    return jsonify(error="This upload exceeds the 50 MB total request limit. Voiceover/music files may be up to 20 MB each; each SFX cue may be up to 10 MB."), 413

ROOT = Path(__file__).resolve().parent
UPLOAD_DIR = ROOT / "uploads"
GENERATED_DIR = ROOT / "generated"
ASSEMBLY_DIR = GENERATED_DIR / "assemblies"
UPLOAD_DIR.mkdir(exist_ok=True)
GENERATED_DIR.mkdir(exist_ok=True)
ASSEMBLY_DIR.mkdir(parents=True, exist_ok=True)
init_job_store()
# Create the durable upstream-operation table before any generation/recovery route
# can use it. This migration is safe to run on every process startup.
init_provider_operations()
mark_stale_video_jobs()
mark_stale_assembly_jobs()
ALLOWED = {"mp4", "mov", "webm", "mkv", "avi"}
ALLOWED_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus", ".aiff"}
MAX_AUDIO_FILE_BYTES = 20 * 1024 * 1024
MAX_SFX_FILE_BYTES = 10 * 1024 * 1024
MAX_SFX_CUES = 6

VIDEO_PROVIDER = "Vercel AI Gateway / Alibaba Cloud"
VIDEO_MODEL = "alibaba/wan-v3.0-video"
# Alibaba Cloud's published Singapore international list rates (USD per generated second).
VIDEO_RATES_USD = {"854x480": 0.05, "1280x720": 0.10, "1920x1080": 0.20}


def paid_generation_enabled():
    return os.getenv("ENABLE_PAID_VIDEO_GENERATION", "").strip().lower() in {"1", "true", "yes", "on"}


def video_access_token_configured():
    return bool(os.getenv("VIDEO_GENERATION_ACCESS_TOKEN", "").strip())


def owner_token_matches(supplied):
    expected = os.getenv("VIDEO_GENERATION_ACCESS_TOKEN", "").strip()
    return bool(expected) and hmac.compare_digest(
        str(supplied or "").strip(), expected
    )


def estimate_video_cost(duration, resolution):
    """Server-authoritative Wan text-to-video quote for the configured region."""
    resolution_map = {
        "854x480": "480p",
        "1280x720": "720p",
        "1920x1080": "1080p",
    }
    pricing_region = os.getenv("WAN_PRICING_REGION", "international").strip().lower()
    estimate = estimate_wan_cost(
        mode="text_to_video",
        resolution=resolution_map[resolution],
        output_seconds=duration,
        region=pricing_region,
    )
    return float(estimate["rate_usd_per_second"]), float(estimate["estimated_cost_usd"])


@app.get("/api/video-pricing")
def get_video_pricing():
    """Return current server-side list-price estimates; this endpoint never submits jobs."""
    try:
        duration = int(request.args.get("duration", "5"))
    except (TypeError, ValueError):
        return jsonify(error="Duration must be a whole number of seconds."), 400
    if duration < 2 or duration > 30:
        return jsonify(error="Wan 3.0 output duration must be between 2 and 30 seconds."), 400
    pricing_region = os.getenv("WAN_PRICING_REGION", "international").strip().lower()
    resolution_map = {
        "854x480": "480p",
        "1280x720": "720p",
        "1920x1080": "1080p",
    }
    quotes = {}
    try:
        for dimensions, resolution in resolution_map.items():
            quote = estimate_wan_cost(
                mode="text_to_video",
                resolution=resolution,
                output_seconds=duration,
                region=pricing_region,
            )
            quotes[dimensions] = {
                "rate_per_second_usd": quote["rate_usd_per_second"],
                "estimated_cost_usd": quote["estimated_cost_usd"],
            }
    except ValueError as exc:
        return jsonify(error=str(exc)), 503
    return jsonify(
        provider="Alibaba Cloud Model Studio via Vercel AI Gateway",
        model="alibaba/wan-v3.0-video",
        mode="text_to_video",
        pricing_region=pricing_region,
        duration_seconds=duration,
        currency="USD",
        quotes=quotes,
        pricing_basis="Published list-price estimate; account discounts, taxes and gateway charges may differ.",
        requires_explicit_approval=True,
        paid_generation_enabled=paid_generation_enabled(),
    ), 200


def get_client():
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is missing. Configure it in Render Environment.")
    return genai.Client(api_key=key)


@app.get("/")
def home():
    return render_template("index.html")


# Reference analysis runs asynchronously so long Gemini calls do not block requests.
analysis_jobs = {}
analysis_jobs_lock = threading.Lock()


def run_analysis_job(job_id, path, niche, duration, aspect):
    try:
        with analysis_jobs_lock:
            analysis_jobs[job_id]["message"] = "Uploading video to AI service…"
        client = get_client()
        uploaded = client.files.upload(file=str(path))
        prompt = f"""
You are a professional short-form and YouTube video creative director.
Analyze the uploaded reference video and return valid JSON only.
Understand its creative grammar, not reproduce exact footage, script, branding,
or copyrighted assets. Create original concepts inspired by broad style, pacing,
visual language and structure.
User niche: {niche}
Target duration: {duration}
Output formats: {aspect}
Return JSON with analysis fields summary, visual_style, editing_rhythm,
camera_language, color_and_lighting, text_and_graphics, audio_observations,
scene_structure; and exactly three ideas. Each idea must include title, hook,
concept, why_it_works, and 5-8 scenes. Each scene has scene, time, purpose,
visual_prompt, video_prompt, camera_and_motion, on_screen_text, voiceover,
sound_design. Make prompts production-ready and original. Keep claims factual.
"""
        primary_model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
        configured = os.getenv("GEMINI_FALLBACK_MODELS", "").strip()
        if configured:
            fallback_models = [m.strip() for m in configured.split(",") if m.strip()]
        else:
            legacy_fallback = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()
            fallback_models = [m for m in [
                "gemini-3.7-flash", "gemini-3.6-flash",
                legacy_fallback or "gemini-3.5-flash-lite",
            ] if m]
        model_chain = list(dict.fromkeys([primary_model] + fallback_models))
        response = None
        used_model = None
        failures = []
        with analysis_jobs_lock:
            analysis_jobs[job_id]["message"] = "AI is analyzing the video and creating concepts…"
        for candidate in model_chain:
            try:
                response = client.models.generate_content(
                    model=candidate, contents=[uploaded, prompt],
                    config={"response_mime_type": "application/json"}
                )
                used_model = candidate
                break
            except Exception as model_error:
                error_text = str(model_error)
                is_overload = "503" in error_text or "UNAVAILABLE" in error_text
                failures.append(f"{candidate}: {error_text[:500]}")
                if not is_overload:
                    raise
                app.logger.warning("Gemini model %s overloaded; trying next fallback.", candidate)
        if response is None:
            raise RuntimeError(
                "All configured Gemini video-analysis models are temporarily overloaded. "
                "Please retry in 1–2 minutes. Models tried: "
                + ", ".join(model_chain) + ". Details: " + " | ".join(failures)
            )
        result = json.loads(response.text or "{}")
        result.setdefault("analysis_metadata", {})
        result["analysis_metadata"]["model_used"] = used_model
        with analysis_jobs_lock:
            analysis_jobs[job_id].update(status="COMPLETED", message="Analysis complete", result=result)
    except Exception as exc:
        message = str(exc)
        app.logger.exception("Reference analysis job %s failed", job_id)
        if "503" in message or "UNAVAILABLE" in message or "overloaded" in message.lower():
            message = "Gemini is temporarily overloaded. Please wait 1–2 minutes and retry. Details: " + message
            status_code = 503
        else:
            status_code = 500
        with analysis_jobs_lock:
            analysis_jobs[job_id].update(status="FAILED", message="Analysis failed", error=message, error_status=status_code)
    finally:
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            app.logger.warning("Could not remove temporary upload %s", path)


@app.post("/api/analyze")
def analyze():
    if not os.getenv("GEMINI_API_KEY", "").strip():
        return jsonify(error="GEMINI_API_KEY is not available to this Render service. Check the Environment Variables for reference2video-studio, save the change, and wait for the service to restart."), 503
    if "video" not in request.files:
        return jsonify(error="Choose a reference video first."), 400
    video = request.files["video"]
    if not video.filename:
        return jsonify(error="Choose a video file first."), 400
    ext = video.filename.rsplit(".", 1)[-1].lower() if "." in video.filename else ""
    if ext not in ALLOWED:
        return jsonify(error="Supported formats: MP4, MOV, WEBM, MKV and AVI."), 400
    safe_name = secure_filename(video.filename)
    path = UPLOAD_DIR / f"{uuid.uuid4().hex}_{safe_name}"
    video.save(path)
    job_id = uuid.uuid4().hex
    with analysis_jobs_lock:
        analysis_jobs[job_id] = {
            "status": "PROCESSING",
            "message": "Preparing your reference video…",
            "created_at": time.time()
        }
    try:
        thread = threading.Thread(
            target=run_analysis_job,
            args=(job_id, str(path), request.form.get("niche", "General"),
                  request.form.get("duration", "30 seconds"),
                  request.form.get("aspect", "Both 9:16 and 16:9")),
            daemon=True
        )
        thread.start()
    except Exception:
        with analysis_jobs_lock:
            analysis_jobs.pop(job_id, None)
        Path(path).unlink(missing_ok=True)
        app.logger.exception("Could not start analysis worker")
        return jsonify(error="Could not start the analysis task. Please try again."), 500
    return jsonify(job_id=job_id, status="PROCESSING"), 202


@app.get("/api/analyze/<job_id>")
def get_analysis_job(job_id):
    with analysis_jobs_lock:
        job = analysis_jobs.get(job_id)
        if not job:
            return jsonify(error="Analysis job not found. It may have expired after a server restart. Please upload and analyze again."), 404
        payload = dict(job)
    if payload.get("status") == "FAILED":
        return jsonify(
            status="FAILED",
            message=payload.get("message", "Analysis failed"),
            error=payload.get("error", "Analysis failed.")
        ), payload.get("error_status", 500)
    if payload.get("status") == "COMPLETED":
        return jsonify(
            status="COMPLETED",
            message=payload.get("message", "Analysis complete"),
            result=payload.get("result", {})
        ), 200
    return jsonify(
        status=payload.get("status", "PROCESSING"),
        message=payload.get("message", "Analysis is processing…")
    ), 200


# Wan video generation jobs run in a background thread. The API key remains server-side.
video_sdk_install_lock = threading.Lock()
_video_sdk_ready = (ROOT / "node_modules" / "ai" / "package.json").exists()


def ensure_video_sdk():
    """Install the project dependency on first use when Render's Python build skipped npm."""
    global _video_sdk_ready
    sdk_manifest = ROOT / "node_modules" / "ai" / "package.json"
    if _video_sdk_ready and sdk_manifest.exists():
        return
    with video_sdk_install_lock:
        if sdk_manifest.exists():
            _video_sdk_ready = True
            return
        if not shutil.which("node"):
            raise RuntimeError("Node.js is not available on this Render instance; the video worker cannot start.")
        if not shutil.which("npm"):
            raise RuntimeError("npm is not available on this Render instance; install the AI SDK during the Render build.")
        try:
            completed = subprocess.run(
                ["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=240,
                env=os.environ.copy()
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Installing the video-generation SDK timed out. Please retry after the service is stable.")
        if completed.returncode != 0 or not sdk_manifest.exists():
            details = (completed.stderr or completed.stdout or "npm install did not create node_modules/ai.")[-1800:]
            raise RuntimeError("Could not prepare the video-generation SDK. Check the Render build environment. Details: " + details)
        _video_sdk_ready = True


def available_ffmpeg_binary():
    configured = os.getenv("FFMPEG_PATH", "").strip()
    if configured and Path(configured).is_file():
        return configured
    bundled = ROOT / "node_modules" / "ffmpeg-static" / "ffmpeg"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("ffmpeg")


def ensure_ffmpeg():
    """Find FFmpeg or install the pinned ffmpeg-static npm dependency once."""
    existing = available_ffmpeg_binary()
    if existing:
        return existing
    if not shutil.which("node"):
        raise RuntimeError("FFmpeg is not installed and Node.js is unavailable to install the bundled binary.")
    if not shutil.which("npm"):
        raise RuntimeError("FFmpeg is not installed and npm is unavailable. Set FFMPEG_PATH or install FFmpeg in the Render build.")
    bundled = ROOT / "node_modules" / "ffmpeg-static" / "ffmpeg"
    with video_sdk_install_lock:
        existing = available_ffmpeg_binary()
        if existing:
            return existing
        try:
            completed = subprocess.run(
                ["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=360,
                env=os.environ.copy()
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Installing the bundled FFmpeg binary timed out. Set FFMPEG_PATH or retry after the service is stable.") from exc
        existing = available_ffmpeg_binary()
        if completed.returncode != 0 or not existing:
            details = (completed.stderr or completed.stdout or
                       "npm install did not provide node_modules/ffmpeg-static/ffmpeg.")[-1800:]
            raise RuntimeError("Could not prepare FFmpeg for assembly. Details: " + details)
        return existing



def available_ffprobe_binary():
    configured = os.getenv("FFPROBE_PATH", "").strip()
    if configured and Path(configured).is_file():
        return configured
    system_binary = shutil.which("ffprobe")
    if system_binary:
        return system_binary
    if not shutil.which("node"):
        return None
    try:
        completed = subprocess.run(
            ["node", "-e", "const p=require('@w6s/ffprobe-static').path; if(p) process.stdout.write(p);"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=10,
            env=os.environ.copy()
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    candidate = Path((completed.stdout or "").strip())
    return str(candidate) if completed.returncode == 0 and candidate.is_file() else None


def ensure_ffprobe():
    """Find ffprobe or install the pinned platform binary through npm."""
    existing = available_ffprobe_binary()
    if existing:
        return existing
    if not shutil.which("node"):
        raise RuntimeError("ffprobe is unavailable and Node.js is not installed. Set FFPROBE_PATH or install ffprobe in the Render build.")
    if not shutil.which("npm"):
        raise RuntimeError("ffprobe is unavailable and npm is not installed. Set FFPROBE_PATH or install ffprobe in the Render build.")
    with video_sdk_install_lock:
        existing = available_ffprobe_binary()
        if existing:
            return existing
        try:
            completed = subprocess.run(
                ["npm", "install", "--omit=dev", "--no-audit", "--no-fund"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=360,
                env=os.environ.copy()
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Installing the ffprobe binary timed out. Set FFPROBE_PATH or retry after the service is stable.") from exc
        existing = available_ffprobe_binary()
        if completed.returncode != 0 or not existing:
            details = (completed.stderr or completed.stdout or
                       "npm install did not provide @w6s/ffprobe-static.")[-1800:]
            raise RuntimeError("Could not prepare ffprobe for MP4 inspection. Details: " + details)
        return existing


def _valid_media_id(value):
    return (
        isinstance(value, str) and len(value) == 32
        and all(char in "0123456789abcdef" for char in value.lower())
    )


def _assembly_signature(assembly_id, expires, download):
    secret = os.getenv("VIDEO_GENERATION_ACCESS_TOKEN", "").strip()
    if not secret:
        raise RuntimeError("VIDEO_GENERATION_ACCESS_TOKEN is not configured.")
    message = f"{assembly_id}:{expires}:{1 if download else 0}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, "sha256").hexdigest()


def _assembly_file_url(assembly_id, download=False):
    expires = int(time.time()) + 900
    signature = _assembly_signature(assembly_id, expires, download)
    return (
        f"/api/assemblies/{assembly_id}/file?expires={expires}"
        f"&download={1 if download else 0}&signature={signature}"
    )


def run_assembly_job(assembly_id, source_job_ids, aspect_ratio,
                    voiceover_path=None, music_path=None,
                    voiceover_gain=1.0, music_gain=0.18,
                    sound_effects=None, audio_options=None, scene_edits=None,
                    subtitle_path=None, subtitle_style=None, cloud_audio_assets=None):
    work_dir = GENERATED_DIR / "assembly_work" / assembly_id
    output_path = ASSEMBLY_DIR / f"{assembly_id}.mp4"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        update_assembly_job(
            assembly_id, message="Checking FFmpeg and collecting completed scene clips…"
        )
        ffmpeg_path = ensure_ffmpeg()
        if subtitle_path:
            ensure_subtitles_filter(ffmpeg_path)
        source_paths = []
        for index, source_job_id in enumerate(source_job_ids, start=1):
            source_job = get_video_job_record(source_job_id)
            if not source_job or source_job.get("status") != "COMPLETED":
                raise RuntimeError(
                    f"Scene clip {index} is no longer marked completed. Reload history and try again."
                )
            local_path = GENERATED_DIR / f"{source_job_id}.mp4"
            stored_uri = source_job.get("video_url") or ""
            if local_path.is_file() and local_path.stat().st_size > 0:
                source_path = local_path
            elif str(stored_uri).startswith("s3://"):
                source_path = work_dir / f"source-{index:03d}.mp4"
                download_video_file(stored_uri, source_path)
            else:
                raise RuntimeError(
                    f"Scene clip {index} is missing from temporary storage. Configure S3-compatible storage and regenerate that clip."
                )
            source_paths.append(source_path)
            update_assembly_job(
                assembly_id,
                message=f"Collected scene clip {index} of {len(source_job_ids)}…"
            )

        cloud_paths = {}
        for field_name, asset in (cloud_audio_assets or {}).items():
            extension = Path(asset.get("file_name") or "").suffix.lower()
            if extension not in ALLOWED_AUDIO_EXTENSIONS:
                raise RuntimeError("A stored cloud audio asset has an unsupported file extension.")
            max_bytes = MAX_SFX_FILE_BYTES if asset.get("kind") == "sfx" else MAX_AUDIO_FILE_BYTES
            destination = work_dir / (field_name + extension)
            update_assembly_job(
                assembly_id, message="Downloading private cloud audio " + field_name + " for FFmpeg…"
            )
            download_project_asset_file(
                asset["storage_uri"], destination, max_bytes=max_bytes
            )
            cloud_paths[field_name] = destination

        if "voiceover" in cloud_paths:
            voiceover_path = str(cloud_paths["voiceover"])
        if "music" in cloud_paths:
            music_path = str(cloud_paths["music"])

        resolved_sound_effects = []
        for cue in sound_effects or []:
            item = dict(cue)
            cloud_field = item.pop("cloud_asset_field", None)
            item.pop("field_name", None)
            if cloud_field:
                if cloud_field not in cloud_paths:
                    raise RuntimeError("A linked cloud SFX asset was not downloaded for this assembly.")
                item["path"] = str(cloud_paths[cloud_field])
            resolved_sound_effects.append(item)
        sound_effects = resolved_sound_effects

        update_assembly_job(
            assembly_id, message="Normalizing clips to the selected 720p canvas…"
        )
        assemble_clips(
            source_paths, output_path, aspect_ratio, ffmpeg_path,
            work_dir / "ffmpeg",
            progress_callback=lambda message: update_assembly_job(
                assembly_id, message=message
            ),
            voiceover_path=voiceover_path,
            music_path=music_path,
            voiceover_gain=voiceover_gain,
            music_gain=music_gain,
            sound_effects=sound_effects,
            scene_edits=scene_edits,
            subtitle_path=subtitle_path,
            subtitle_style=subtitle_style,
            **(audio_options or {}),
        )
        if not output_path.is_file() or output_path.stat().st_size < 1024:
            raise RuntimeError("FFmpeg produced an empty or invalid MP4 export.")

        output_uri = None
        storage_warning = None
        if media_storage_configured():
            update_assembly_job(
                assembly_id, message="Uploading the finished MP4 to private object storage…"
            )
            try:
                output_uri = upload_assembly_file(output_path, assembly_id)
            except Exception as storage_error:
                storage_warning = str(storage_error)[:1200]
                app.logger.exception(
                    "Durable export upload failed for assembly %s", assembly_id
                )

        audio_labels = []
        if voiceover_path:
            audio_labels.append("voiceover")
        if music_path:
            audio_labels.append("background music")
        if sound_effects:
            audio_labels.append(f"{len(sound_effects)} timed SFX cue(s)")
        if subtitle_path:
            audio_labels.append("burned-in subtitles")
        audio_suffix = " with " + " + ".join(audio_labels) if audio_labels else " (silent)"
        if output_uri:
            message = "Finished MP4 ready" + audio_suffix + " — saved in durable private object storage."
        elif storage_warning:
            message = "Finished MP4 ready" + audio_suffix + ", but durable upload failed. Download it before a server restart or redeploy."
        else:
            message = "Finished MP4 ready" + audio_suffix + " in temporary server storage. Configure S3-compatible storage to retain it across redeploys."

        update_assembly_job(
            assembly_id, status="COMPLETED", message=message,
            output_uri=output_uri, error=storage_warning
        )
        if output_uri:
            output_path.unlink(missing_ok=True)
    except Exception as exc:
        app.logger.exception("Assembly job %s failed", assembly_id)
        try:
            update_assembly_job(
                assembly_id, status="FAILED", message="MP4 assembly failed",
                error=str(exc)[:2500]
            )
        except Exception:
            app.logger.exception("Could not persist assembly failure for %s", assembly_id)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def run_video_job(job_id, prompt, duration, aspect_ratio, resolution):
    """Submit once, then poll only the persisted Wan operation.

    A worker restart is recoverable through the owner-authenticated reconcile
    endpoint because submission and operation persistence happen before polling.
    """
    output_path = GENERATED_DIR / f"{job_id}.mp4"
    script = ROOT / "scripts" / "wan-async.mjs"
    try:
        update_video_job(job_id, message="Preparing the asynchronous Wan runtime…")
        ensure_video_sdk()
        if not script.is_file():
            raise RuntimeError("The asynchronous Wan adapter is missing from this deployment.")

        # One paid submission only. The service persists the opaque operation
        # before returning; ambiguous outcomes are quarantined as SUBMISSION_UNKNOWN.
        submit_provider_operation(
            job_id,
            prompt=prompt,
            duration=duration,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            generated_dir=GENERATED_DIR,
            script_path=script,
            node_binary=shutil.which("node") or "node",
            env=os.environ.copy(),
            timeout_seconds=180,
        )
    except Exception as exc:
        # submit_provider_operation already marks ambiguous provider outcomes
        # SUBMISSION_UNKNOWN. Only failures before submission (e.g. missing
        # Node/SDK) are safe to classify as FAILED.
        current = get_video_job_record(job_id) or {}
        if current.get("status") not in {"SUBMISSION_UNKNOWN", "COMPLETED", "FAILED"}:
            app.logger.exception("Could not initialize Wan submission for job %s", job_id)
            update_video_job(
                job_id, status="FAILED", message="Video worker could not start",
                error=str(exc)[:2500]
            )
        else:
            app.logger.warning("Wan submission for job %s needs recovery: %s", job_id, exc)
        return

    poll_interval = max(5, int(os.getenv("WAN_STATUS_POLL_INTERVAL_SECONDS", "15")))
    max_wait = max(300, int(os.getenv("WAN_STATUS_MAX_WAIT_SECONDS", "2700")))
    deadline = time.monotonic() + max_wait

    while time.monotonic() < deadline:
        try:
            result = reconcile_provider_operation(
                job_id,
                generated_dir=GENERATED_DIR,
                script_path=script,
                node_binary=shutil.which("node") or "node",
                timeout_seconds=180,
                env=os.environ.copy(),
            )
        except Exception as poll_error:
            # Polling errors are not evidence of provider failure. Keep the
            # persisted operation and retry only getVideoStatus, never startVideo.
            app.logger.warning(
                "Wan status poll for job %s was inconclusive: %s", job_id, poll_error
            )
            time.sleep(poll_interval)
            continue

        status = str(result.get("status", "")).upper()
        if status == "RUNNING":
            time.sleep(poll_interval)
            continue
        if status == "FAILED":
            return
        if status != "COMPLETED":
            app.logger.warning(
                "Wan status poll for job %s returned unexpected status %r", job_id, status
            )
            time.sleep(poll_interval)
            continue

        if not output_path.is_file() or output_path.stat().st_size < 1024:
            update_video_job(
                job_id, status="SUBMISSION_UNKNOWN",
                message="Provider completed but the MP4 could not be verified",
                error="The provider operation is terminal, but its MP4 artifact is missing or too small. Do not resubmit this paid request.",
            )
            return

        probe_metadata = {}
        probe_warning = None
        try:
            probe_metadata = probe_media(output_path, ensure_ffprobe())
        except Exception as probe_error:
            probe_warning = str(probe_error)[:1200]
            app.logger.warning("MP4 probe failed for recovered job %s: %s", job_id, probe_warning)

        media_uri = None
        storage_warning = None
        if media_storage_configured():
            try:
                update_video_job(job_id, message="Uploading the completed MP4 to private object storage…")
                media_uri = upload_video_file(output_path, job_id)
            except Exception as storage_error:
                storage_warning = str(storage_error)[:1200]
                app.logger.exception("Durable media upload failed for async job %s", job_id)

        if media_uri:
            ready_message = "Video ready — saved in durable private object storage"
        elif storage_warning:
            ready_message = "Video ready, but durable upload failed. Download it before a server restart or redeploy."
        else:
            ready_message = "Video ready — temporary server storage. Configure S3-compatible storage to retain it across redeploys."
        if probe_metadata.get("actual_duration_seconds"):
            ready_message += f" · measured {probe_metadata['actual_duration_seconds']:.2f}s"
        elif probe_warning:
            ready_message += " · MP4 probe unavailable"

        update_video_job(
            job_id,
            status="COMPLETED",
            message=ready_message,
            video_url=media_uri or f"/api/generated/{job_id}",
            download_url=f"/api/generated/{job_id}?download=1",
            error=storage_warning,
            probe_error=probe_warning,
            **probe_metadata,
        )
        if media_uri:
            output_path.unlink(missing_ok=True)
        return

    # The provider operation remains saved. The owner can safely resume polling
    # later; never convert a long-running operation into a retryable failure.
    update_video_job(
        job_id,
        status="SUBMISSION_UNKNOWN",
        message="Provider is still processing; continue checking the saved operation",
        error=(
            "The local polling window ended while the provider operation remained active. "
            "The original operation is saved. Use Check existing provider job; do not submit again."
        ),
    )


@app.post("/api/generate")
def generate_video():
    data = request.get_json(silent=True) or {}
    # Two independent gates: an owner-controlled server switch and per-clip user approval.
    if data.get("approved") is not True:
        return jsonify(error="This clip has not been approved. Review the prompt, tick the approval box, and confirm before generating."), 403
    if not paid_generation_enabled():
        return jsonify(error="Paid video generation is disabled by the app owner. No provider request was sent. Set ENABLE_PAID_VIDEO_GENERATION=true in Render only if you accept the provider charges."), 403
    configured_access_token = os.getenv("VIDEO_GENERATION_ACCESS_TOKEN", "").strip()
    supplied_access_token = str(data.get("owner_token", "")).strip()
    if not configured_access_token or not hmac.compare_digest(supplied_access_token, configured_access_token):
        return jsonify(error="Owner access token is missing or invalid. Set VIDEO_GENERATION_ACCESS_TOKEN privately in Render and enter it in the studio before generating."), 403
    if not os.getenv("AI_GATEWAY_API_KEY", "").strip():
        return jsonify(error="AI_GATEWAY_API_KEY is missing. Add it privately in this Render service's Environment settings."), 503

    prompt = str(data.get("prompt", "")).strip()
    if not prompt:
        return jsonify(error="Add a video prompt before generating."), 400
    if len(prompt) > 20000:
        return jsonify(error="The video prompt must be 20,000 characters or fewer."), 400
    try:
        duration = int(data.get("duration", 5))
    except (TypeError, ValueError):
        return jsonify(error="Choose a valid video duration."), 400
    if duration < 2 or duration > 30:
        return jsonify(error="Wan v3.0 supports clips from 2 to 30 seconds."), 400
    aspect_ratio = str(data.get("aspect_ratio", "9:16"))
    if aspect_ratio not in {"16:9", "4:3", "1:1", "3:4", "9:16"}:
        return jsonify(error="Choose a supported aspect ratio."), 400
    resolution = str(data.get("resolution", "1280x720"))
    if resolution not in VIDEO_RATES_USD:
        return jsonify(error="Choose a supported resolution."), 400

    request_id = str(data.get("request_id", "")).strip().lower()
    if not _valid_media_id(request_id):
        return jsonify(error="A valid generation request ID is required. Refresh the studio and approve the clip again."), 400

    rate_per_second, estimated_cost = estimate_video_cost(duration, resolution)
    # The browser must submit the exact server quote the owner reviewed. Recalculate
    # here so a stale tab, changed region, duration, or resolution cannot silently
    # authorize a different estimate.
    approved_quote = data.get("approved_quote")
    current_region = os.getenv("WAN_PRICING_REGION", "international").strip().lower()
    expected_quote = {
        "pricing_region": current_region,
        "duration_seconds": duration,
        "resolution": resolution,
        "estimated_cost_usd": f"{estimated_cost:.2f}",
    }
    if not isinstance(approved_quote, dict) or any(
        str(approved_quote.get(key, "")) != str(value)
        for key, value in expected_quote.items()
    ):
        return jsonify(
            error="The price quote changed or is missing. No generation was submitted. Refresh the scene quote, review the new amount, and approve again.",
            code="stale_quote",
            current_quote=expected_quote,
        ), 409

    fingerprint_payload = json.dumps({
        "prompt": prompt, "duration": duration, "aspect_ratio": aspect_ratio,
        "resolution": resolution, "provider": VIDEO_PROVIDER, "model": VIDEO_MODEL,
    }, sort_keys=True, separators=(",", ":"))
    import hashlib
    fingerprint = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()
    job_id = uuid.uuid4().hex
    try:
        created, job_id = create_video_job_once(
            request_id, fingerprint, job_id,
            status="PROCESSING",
            message="Preparing your approved generation…",
            created_at=time.time(),
            approved_at=time.time(),
            provider=VIDEO_PROVIDER,
            model=VIDEO_MODEL,
            duration=duration,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            rate_per_second_usd=rate_per_second,
            estimated_cost_usd=estimated_cost,
        )
    except ValueError as exc:
        return jsonify(error=str(exc), code="idempotency_conflict"), 409

    if created:
        thread = threading.Thread(
            target=run_video_job,
            args=(job_id, prompt, duration, aspect_ratio, resolution),
            daemon=True
        )
        try:
            thread.start()
        except Exception:
            update_video_job(
                job_id, status="FAILED", message="Could not start generation worker",
                error="The approved request was recorded but its worker could not start. Contact the owner before retrying to avoid duplicate charges."
            )
            app.logger.exception("Could not start video generation worker %s", job_id)
            return jsonify(job_id=job_id, status="FAILED", error="The request was recorded but the worker could not start. Check job history before attempting another paid generation."), 503

    return jsonify(
        job_id=job_id,
        status="PROCESSING" if created else (get_video_job_record(job_id) or {}).get("status", "PROCESSING"),
        reused=not created,
        provider=VIDEO_PROVIDER,
        model=VIDEO_MODEL,
        duration=duration,
        resolution=resolution,
        rate_per_second_usd=rate_per_second,
        estimated_cost_usd=estimated_cost
    ), 202 if created else 200


@app.get("/api/generate/<job_id>")
def get_video_job(job_id):
    mark_stale_video_jobs()
    payload = get_video_job_record(job_id)
    if not payload:
        return jsonify(error="Video job not found. It may have expired after a server restart. Please generate again."), 404
    if payload["status"] == "FAILED":
        return jsonify(status="FAILED", error=payload.get("error", "Video generation failed.")), 200
    completed = payload["status"] == "COMPLETED"
    return jsonify(
        status=payload["status"],
        message=payload.get("message", "Generating…"),
        video_url=f"/api/generated/{job_id}" if completed else None,
        download_url=f"/api/generated/{job_id}?download=1" if completed else None,
        provider=payload.get("provider"),
        model=payload.get("model"),
        duration=payload.get("duration"),
        actual_duration_seconds=payload.get("actual_duration_seconds"),
        actual_width=payload.get("actual_width"),
        actual_height=payload.get("actual_height"),
        actual_frame_rate=payload.get("actual_frame_rate"),
        actual_video_codec=payload.get("actual_video_codec"),
        actual_has_audio=payload.get("actual_has_audio"),
        probe_error=payload.get("probe_error"),
        resolution=payload.get("resolution"),
        estimated_cost_usd=payload.get("estimated_cost_usd")
    ), 200


@app.post("/api/generation-requests/<job_id>/reconcile")
def reconcile_generation_request(job_id):
    """Poll a previously persisted provider operation; this route never submits video."""
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not _valid_media_id(job_id):
        return jsonify(error="Invalid generation job ID."), 400

    job = get_video_job_record(job_id)
    if not job:
        return jsonify(error="Generation job was not found."), 404
    if job.get("status") in {"COMPLETED", "FAILED"}:
        return jsonify(
            job_id=job_id, status=job["status"], reused=True,
            message=job.get("message", "Generation is already terminal.")
        ), 200
    if job.get("status") not in {"PROCESSING", "SUBMISSION_UNKNOWN"}:
        return jsonify(
            error="This job is not eligible for provider reconciliation.",
            status=job.get("status")
        ), 409

    saved_operation = get_provider_operation(job_id)
    if not saved_operation:
        # Never guess a provider task ID or re-submit an ambiguous request.
        return jsonify(
            error=(
                "No provider operation was saved for this job. Its submission outcome "
                "cannot be reconciled automatically. Check provider activity before "
                "authorizing another generation."
            ),
            status="SUBMISSION_UNKNOWN"
        ), 409
    if not os.getenv("AI_GATEWAY_API_KEY", "").strip():
        return jsonify(error="AI_GATEWAY_API_KEY is not configured on this service."), 503
    if not shutil.which("node"):
        return jsonify(error="Node.js is unavailable; provider status cannot be checked."), 503

    script = ROOT / "scripts" / "wan-async.mjs"
    if not script.is_file():
        app.logger.error("Wan async status adapter is missing: %s", script)
        return jsonify(error="The asynchronous provider status adapter is not installed."), 503

    try:
        result = reconcile_provider_operation(
            job_id,
            generated_dir=GENERATED_DIR,
            script_path=script,
            node_binary=shutil.which("node"),
            timeout_seconds=180,
            env=os.environ.copy(),
        )
        refreshed = get_video_job_record(job_id) or {}
        response = {
            "job_id": job_id,
            "status": result.get("status", refreshed.get("status", "SUBMISSION_UNKNOWN")),
            "reused": bool(result.get("reused")),
            "message": refreshed.get("message", "Provider status checked."),
            "video_url": f"/api/generated/{job_id}" if refreshed.get("status") == "COMPLETED" else None,
            "download_url": f"/api/generated/{job_id}?download=1" if refreshed.get("status") == "COMPLETED" else None,
        }
        if result.get("error"):
            response["error"] = result["error"]
        return jsonify(response), 200
    except KeyError:
        return jsonify(error="No saved provider operation exists for this generation.", status="SUBMISSION_UNKNOWN"), 409
    except Exception as exc:
        app.logger.warning("Provider reconciliation failed for job %s: %s", job_id, exc)
        current = get_video_job_record(job_id) or {}
        return jsonify(
            error=(
                "Provider status could not be confirmed. No new generation was submitted. "
                "Keep this job and retry status checking; do not authorize another paid request yet."
            ),
            status=current.get("status", "SUBMISSION_UNKNOWN")
        ), 503


@app.get("/api/jobs")
def list_recent_video_jobs():
    configured_access_token = os.getenv("VIDEO_GENERATION_ACCESS_TOKEN", "").strip()
    supplied_access_token = request.headers.get("X-Owner-Token", "").strip()
    if not configured_access_token or not hmac.compare_digest(supplied_access_token, configured_access_token):
        return jsonify(error="Owner access token is missing or invalid. Enter the token configured privately in Render to view generation history."), 403
    mark_stale_video_jobs()
    jobs = []
    for job in list_video_job_records(20):
        job_id = job["job_id"]
        artifact_path = GENERATED_DIR / f"{job_id}.mp4"
        stored_uri = job.get("video_url") or ""
        if str(stored_uri).startswith("s3://"):
            try:
                artifact_available = object_exists(stored_uri)
            except Exception:
                app.logger.exception("Could not verify stored MP4 for job %s", job_id)
                artifact_available = False
            artifact_backend = "s3"
        else:
            artifact_available = job["status"] == "COMPLETED" and artifact_path.is_file()
            artifact_backend = "local"
        jobs.append({
            "job_id": job_id,
            "status": job["status"],
            "message": job.get("message"),
            "error": job.get("error"),
            "created_at": job.get("created_at"),
            "provider": job.get("provider"),
            "model": job.get("model"),
            "duration": job.get("duration"),
            "actual_duration_seconds": job.get("actual_duration_seconds"),
            "actual_width": job.get("actual_width"),
            "actual_height": job.get("actual_height"),
            "actual_frame_rate": job.get("actual_frame_rate"),
            "actual_video_codec": job.get("actual_video_codec"),
            "actual_has_audio": job.get("actual_has_audio"),
            "probe_error": job.get("probe_error"),
            "aspect_ratio": job.get("aspect_ratio"),
            "resolution": job.get("resolution"),
            "estimated_cost_usd": job.get("estimated_cost_usd"),
            "video_url": f"/api/generated/{job_id}" if job["status"] == "COMPLETED" else None,
            "download_url": f"/api/generated/{job_id}?download=1" if job["status"] == "COMPLETED" else None,
            "artifact_storage_backend": artifact_backend,
            "artifact_available": job["status"] == "COMPLETED" and artifact_available,
        })
    return jsonify(
        jobs=jobs,
        store=job_store_backend(),
        media_storage_backend=media_storage_backend(),
        media_storage_configured=media_storage_configured(),
    ), 200

def _parse_audio_gain(value, default, maximum, label):
    if value in (None, ""):
        return default
    try:
        gain = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} gain must be a number.") from exc
    if not math.isfinite(gain) or not 0 <= gain <= maximum:
        raise ValueError(f"{label} gain must be between 0 and {maximum}.")
    return round(gain, 3)


def _parse_audio_processing_options(source, prefix, label):
    def read(name):
        key = f"{prefix}_{name}_seconds" if prefix else f"{name}_seconds"
        return source.get(key, 0)

    def seconds(value, field, maximum):
        try:
            parsed = float(value or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} {field} must be a number.") from exc
        if not math.isfinite(parsed) or parsed < 0 or parsed > maximum:
            raise ValueError(f"{label} {field} must be between 0 and {maximum} seconds.")
        return round(parsed, 3)

    trim_start = seconds(read("trim_start"), "trim start", 3600)
    trim_end = seconds(read("trim_end"), "trim end", 3600)
    fade_in = seconds(read("fade_in"), "fade-in", 10)
    fade_out_start = seconds(read("fade_out_start"), "fade-out start", 3600)
    fade_out = seconds(read("fade_out"), "fade-out", 10)
    if trim_end and trim_end <= trim_start:
        raise ValueError(f"{label} trim end must be greater than trim start.")
    if trim_end:
        segment_length = trim_end - trim_start
        if fade_in + fade_out > segment_length:
            raise ValueError(f"{label} fade durations cannot exceed the trimmed audio length.")
        if fade_out and fade_out_start + fade_out > segment_length:
            raise ValueError(f"{label} fade-out must finish within the trimmed audio segment.")
    return {
        "trim_start_seconds": trim_start,
        "trim_end_seconds": trim_end,
        "fade_in_seconds": fade_in,
        "fade_out_start_seconds": fade_out_start,
        "fade_out_seconds": fade_out,
    }


def _save_optional_audio_upload(field_name, target_dir, max_bytes=MAX_AUDIO_FILE_BYTES, label=None):
    uploaded = request.files.get(field_name)
    if not uploaded or not uploaded.filename:
        return None
    safe_name = secure_filename(uploaded.filename)
    extension = Path(safe_name).suffix.lower()
    if extension not in ALLOWED_AUDIO_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_AUDIO_EXTENSIONS))
        raise ValueError(f"{label or field_name.title()} must use one of these formats: {allowed}.")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{field_name}{extension}"
    uploaded.save(target)
    if not target.is_file() or target.stat().st_size == 0:
        target.unlink(missing_ok=True)
        raise ValueError(f"The uploaded {label or field_name} file is empty.")
    if target.stat().st_size > max_bytes:
        target.unlink(missing_ok=True)
        limit_mb = max_bytes // (1024 * 1024)
        raise ValueError(f"Keep each {label or field_name} file at or below {limit_mb} MB.")
    return target


def _parse_sound_effect_specs(raw_value):
    if raw_value in (None, ""):
        return []
    try:
        items = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
    except json.JSONDecodeError as exc:
        raise ValueError("Timed sound-effect settings are not valid JSON.") from exc
    if not isinstance(items, list) or len(items) > MAX_SFX_CUES:
        raise ValueError(f"Add no more than {MAX_SFX_CUES} timed sound-effect cues.")
    specs = []
    seen_fields = set()
    allowed_fields = {f"sfx_{index}" for index in range(MAX_SFX_CUES)}
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Sound-effect cue {index} is invalid.")
        field_name = item.get("field_name")
        if not isinstance(field_name, str) or field_name not in allowed_fields or field_name in seen_fields:
            raise ValueError(f"Sound-effect cue {index} has an invalid upload field.")
        seen_fields.add(field_name)
        try:
            start_seconds = float(item.get("start_seconds", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Sound-effect cue {index} start time must be a number.") from exc
        if not 0 <= start_seconds <= 900:
            raise ValueError(f"Sound-effect cue {index} start time must be between 0 and 900 seconds.")
        gain = _parse_audio_gain(item.get("gain", 1.0), 1.0, 2.0, f"Sound-effect cue {index}")
        processing = _parse_audio_processing_options(item, "", f"Sound-effect cue {index}")
        specs.append({
            "field_name": field_name,
            "start_seconds": round(start_seconds, 3),
            "gain": gain,
            **processing,
        })
    return specs

@app.get("/api/projects")
def list_saved_projects():
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    return jsonify(
        projects=list_project_records(50),
        storage_backend=job_store_backend(),
        media_storage_backend=media_storage_backend(),
        media_storage_configured=media_storage_configured(),
        max_projects=50,
        max_project_bytes=MAX_PROJECT_BYTES,
    ), 200


def _project_audio_asset_references(project):
    state = project.get("state") or {}
    audio = state.get("audio") or {}
    references = []
    for kind in ("voiceover", "music"):
        asset_id = (audio.get(kind) or {}).get("asset_id")
        if asset_id:
            references.append((kind, asset_id))
    for cue in audio.get("sfx") or []:
        asset_id = (cue or {}).get("asset_id")
        if asset_id:
            references.append(("sfx", asset_id))
    return references


def _parse_cloud_audio_asset_map(raw_value):
    if raw_value in (None, ""):
        return {}
    try:
        mapping = json.loads(raw_value) if isinstance(raw_value, str) else raw_value
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Cloud audio asset references are not valid JSON.") from exc
    if not isinstance(mapping, dict) or len(mapping) > 8:
        raise ValueError("Cloud audio asset references must be a small JSON object.")
    result = {}
    for field_name, asset_id in mapping.items():
        if not isinstance(field_name, str) or not (
            field_name in {"voiceover", "music"}
            or (field_name.startswith("sfx_") and field_name[4:] in {str(i) for i in range(MAX_SFX_CUES)})
        ):
            raise ValueError("A cloud audio asset uses an invalid track name.")
        if not is_valid_project_id(asset_id):
            raise ValueError("A cloud audio asset ID is invalid.")
        result[field_name] = asset_id
    if len(set(result.values())) != len(result):
        raise ValueError("A cloud audio asset cannot be assigned to more than one track.")
    return result


def _resolve_cloud_audio_assets(project_id, raw_value, sound_effect_specs):
    mapping = _parse_cloud_audio_asset_map(raw_value)
    if not mapping:
        return {}
    if not is_valid_project_id(project_id):
        raise ValueError("Open the owning cloud project before using its stored audio assets.")
    project_record = get_project_record(project_id)
    if not project_record:
        raise ValueError("The cloud project for these audio assets was not found. Reopen the project and try again.")
    project = parse_project_payload(project_record["payload_json"], project_id)
    audio = (project.get("state") or {}).get("audio") or {}
    expected = {}
    for kind in ("voiceover", "music"):
        asset_id = (audio.get(kind) or {}).get("asset_id")
        if asset_id:
            expected[kind] = (asset_id, kind, "main")
    for cue in audio.get("sfx") or []:
        asset_id = (cue or {}).get("asset_id")
        if asset_id:
            slot = str((cue or {}).get("id"))
            expected["sfx_" + slot] = (asset_id, "sfx", slot)

    requested_fields = set(mapping)
    allowed_fields = {"voiceover", "music"} | {
        spec["field_name"] for spec in sound_effect_specs
    }
    if not requested_fields.issubset(allowed_fields):
        raise ValueError("A cloud SFX asset does not match a sound-effect cue in this export.")

    if not media_storage_configured():
        raise RuntimeError("Private S3-compatible storage is not configured; cloud audio cannot be assembled.")

    resolved = {}
    for field_name, asset_id in mapping.items():
        expected_reference = expected.get(field_name)
        if not expected_reference or expected_reference[0] != asset_id:
            raise ValueError(
                "The " + field_name + " asset is not linked to the saved cloud project. "
                "Save/update the cloud project after linking audio, then retry assembly."
            )
        _expected_id, expected_kind, expected_slot = expected_reference
        asset = get_project_asset_record(project_id, asset_id)
        if not asset or asset.get("kind") != expected_kind or str(asset.get("slot")) != expected_slot:
            raise ValueError("The " + field_name + " asset does not belong to the expected project audio slot.")
        try:
            if not object_exists(asset.get("storage_uri") or ""):
                raise ValueError("The stored " + field_name + " audio file is missing from private object storage.")
        except ValueError:
            raise
        except Exception as exc:
            app.logger.exception("Could not verify cloud audio asset %s", asset_id)
            raise RuntimeError("Private storage could not verify a cloud audio asset. Check bucket permissions.") from exc
        resolved[field_name] = {
            "asset_id": asset_id,
            "storage_uri": asset["storage_uri"],
            "file_name": asset["file_name"],
            "kind": asset["kind"],
            "slot": asset["slot"],
            "size_bytes": asset["size_bytes"],
        }
    return resolved


def _project_asset_is_referenced(project_id, asset_id):
    record = get_project_record(project_id)
    if not record:
        return False
    try:
        project = parse_project_payload(record["payload_json"], project_id)
    except ProjectPayloadError:
        # Fail closed: do not delete an asset if its owning project cannot be parsed.
        return True
    return any(reference_id == asset_id for _kind, reference_id in _project_audio_asset_references(project))


@app.get("/api/projects/<project_id>")
def get_saved_project(project_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id):
        return jsonify(error="Invalid project ID."), 400
    record = get_project_record(project_id)
    if not record:
        return jsonify(error="Cloud project was not found."), 404
    try:
        project = parse_project_payload(record["payload_json"], project_id)
    except ProjectPayloadError:
        app.logger.exception("Stored project %s failed validation", project_id)
        return jsonify(error="This saved project is damaged and cannot be opened. Import a JSON backup if available."), 500
    return jsonify(
        project=project,
        revision=record["revision"],
        created_at=record["created_at"],
        updated_at=record["updated_at"],
    ), 200


@app.put("/api/projects/<project_id>")
def save_cloud_project(project_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id):
        return jsonify(error="Invalid project ID."), 400
    raw_body = request.get_data(cache=True)
    if len(raw_body) > MAX_PROJECT_BYTES + 8192:
        return jsonify(error="Project request exceeds the 2 MB limit."), 413
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Send a JSON project and expected revision."), 400
    expected_revision = data.get("expected_revision")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
        return jsonify(error="Expected revision must be a non-negative integer (use 0 for a new project)."), 400
    try:
        project = normalize_project_payload(data.get("project"), project_id)
        for kind, asset_id in _project_audio_asset_references(project):
            asset = get_project_asset_record(project_id, asset_id)
            if not asset or asset.get("kind") != kind:
                raise ProjectPayloadError(
                    f"The saved {kind} asset reference is missing or belongs to another project. Re-upload that audio asset."
                )
        payload_json = serialize_project_payload(project, project_id)
        record = save_project_record(
            project_id, project["name"], payload_json, expected_revision
        )
    except ProjectPayloadError as exc:
        return jsonify(error=str(exc)), 400
    except ProjectRevisionConflict as exc:
        return jsonify(error=str(exc), code="revision_conflict"), 409
    except ProjectLimitExceeded as exc:
        return jsonify(error=str(exc), code="project_limit"), 409
    status_code = 201 if record["revision"] == 1 else 200
    return jsonify(
        project_id=project_id,
        revision=record["revision"],
        created_at=record["created_at"],
        updated_at=record["updated_at"],
    ), status_code


@app.get("/api/projects/<project_id>/assets")
def list_cloud_project_assets(project_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id):
        return jsonify(error="Invalid project ID."), 400
    if not get_project_record(project_id):
        return jsonify(error="Cloud project was not found."), 404
    return jsonify(
        assets=list_project_asset_records(project_id, 30),
        storage_backend=media_storage_backend(),
        media_storage_configured=media_storage_configured(),
        max_assets=30,
    ), 200


@app.post("/api/projects/<project_id>/assets")
def upload_cloud_project_asset(project_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id):
        return jsonify(error="Invalid project ID."), 400
    if not get_project_record(project_id):
        return jsonify(error="Save this project to the cloud before uploading audio assets."), 404
    if not media_storage_configured():
        return jsonify(error="Private cloud audio storage is not configured. Add the existing S3_BUCKET, S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY settings in Render; the bucket must remain private."), 503
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify(error="Choose an audio file to upload."), 400
    kind = str(request.form.get("kind", "")).strip().lower()
    slot = str(request.form.get("slot", "")).strip()
    if kind in {"voiceover", "music"}:
        if slot != "main":
            return jsonify(error="Voiceover and music assets must use the main slot."), 400
        max_bytes = MAX_AUDIO_FILE_BYTES
    elif kind == "sfx":
        if slot not in {str(index) for index in range(MAX_SFX_CUES)}:
            return jsonify(error="SFX slot must be between 0 and 5."), 400
        max_bytes = MAX_SFX_FILE_BYTES
    else:
        return jsonify(error="Asset kind must be voiceover, music or sfx."), 400
    safe_name = secure_filename(uploaded.filename)
    extension = Path(safe_name).suffix.lower()
    if extension not in ALLOWED_AUDIO_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_AUDIO_EXTENSIONS))
        return jsonify(error=f"Audio assets must use one of these formats: {allowed}."), 400

    work_dir = GENERATED_DIR / "project_asset_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    asset_id = uuid.uuid4().hex
    temporary_path = work_dir / f"{asset_id}{extension}"
    storage_uri = None
    try:
        uploaded.save(temporary_path)
        size_bytes = temporary_path.stat().st_size if temporary_path.is_file() else 0
        if size_bytes <= 0:
            return jsonify(error="The selected audio file is empty."), 400
        if size_bytes > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            return jsonify(error=f"Keep this {kind} file at or below {limit_mb} MB."), 413
        content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        storage_uri = upload_project_asset_file(
            temporary_path, project_id, asset_id, extension, content_type
        )
        record = save_project_asset_record(
            asset_id, project_id, kind, slot, safe_name, content_type,
            size_bytes, storage_uri,
        )
    except ProjectLimitExceeded as exc:
        if storage_uri:
            try:
                delete_project_asset_object(storage_uri)
            except Exception:
                app.logger.exception("Could not clean up rejected project asset %s", asset_id)
        return jsonify(error=str(exc), code="asset_limit"), 409
    except Exception as exc:
        if storage_uri:
            try:
                delete_project_asset_object(storage_uri)
            except Exception:
                app.logger.exception("Could not clean up failed project asset %s", asset_id)
        app.logger.exception("Project audio asset upload failed for %s", project_id)
        return jsonify(error="Could not store this audio asset in private object storage. Check bucket credentials and permissions."), 503
    finally:
        temporary_path.unlink(missing_ok=True)

    return jsonify(asset={
        "asset_id": record["asset_id"],
        "project_id": record["project_id"],
        "kind": record["kind"],
        "slot": record["slot"],
        "file_name": record["file_name"],
        "content_type": record["content_type"],
        "size_bytes": record["size_bytes"],
        "created_at": record["created_at"],
    }), 201


@app.get("/api/projects/<project_id>/assets/<asset_id>/file")
def download_cloud_project_asset(project_id, asset_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id) or not is_valid_project_id(asset_id):
        return jsonify(error="Invalid project or asset ID."), 400
    asset = get_project_asset_record(project_id, asset_id)
    if not asset:
        return jsonify(error="Project audio asset was not found."), 404
    max_bytes = MAX_SFX_FILE_BYTES if asset["kind"] == "sfx" else MAX_AUDIO_FILE_BYTES
    try:
        payload = read_project_asset_bytes(asset["storage_uri"], max_bytes=max_bytes)
    except Exception:
        app.logger.exception("Could not read private project audio asset %s", asset_id)
        return jsonify(error="The private audio asset could not be restored. Check object-storage permissions."), 503
    response = send_file(
        BytesIO(payload),
        mimetype=asset["content_type"],
        as_attachment=False,
        download_name=asset["file_name"],
        max_age=0,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.delete("/api/projects/<project_id>/assets/<asset_id>")
def delete_cloud_project_asset(project_id, asset_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id) or not is_valid_project_id(asset_id):
        return jsonify(error="Invalid project or asset ID."), 400
    asset = get_project_asset_record(project_id, asset_id)
    if not asset:
        return jsonify(error="Project audio asset was not found."), 404
    if _project_asset_is_referenced(project_id, asset_id):
        return jsonify(
            error="This asset is still referenced by the saved project. Replace or clear that audio track and save the cloud project before deleting the asset.",
            code="asset_in_use",
        ), 409
    try:
        delete_project_asset_object(asset["storage_uri"])
        delete_project_asset_record(project_id, asset_id)
    except Exception:
        app.logger.exception("Could not delete private project audio asset %s", asset_id)
        return jsonify(error="Could not delete the stored audio asset. Its library record was retained."), 503
    return jsonify(deleted=True, asset_id=asset_id), 200


@app.delete("/api/projects/<project_id>")
def delete_cloud_project(project_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not is_valid_project_id(project_id):
        return jsonify(error="Invalid project ID."), 400
    data = request.get_json(silent=True) or {}
    expected_revision = data.get("expected_revision")
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
        return jsonify(error="Expected revision must be a positive integer."), 400
    try:
        delete_project_record(project_id, expected_revision)
    except ProjectNotFoundError as exc:
        return jsonify(error=str(exc)), 404
    except ProjectRevisionConflict as exc:
        return jsonify(error=str(exc), code="revision_conflict"), 409
    except ProjectHasAssetsError as exc:
        return jsonify(error=str(exc), code="project_has_assets"), 409
    return jsonify(deleted=True, project_id=project_id), 200


@app.post("/api/assemble")
def create_assembly():
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403

    if request.mimetype == "multipart/form-data":
        data = request.form
    else:
        data = request.get_json(silent=True) or {}
    raw_job_ids = data.get("job_ids")
    if isinstance(raw_job_ids, str):
        try:
            source_job_ids = json.loads(raw_job_ids)
        except json.JSONDecodeError:
            return jsonify(error="The selected clip list is not valid JSON."), 400
    else:
        source_job_ids = raw_job_ids
    if not isinstance(source_job_ids, list) or not source_job_ids:
        return jsonify(error="Choose at least one completed scene clip from history."), 400
    if len(source_job_ids) > 30:
        return jsonify(error="An export can contain at most 30 scene clips."), 400
    if any(not _valid_media_id(job_id) for job_id in source_job_ids):
        return jsonify(error="One or more selected scene job IDs are invalid."), 400
    if len(set(source_job_ids)) != len(source_job_ids):
        return jsonify(error="The same scene clip cannot be added more than once."), 400
    aspect_ratio = str(data.get("aspect_ratio", "16:9"))
    if aspect_ratio not in {"16:9", "9:16"}:
        return jsonify(error="Choose 16:9 landscape or 9:16 vertical export."), 400
    try:
        voiceover_gain = _parse_audio_gain(data.get("voiceover_gain"), 1.0, 2.0, "Voiceover")
        music_gain = _parse_audio_gain(data.get("music_gain"), 0.18, 1.0, "Music")
        voiceover_options = _parse_audio_processing_options(data, "voiceover", "Voiceover")
        music_options = _parse_audio_processing_options(data, "music", "Music")
        sound_effect_specs = _parse_sound_effect_specs(data.get("sound_effects"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    project_id = str(data.get("project_id") or "").strip()
    try:
        cloud_audio_assets = _resolve_cloud_audio_assets(
            project_id, data.get("cloud_audio_assets"), sound_effect_specs
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except RuntimeError as exc:
        return jsonify(error=str(exc)), 503

    expected_sfx_fields = {item["field_name"] for item in sound_effect_specs}
    uploaded_sfx_fields = {key for key in request.files.keys() if key.startswith("sfx_")}
    cloud_sfx_fields = {key for key in cloud_audio_assets if key.startswith("sfx_")}
    if uploaded_sfx_fields & cloud_sfx_fields:
        return jsonify(error="Choose either a local upload or a stored cloud asset for each SFX cue, not both."), 400
    if uploaded_sfx_fields | cloud_sfx_fields != expected_sfx_fields:
        return jsonify(error="Each timed SFX cue must have exactly one local file or linked cloud asset."), 400
    for field_name in ("voiceover", "music"):
        uploaded = request.files.get(field_name)
        if field_name in cloud_audio_assets and uploaded and uploaded.filename:
            return jsonify(error="Choose either a local " + field_name + " upload or its linked cloud asset, not both."), 400

    source_durations = []
    for index, source_job_id in enumerate(source_job_ids, start=1):
        source_job = get_video_job_record(source_job_id)
        if not source_job or source_job.get("status") != "COMPLETED":
            return jsonify(error=f"Selected clip {index} is not a completed generation job."), 409
        source_duration = source_job.get("actual_duration_seconds") or source_job.get("duration")
        try:
            source_duration = float(source_duration)
        except (TypeError, ValueError):
            return jsonify(error=f"Selected clip {index} has no usable measured or requested duration. Reload history before assembling."), 409
        if not math.isfinite(source_duration) or source_duration <= 0:
            return jsonify(error=f"Selected clip {index} has no usable measured or requested duration. Reload history before assembling."), 409
        source_durations.append(source_duration)
        local_path = GENERATED_DIR / f"{source_job_id}.mp4"
        stored_uri = source_job.get("video_url") or ""
        if local_path.is_file() and local_path.stat().st_size > 0:
            continue
        if str(stored_uri).startswith("s3://"):
            try:
                if object_exists(stored_uri):
                    continue
            except Exception:
                app.logger.exception("Could not verify source clip %s", source_job_id)
        return jsonify(error=f"Selected clip {index} is not available. Reload history or regenerate the missing clip."), 409

    try:
        scene_edits = normalize_scene_edits(data.get("scene_edits"), source_durations)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    scene_summary = scene_edit_summary(scene_edits)
    try:
        subtitles = normalize_subtitles(
            data.get("subtitles"), scene_summary["final_duration_seconds"]
        )
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    assembly_id = uuid.uuid4().hex
    work_dir = GENERATED_DIR / "assembly_work" / assembly_id
    work_dir.mkdir(parents=True, exist_ok=True)
    subtitle_path = None
    subtitle_style = subtitles["style"] if subtitles else None
    try:
        voiceover_path = (
            None if "voiceover" in cloud_audio_assets
            else _save_optional_audio_upload("voiceover", work_dir, label="Voiceover")
        )
        music_path = (
            None if "music" in cloud_audio_assets
            else _save_optional_audio_upload("music", work_dir, label="Background music")
        )
        sound_effects = []
        for cue_index, spec in enumerate(sound_effect_specs, start=1):
            cloud_field = spec["field_name"] if spec["field_name"] in cloud_audio_assets else None
            cue_path = None
            if not cloud_field:
                cue_path = _save_optional_audio_upload(
                    spec["field_name"], work_dir,
                    max_bytes=MAX_SFX_FILE_BYTES,
                    label=f"Sound-effect cue {cue_index}",
                )
                if not cue_path:
                    raise ValueError(f"Choose an audio file for sound-effect cue {cue_index}.")
            sound_effects.append({
                "path": str(cue_path) if cue_path else None,
                "field_name": spec["field_name"],
                "cloud_asset_field": cloud_field,
                "start_seconds": spec["start_seconds"],
                "gain": spec["gain"],
                "trim_start_seconds": spec["trim_start_seconds"],
                "trim_end_seconds": spec["trim_end_seconds"],
                "fade_in_seconds": spec["fade_in_seconds"],
                "fade_out_start_seconds": spec["fade_out_start_seconds"],
                "fade_out_seconds": spec["fade_out_seconds"],
            })
        if subtitles:
            subtitle_path = str(write_srt_file(
                subtitles["captions"], work_dir / "captions.srt"
            ))
    except ValueError as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        return jsonify(error=str(exc)), 400

    audio_metadata = {
        "voiceover": bool(voiceover_path or "voiceover" in cloud_audio_assets),
        "music": bool(music_path or "music" in cloud_audio_assets),
        "voiceover_gain": voiceover_gain,
        "music_gain": music_gain,
        "voiceover_processing": voiceover_options,
        "music_processing": music_options,
        "sound_effects": [
            {
                "start_seconds": cue["start_seconds"], "gain": cue["gain"],
                "trim_start_seconds": cue["trim_start_seconds"],
                "trim_end_seconds": cue["trim_end_seconds"],
                "fade_in_seconds": cue["fade_in_seconds"],
                "fade_out_start_seconds": cue["fade_out_start_seconds"],
                "fade_out_seconds": cue["fade_out_seconds"],
            }
            for cue in sound_effects
        ],
        "scene_edits": scene_edits,
        "subtitles": {
            "count": len(subtitles["captions"]),
            "style": subtitles["style"],
        } if subtitles else None,
    }
    try:
        create_assembly_job(
            assembly_id,
            status="PROCESSING",
            message="Preparing your MP4 export…",
            created_at=time.time(),
            aspect_ratio=aspect_ratio,
            source_job_ids=json.dumps(source_job_ids),
            audio_tracks=json.dumps(audio_metadata),
        )
        thread = threading.Thread(
            target=run_assembly_job,
            args=(
                assembly_id, source_job_ids, aspect_ratio,
                str(voiceover_path) if voiceover_path else None,
                str(music_path) if music_path else None,
                voiceover_gain, music_gain, sound_effects,
                {
                    **{f"voiceover_{key}": value for key, value in voiceover_options.items()},
                    **{f"music_{key}": value for key, value in music_options.items()},
                },
                scene_edits,
                subtitle_path,
                subtitle_style,
                cloud_audio_assets,
            ),
            daemon=True,
        )
        thread.start()
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        try:
            update_assembly_job(
                assembly_id, status="FAILED", message="Could not start MP4 assembly",
                error=str(exc)[:1200]
            )
        except Exception:
            app.logger.exception("Could not persist assembly startup failure")
        app.logger.exception("Could not start assembly worker %s", assembly_id)
        return jsonify(error="Could not start the assembly worker. Please retry."), 500

    return jsonify(
        assembly_id=assembly_id, status="PROCESSING",
        aspect_ratio=aspect_ratio, source_count=len(source_job_ids),
        has_voiceover=bool(voiceover_path or "voiceover" in cloud_audio_assets),
        has_music=bool(music_path or "music" in cloud_audio_assets),
        has_sound_effects=bool(sound_effects), sound_effect_count=len(sound_effects),
        cloud_audio_assets_used=len(cloud_audio_assets),
        has_subtitles=bool(subtitles), subtitle_count=len(subtitles["captions"]) if subtitles else 0,
        crossfade_count=scene_summary["crossfade_count"],
        final_duration_seconds=scene_summary["final_duration_seconds"],
        provider="FFmpeg (local server processing)", estimated_cost_usd=0
    ), 202


@app.get("/api/assemble/<assembly_id>")
def get_assembly_status(assembly_id):
    if not owner_token_matches(request.headers.get("X-Owner-Token", "")):
        return jsonify(error="Owner access token is missing or invalid."), 403
    if not _valid_media_id(assembly_id):
        return jsonify(error="Invalid assembly ID."), 400
    mark_stale_assembly_jobs()
    job = get_assembly_job_record(assembly_id)
    if not job:
        return jsonify(error="Assembly job not found."), 404
    completed = job.get("status") == "COMPLETED"
    source_ids = json.loads(job.get("source_job_ids") or "[]")
    try:
        audio_tracks = json.loads(job.get("audio_tracks") or "{}")
    except (TypeError, json.JSONDecodeError):
        audio_tracks = {}
    return jsonify(
        assembly_id=assembly_id,
        status=job.get("status"),
        message=job.get("message"),
        error=job.get("error"),
        aspect_ratio=job.get("aspect_ratio"),
        source_count=len(source_ids),
        has_voiceover=bool(audio_tracks.get("voiceover")),
        has_music=bool(audio_tracks.get("music")),
        has_sound_effects=bool(audio_tracks.get("sound_effects")),
        sound_effect_count=len(audio_tracks.get("sound_effects") or []),
        has_subtitles=bool((audio_tracks.get("subtitles") or {}).get("count")),
        subtitle_count=int((audio_tracks.get("subtitles") or {}).get("count") or 0),
        crossfade_count=scene_edit_summary(audio_tracks.get("scene_edits") or [])["crossfade_count"],
        final_duration_seconds=scene_edit_summary(audio_tracks.get("scene_edits") or [])["final_duration_seconds"],
        video_url=_assembly_file_url(assembly_id, False) if completed else None,
        download_url=_assembly_file_url(assembly_id, True) if completed else None,
        storage_backend="s3" if str(job.get("output_uri") or "").startswith("s3://") else "local",
    ), 200


@app.get("/api/assemblies/<assembly_id>/file")
def serve_assembly_file(assembly_id):
    if not _valid_media_id(assembly_id):
        return jsonify(error="Invalid assembly ID."), 400
    try:
        expires = int(request.args.get("expires", "0"))
    except ValueError:
        return jsonify(error="Invalid or expired export link."), 403
    download = request.args.get("download") == "1"
    supplied_signature = request.args.get("signature", "")
    if expires < int(time.time()) or expires > int(time.time()) + 900:
        return jsonify(error="This export link has expired. Reload the assembly status to create a fresh link."), 403
    if not video_access_token_configured():
        return jsonify(error="Export links are disabled because the owner access token is not configured."), 503
    expected_signature = _assembly_signature(assembly_id, expires, download)
    if not supplied_signature or not hmac.compare_digest(supplied_signature, expected_signature):
        return jsonify(error="Invalid export link."), 403
    job = get_assembly_job_record(assembly_id)
    if not job or job.get("status") != "COMPLETED":
        return jsonify(error="This finished export is not available."), 404
    stored_uri = job.get("output_uri") or ""
    if str(stored_uri).startswith("s3://"):
        try:
            return redirect(
                presigned_video_url(stored_uri, download=download), code=302
            )
        except Exception:
            app.logger.exception("Could not sign stored assembly %s", assembly_id)
            return jsonify(error="The stored export could not be accessed. Check object-storage permissions."), 503
    path = ASSEMBLY_DIR / f"{assembly_id}.mp4"
    if not path.is_file():
        return jsonify(error="The export is no longer on this server. Configure durable media storage before creating more exports."), 404
    return send_file(
        path, mimetype="video/mp4", as_attachment=download,
        download_name=f"reference2video-export-{assembly_id[:8]}.mp4"
    )


@app.get("/api/generated/<job_id>")
def serve_generated_video(job_id):
    job = get_video_job_record(job_id)
    if not job or job.get("status") != "COMPLETED":
        return jsonify(error="This generated video is not available."), 404

    stored_uri = job.get("video_url") or ""
    if str(stored_uri).startswith("s3://"):
        try:
            signed_url = presigned_video_url(
                stored_uri, download=request.args.get("download") == "1"
            )
        except Exception:
            app.logger.exception("Could not create a private media URL for job %s", job_id)
            return jsonify(error="The stored MP4 could not be accessed. Check the S3-compatible storage credentials and bucket permissions."), 503
        return redirect(signed_url, code=302)

    path = GENERATED_DIR / f"{job_id}.mp4"
    if not path.is_file():
        return jsonify(error="The generated file is no longer on this server. Configure durable media storage before generating more clips."), 404
    return send_file(path, mimetype="video/mp4", as_attachment=request.args.get("download") == "1",
                     download_name=f"reference2video-{job_id[:8]}.mp4")


@app.get("/health")
def health():
    return jsonify(
        status="ok",
        app="Reference2Video",
        video_provider=VIDEO_PROVIDER,
        video_model=VIDEO_MODEL,
        video_api_configured=bool(os.getenv("AI_GATEWAY_API_KEY", "").strip()),
        paid_generation_enabled=paid_generation_enabled(),
        video_access_token_configured=video_access_token_configured(),
        video_generation_ready=paid_generation_enabled() and video_access_token_configured() and bool(os.getenv("AI_GATEWAY_API_KEY", "").strip()),
        node_available=bool(shutil.which("node")),
        video_sdk_installed=(ROOT / "node_modules" / "ai" / "package.json").exists(),
        ffmpeg_available=bool(available_ffmpeg_binary()),
        ffmpeg_installable=bool(shutil.which("node") and shutil.which("npm")),
        ffprobe_available=bool(available_ffprobe_binary()),
        ffprobe_installable=bool(shutil.which("node") and shutil.which("npm")),
        job_store_backend=job_store_backend(),
        media_storage_backend=media_storage_backend(),
        media_storage_configured=media_storage_configured(),
        gemini_api_configured=bool(os.getenv("GEMINI_API_KEY", "").strip())
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")), debug=False)
