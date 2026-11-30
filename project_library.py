"""Validation and serialization for owner-private Reference2Video projects."""
import json
import math
import re
import time

MAX_PROJECT_BYTES = 2 * 1024 * 1024
MAX_PROJECTS = 50
_PROJECT_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_SECRET_KEY = re.compile(r"(token|api[_-]?key|secret|password|authorization|credential)", re.I)


class ProjectPayloadError(ValueError):
    pass


def is_valid_project_id(value):
    return isinstance(value, str) and bool(_PROJECT_ID.fullmatch(value))


def _number(value, label, minimum=0, maximum=1e15):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProjectPayloadError(label + " must be a number.")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ProjectPayloadError(label + " is outside the allowed range.")
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise ProjectPayloadError(label + " is outside the allowed range.")
    return number


def _sanitize(value, depth=0):
    if depth > 30:
        raise ProjectPayloadError("Project data is nested too deeply.")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if len(value) > 20000:
            raise ProjectPayloadError("A project text field exceeds 20,000 characters.")
        return value
    if isinstance(value, (int, float)):
        try:
            finite = math.isfinite(float(value))
        except (OverflowError, ValueError):
            finite = False
        if not finite:
            raise ProjectPayloadError("Project data contains a non-finite number.")
        return value
    if isinstance(value, list):
        if len(value) > 2000:
            raise ProjectPayloadError("A project array contains too many entries.")
        return [_sanitize(item, depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 2000:
            raise ProjectPayloadError("A project object contains too many fields.")
        cleaned = {}
        for key, child in value.items():
            if not isinstance(key, str) or len(key) > 100:
                raise ProjectPayloadError("A project field name is invalid.")
            if _SECRET_KEY.search(key) or key in {"__proto__", "prototype", "constructor"}:
                continue
            cleaned[key] = _sanitize(child, depth + 1)
        return cleaned
    raise ProjectPayloadError("Project data contains an unsupported value.")


def normalize_project_payload(raw, expected_project_id, touch_updated_at=True):
    if not is_valid_project_id(expected_project_id):
        raise ProjectPayloadError("Invalid project ID.")
    if not isinstance(raw, dict):
        raise ProjectPayloadError("The project payload must be a JSON object.")

    project = _sanitize(raw)
    if type(project.get("schema_version")) is not int or project["schema_version"] != 1:
        raise ProjectPayloadError("Unsupported project schema version. This server supports version 1.")
    if project.get("project_id") != expected_project_id:
        raise ProjectPayloadError("The project ID in the URL must match the project payload.")

    name = project.get("name")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise ProjectPayloadError("Project name must contain 1–80 characters.")
    project["name"] = name.strip()

    state = project.get("state")
    if not isinstance(state, dict):
        raise ProjectPayloadError("The project does not contain valid editing state.")
    storyboard = state.get("storyboard")
    if not isinstance(storyboard, dict):
        raise ProjectPayloadError("The project does not contain a saved storyboard.")
    ideas = storyboard.get("ideas")
    if not isinstance(ideas, list) or not 1 <= len(ideas) <= 10:
        raise ProjectPayloadError("A project must contain 1–10 storyboard concepts.")
    for index, idea in enumerate(ideas):
        if not isinstance(idea, dict):
            raise ProjectPayloadError("Storyboard concept " + str(index + 1) + " is invalid.")
        scenes = idea.get("scenes")
        if not isinstance(scenes, list) or len(scenes) > 200:
            raise ProjectPayloadError("Each storyboard concept must contain no more than 200 scenes.")

    audio = state.get("audio", {})
    if not isinstance(audio, dict):
        raise ProjectPayloadError("Audio settings are invalid.")
    for track_name in ("voiceover", "music"):
        track = audio.get(track_name, {})
        if track is not None and not isinstance(track, dict):
            raise ProjectPayloadError(track_name.title() + " settings are invalid.")
        asset_id = (track or {}).get("asset_id")
        if asset_id and not is_valid_project_id(asset_id):
            raise ProjectPayloadError(track_name.title() + " asset reference is invalid.")

    selected = state.get("selected_idea", 0)
    if isinstance(selected, bool) or not isinstance(selected, int) or not 0 <= selected < len(ideas):
        raise ProjectPayloadError("The selected storyboard concept is invalid.")

    assembly = state.get("assembly", {})
    if not isinstance(assembly, dict):
        raise ProjectPayloadError("Assembly settings are invalid.")
    queue = assembly.get("queue", [])
    if not isinstance(queue, list) or len(queue) > 100:
        raise ProjectPayloadError("A project can reference at most 100 generated clips.")
    seen = set()
    for job_id in queue:
        if not is_valid_project_id(job_id):
            raise ProjectPayloadError("A generated clip reference contains an invalid job ID.")
        if job_id in seen:
            raise ProjectPayloadError("A generated clip cannot appear more than once in a project.")
        seen.add(job_id)

    audio = state.get("audio", {})
    if not isinstance(audio, dict):
        raise ProjectPayloadError("Audio settings are invalid.")
    sfx = audio.get("sfx", [])
    if not isinstance(sfx, list) or len(sfx) > 6:
        raise ProjectPayloadError("A project can contain at most six sound-effect references.")
    for index, cue in enumerate(sfx, start=1):
        if not isinstance(cue, dict):
            raise ProjectPayloadError("Sound-effect cue " + str(index) + " is invalid.")
        asset_id = cue.get("asset_id")
        if asset_id and not is_valid_project_id(asset_id):
            raise ProjectPayloadError("Sound-effect cue " + str(index) + " asset reference is invalid.")

    subtitles = state.get("subtitles", {})
    if not isinstance(subtitles, dict):
        raise ProjectPayloadError("Subtitle settings are invalid.")
    cues = subtitles.get("cues", [])
    if not isinstance(cues, list) or len(cues) > 200:
        raise ProjectPayloadError("A project can contain at most 200 subtitle cues.")
    for index, cue in enumerate(cues):
        if not isinstance(cue, dict):
            raise ProjectPayloadError("Subtitle cue " + str(index + 1) + " is invalid.")
        start = _number(cue.get("start"), "Subtitle start", 0, 3600)
        end = _number(cue.get("end"), "Subtitle end", 0, 3600)
        text = cue.get("text", "")
        if not isinstance(text, str) or len(text) > 220 or len(text.splitlines()) > 2:
            raise ProjectPayloadError("Subtitle cue " + str(index + 1) + " must fit within two lines and 220 characters.")
        if end <= start:
            raise ProjectPayloadError("Subtitle cue " + str(index + 1) + " must end after it starts.")

    created_at = project.get("created_at", int(time.time() * 1000))
    project["created_at"] = _number(created_at, "Project creation time")
    if touch_updated_at:
        project["updated_at"] = int(time.time() * 1000)
    else:
        updated_at = project.get("updated_at", project["created_at"])
        project["updated_at"] = _number(updated_at, "Project update time")
    return project


def serialize_project_payload(project, expected_project_id):
    normalized = normalize_project_payload(project, expected_project_id)
    serialized = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(serialized.encode("utf-8")) > MAX_PROJECT_BYTES:
        raise ProjectPayloadError("Project JSON exceeds the 2 MB server limit.")
    return serialized


def parse_project_payload(serialized, expected_project_id):
    if not isinstance(serialized, str) or len(serialized.encode("utf-8")) > MAX_PROJECT_BYTES:
        raise ProjectPayloadError("Stored project JSON is empty or exceeds the 2 MB limit.")
    try:
        raw = json.loads(serialized)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ProjectPayloadError("Stored project JSON is invalid.") from exc
    return normalize_project_payload(raw, expected_project_id, touch_updated_at=False)
