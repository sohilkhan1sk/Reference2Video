"""Private S3-compatible object storage for generated MP4 artifacts.

Works with Cloudflare R2, AWS S3, Backblaze B2 S3 API, and compatible services.
If the required environment variables are absent, callers can keep using local
temporary storage. Buckets must remain private; downloads use short-lived
presigned GET URLs.
"""
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

_REQUIRED = ("S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY")


def _settings():
    values = {name: os.getenv(name, "").strip() for name in _REQUIRED}
    endpoint = os.getenv("S3_ENDPOINT_URL", "").strip() or None
    region = os.getenv("S3_REGION", "").strip() or ("auto" if endpoint else "us-east-1")
    prefix = os.getenv("S3_PREFIX", "reference2video").strip().strip("/")
    if not prefix:
        prefix = "reference2video"
    return values, endpoint, region, prefix


def media_storage_configured():
    values, _endpoint, _region, _prefix = _settings()
    return all(values.values())


def media_storage_backend():
    return "s3" if media_storage_configured() else "local"


def _client():
    if not media_storage_configured():
        raise RuntimeError(
            "S3-compatible media storage is not configured. Set S3_BUCKET, "
            "S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY in the server environment."
        )
    import boto3
    from botocore.config import Config

    values, endpoint, region, _prefix = _settings()
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id=values["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=values["S3_SECRET_ACCESS_KEY"],
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=10,
            read_timeout=120,
            retries={"max_attempts": 4, "mode": "standard"},
        ),
    )


def _key_for_job(job_id, folder="clips"):
    _values, _endpoint, _region, prefix = _settings()
    safe_id = "".join(ch for ch in str(job_id) if ch.isalnum() or ch in "-_")
    if not safe_id or safe_id != str(job_id):
        raise ValueError("Invalid media job ID for object storage.")
    if folder not in {"clips", "exports"}:
        raise ValueError("Invalid media folder.")
    return f"{prefix}/{folder}/{safe_id}.mp4"


def upload_video_file(path, job_id):
    """Upload an MP4 privately and return its internal s3:// storage URI."""
    values, _endpoint, _region, _prefix = _settings()
    key = _key_for_job(job_id)
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Generated MP4 does not exist: {file_path}")
    with file_path.open("rb") as stream:
        _client().put_object(
            Bucket=values["S3_BUCKET"],
            Key=key,
            Body=stream,
            ContentType="video/mp4",
            ContentDisposition=f'inline; filename="reference2video-{job_id}.mp4"',
        )
    return f"s3://{values['S3_BUCKET']}/{key}"


def upload_assembly_file(path, assembly_id):
    """Upload a finished project MP4 under the private exports/ prefix."""
    values, _endpoint, _region, _prefix = _settings()
    key = _key_for_job(assembly_id, folder="exports")
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"Finished assembly does not exist: {file_path}")
    with file_path.open("rb") as stream:
        _client().put_object(
            Bucket=values["S3_BUCKET"],
            Key=key,
            Body=stream,
            ContentType="video/mp4",
            ContentDisposition=f'inline; filename="reference2video-export-{assembly_id}.mp4"',
        )
    return f"s3://{values['S3_BUCKET']}/{key}"


def _bucket_and_key(storage_uri):
    values, _endpoint, _region, prefix = _settings()
    parsed = urlsplit(str(storage_uri or ""))
    key = parsed.path.lstrip("/")
    allowed_prefixes = (f"{prefix}/clips/", f"{prefix}/exports/", f"{prefix}/projects/")
    if parsed.scheme != "s3" or parsed.netloc != values["S3_BUCKET"]:
        raise ValueError("The stored media reference does not match the configured bucket.")
    if not key.startswith(allowed_prefixes) or ".." in key.split("/"):
        raise ValueError("The stored media reference is outside the configured media folders.")
    if key.startswith(f"{prefix}/projects/"):
        relative = key[len(f"{prefix}/"):]
        parts = relative.split("/")
        if (
            len(parts) != 4 or parts[0] != "projects" or parts[2] != "assets"
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", parts[1])
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}\.(mp3|wav|m4a|aac|ogg|flac|opus|aiff)", parts[3], re.I)
        ):
            raise ValueError("The stored project-asset reference is invalid.")
    return values["S3_BUCKET"], key


def download_video_file(storage_uri, destination):
    """Download a private clip/export to a temporary local file."""
    bucket, key = _bucket_and_key(storage_uri)
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    _client().download_file(bucket, key, str(target))
    if not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("Object storage returned an empty MP4 file.")
    return target


def object_exists(storage_uri):
    """Check an object's metadata without downloading its contents."""
    from botocore.exceptions import ClientError

    bucket, key = _bucket_and_key(storage_uri)
    try:
        _client().head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as exc:
        error = getattr(exc, "response", {}).get("Error", {})
        status = getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = str(error.get("Code", ""))
        if code in {"404", "NoSuchKey", "NotFound"} or status == 404:
            return False
        raise


def presigned_video_url(storage_uri, download=False):
    """Create a short-lived URL for a private MP4; never make the bucket public."""
    bucket, key = _bucket_and_key(storage_uri)
    try:
        expires = int(os.getenv("S3_PRESIGNED_URL_TTL_SECONDS", "3600"))
    except ValueError:
        expires = 3600
    expires = max(60, min(expires, 604800))
    filename = Path(key).name
    disposition = "attachment" if download else "inline"
    return _client().generate_presigned_url(
        "get_object",
        Params={
            "Bucket": bucket,
            "Key": key,
            "ResponseContentType": "video/mp4",
            "ResponseContentDisposition": f'{disposition}; filename="{filename}"',
        },
        ExpiresIn=expires,
    )


_AUDIO_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac", ".opus", ".aiff"}


def _project_asset_key(project_id, asset_id, extension):
    _values, _endpoint, _region, prefix = _settings()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(project_id or "")):
        raise ValueError("Invalid project ID for object storage.")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(asset_id or "")):
        raise ValueError("Invalid project asset ID for object storage.")
    extension = str(extension or "").lower()
    if extension not in _AUDIO_EXTENSIONS:
        raise ValueError("Unsupported project audio asset extension.")
    return f"{prefix}/projects/{project_id}/assets/{asset_id}{extension}"


def upload_project_asset_file(path, project_id, asset_id, extension, content_type):
    """Upload one audio asset to a private project-scoped object key."""
    values, _endpoint, _region, _prefix = _settings()
    if not media_storage_configured():
        raise RuntimeError("Private S3-compatible storage is required for cloud audio assets.")
    file_path = Path(path)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNotFoundError("Project audio asset is empty or missing.")
    key = _project_asset_key(project_id, asset_id, extension)
    with file_path.open("rb") as stream:
        _client().put_object(
            Bucket=values["S3_BUCKET"],
            Key=key,
            Body=stream,
            ContentType=content_type or "application/octet-stream",
            ContentDisposition=f'inline; filename="{asset_id}{extension}"',
        )
    return f"s3://{values['S3_BUCKET']}/{key}"


def _project_asset_bucket_and_key(storage_uri):
    bucket, key = _bucket_and_key(storage_uri)
    _values, _endpoint, _region, prefix = _settings()
    if not key.startswith(f"{prefix}/projects/"):
        raise ValueError("The storage reference is not a project audio asset.")
    return bucket, key


def read_project_asset_bytes(storage_uri, max_bytes=20 * 1024 * 1024):
    """Read a small private audio object for an owner-authenticated browser restore."""
    bucket, key = _project_asset_bucket_and_key(storage_uri)
    response = _client().get_object(Bucket=bucket, Key=key)
    body = response.get("Body")
    try:
        content_length = int(response.get("ContentLength") or 0)
        if content_length > max_bytes:
            raise ValueError("Stored project audio asset exceeds the allowed size.")
        payload = body.read(max_bytes + 1)
        if len(payload) > max_bytes:
            raise ValueError("Stored project audio asset exceeds the allowed size.")
        if not payload:
            raise RuntimeError("Object storage returned an empty project audio asset.")
        return payload
    finally:
        if body and hasattr(body, "close"):
            body.close()


def download_project_asset_file(storage_uri, destination, max_bytes=20 * 1024 * 1024):
    """Stream one private project audio object to a server-side assembly workspace."""
    bucket, key = _project_asset_bucket_and_key(storage_uri)
    response = _client().get_object(Bucket=bucket, Key=key)
    body = response.get("Body")
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        content_length = int(response.get("ContentLength") or 0)
        if content_length > max_bytes:
            raise ValueError("Stored project audio asset exceeds the allowed size.")
        total = 0
        with target.open("wb") as stream:
            while True:
                chunk = body.read(min(1024 * 1024, max_bytes + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("Stored project audio asset exceeds the allowed size.")
                stream.write(chunk)
        if total <= 0:
            raise RuntimeError("Object storage returned an empty project audio asset.")
        return target
    except Exception:
        target.unlink(missing_ok=True)
        raise
    finally:
        if body and hasattr(body, "close"):
            body.close()


def delete_project_asset_object(storage_uri):
    """Delete one project audio object; metadata deletion is handled by job_store."""
    bucket, key = _bucket_and_key(storage_uri)
    _client().delete_object(Bucket=bucket, Key=key)
    return True
