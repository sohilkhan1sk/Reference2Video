# Reference2Video — AI Creative Studio

Reference2Video is a browser-based Flask app for reference-video analysis, three original creative concepts, editable scene storyboards, JSON export, and optional per-scene AI video generation.

## Current workflow

1. Upload a reference video (MP4, MOV, WEBM, MKV or AVI; maximum 50 MB).
2. Gemini analyzes the visual language, editing rhythm, camera, color, graphics, audio and structure.
3. Review three original concepts and choose one.
4. Edit every scene prompt manually and export the storyboard JSON.
5. Optionally generate individual scene clips with Wan v3.0. Every clip requires a per-scene checkbox and browser confirmation. The server also has an owner-controlled safety switch; paid generation is disabled unless explicitly enabled in Render.
6. Load completed clips from history, arrange them in storyboard order, set per-scene trim in/out points and hard-cut/crossfade transitions, optionally upload narration and background music, and export a 9:16 or 16:9 MP4 with FFmpeg.

## Private cloud project library

The Project Manager now has an owner-private server library in addition to browser-local autosave and portable JSON backup.

- Use the same owner access token already required by clip history. Cloud endpoints require it in the `X-Owner-Token` header; the token is read from the password field for each request and is never saved in a project, local storage, or the cloud database.
- Cloud operations are explicit: Save/update, Refresh, Open and Delete. Browser autosave remains local-only and never silently uploads project changes.
- Projects are stored in the `saved_projects` table in the same database selected by `DATABASE_URL`. PostgreSQL is recommended for durable Render storage. If the app uses SQLite, cloud projects are stored on the server's local filesystem and may be lost when a Render instance is replaced or redeployed.
- The library accepts up to 50 projects, with a 2 MB JSON limit per project. Server-side validation removes secret-named fields, validates the schema and timeline bounds, and rejects malformed IDs.
- Each project has an integer revision. Updates and deletes use optimistic concurrency checks; if another browser saves a newer revision, the stale save is rejected with HTTP 409 rather than silently overwriting the newer project.
- The library stores storyboard and editing metadata. Reference video bytes are not uploaded; selected audio files can be uploaded separately to the private project-asset store described below. Generated clip IDs reconnect through existing job history and private media storage. Deleting a cloud project does not delete generated clips or MP4 exports.
- This is a single-owner workspace protected by one shared owner token, not a multi-user account system. Anyone who knows that token can access the entire project library. Keep it private and use a long random value.

No new API key or paid provider request is required for project storage. Set `DATABASE_URL` to a Render PostgreSQL connection string if cloud projects must survive service restarts and redeploys.

### Private cloud audio assets

Cloud projects can now retain voiceover, background music and timed SFX in a separate private S3-compatible object store.

- First save the project to the private cloud library. Then explicitly click **Upload selected audio** to upload the current voiceover, music and SFX files. Browser autosave never uploads media.
- Storage uses the existing `S3_BUCKET`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, optional `S3_ENDPOINT_URL`, `S3_REGION` and `S3_PREFIX` settings. The bucket must remain private. Cloudflare R2, AWS S3, Backblaze B2 S3 API and compatible endpoints are supported by the existing S3 client.
- No new secret or provider credential is required. If the S3 settings are absent, project metadata still works but cloud audio upload returns HTTP 503 with a setup explanation; local assembly uploads continue to work as before.
- Each voiceover/music file is limited to 20 MB; each SFX file is limited to 10 MB. A project may retain up to 30 assets. Supported formats are MP3, WAV, M4A, AAC, OGG, FLAC, OPUS and AIFF.
- Project metadata stores only an asset ID, original filename and track settings. The audio bytes are stored under the private `projects/<project-id>/assets/` object prefix. Opening a cloud project does not download these files. The assembly request sends only the linked asset IDs; the owner-token-protected server verifies that each ID is still referenced by that saved project and matches its kind/slot, then streams the object directly into the temporary FFmpeg workspace. The optional **Restore for browser preview** action downloads a copy only when local waveform or browser audio preview is needed.
- Replacing a local audio file clears its previous asset link. Upload the replacement and save the cloud project to link the new asset. Unused older assets can be selected and deleted from the asset manager. An asset that is still referenced by the saved project cannot be deleted.
- Asset deletion is separate from project deletion. A cloud project with retained audio assets cannot be deleted until those assets are explicitly removed; generated clips and exports are never deleted by this workflow.
- Portable JSON imports create a new project ID and intentionally clear cloud asset IDs, because private assets belong to the original cloud project. The local filenames/settings remain as a reminder to reselect or upload the media for the imported copy.
- Browser preview downloads remain owner-token protected and use `Cache-Control: no-store`; server-side assembly reads from the private bucket without exposing storage URIs or presigned URLs to the browser. Temporary assembly copies are removed when the worker finishes.

The existing project database must be PostgreSQL for durable project/asset metadata on Render, and the existing private S3-compatible bucket must be configured for durable audio bytes. No new paid AI service is called by upload, restore, or delete.

For server-side cloud audio assembly, `POST /api/assemble` may include `project_id` and a JSON `cloud_audio_assets` object such as `{"voiceover":"<asset-id>","music":"<asset-id>","sfx_0":"<asset-id>"}`. These IDs are checked against the saved project and the corresponding `kind`/`slot` record before the job starts. Do not send an S3 URI from the browser. Local multipart audio files remain supported as a fallback; a track must use either a local upload or one cloud asset, never both. The worker downloads linked objects directly to its private temporary workspace, enforces the same 20 MB voiceover/music and 10 MB SFX limits, passes them to FFmpeg, and deletes the temporary copies when assembly finishes.

## Video provider, model and cost

- Provider: Vercel AI Gateway, routed to Alibaba Cloud.
- Model ID: `alibaba/wan-v3.0-video`.
- Required secret: `AI_GATEWAY_API_KEY` (store only in Render Environment).
- Required owner switch: `ENABLE_PAID_VIDEO_GENERATION=true`. It defaults to false.
- Required owner-only access secret: `VIDEO_GENERATION_ACCESS_TOKEN`. The public page asks for this token; it is held only in the page field and sent over HTTPS with each approved request. It is not saved in browser storage.
- Published Alibaba Cloud Singapore international list rates: 480p $0.05/second, 720p $0.10/second, 1080p $0.20/second. The app shows an estimate before each request. Gateway rates, promotions, taxes and final billing may differ; verify the live provider price before approval.
- Vercel's model page says eligible free users who have not made a payment may receive $5 of credits every 30 days. Eligibility and terms can change; this is not unlimited free video generation.

Pricing references:
- [Vercel AI Gateway — Wan v3.0](https://vercel.com/ai-gateway/models/wan-v3.0-video)
- [Alibaba Cloud Model Studio — Wan 3.0 pricing](https://www.alibabacloud.com/help/en/model-studio/wan3-0-video)

**No paid generation is started by analysis or storyboard creation.** To use it, the owner must first add the API key and deliberately enable the server switch; then each individual scene still requires the user to review the prompt, tick approval and confirm the estimated charge.

## Render deployment

Build command:

```bash
pip install -r requirements.txt
```

Recommended build command to preinstall both the video SDK and the portable FFmpeg binary instead of waiting for the first clip generation or export:

```bash
pip install -r requirements.txt && npm install --omit=dev --no-audit --no-fund
```

Start command:

```bash
gunicorn app:app --bind 0.0.0.0:$PORT --timeout 180
```

The current app can install the Node AI SDK on the first approved video request if Render did not install it during the build. Node.js and npm must be available on the instance.

Required Render environment variables:
- `GEMINI_API_KEY` — required for reference analysis.
- `GEMINI_MODEL` — optional; defaults are defined in `app.py`.

Optional paid video generation (all three settings are required):
- `AI_GATEWAY_API_KEY` — required for Wan v3.0.
- `ENABLE_PAID_VIDEO_GENERATION` — leave unset or false to keep generation locked; set to `true` only after accepting provider costs.
- `VIDEO_GENERATION_ACCESS_TOKEN` — a long random owner-only secret. Generate one locally, for example with `python -c "import secrets; print(secrets.token_urlsafe(32))"`, add it privately to Render, then enter the same value in the Owner Access Token field in the studio. Do not put it in GitHub, a public prompt, or chat.

Never commit API keys or send them in chat.

## Features and limitations

- Reference uploads up to 50 MB.
- Gemini video analysis and three original concepts.
- Editable scene prompts and storyboard JSON export.
- Per-scene duration, aspect ratio and resolution controls.
- Per-scene approval checkbox, confirmation prompt and approximate cost estimate.
- Background clip-generation jobs, in-page MP4 preview and download.
- Owner-only recent generation history, persisted job status and resume-tracking controls.
- Select completed clips from history, reorder them, and assemble a multi-scene MP4 in 9:16 or 16:9 with optional narration and background music.
- Assembly jobs are stored in the same SQLite/PostgreSQL database as clip-generation jobs.
- 9:16 and 16:9 final export options (scene-generation controls also support square clips).

## Video job history storage

The app now stores video-generation job metadata in a database instead of keeping it only in a Python dictionary. It supports two modes:

- **PostgreSQL (recommended for a deployed service):** set `DATABASE_URL` to a Render PostgreSQL connection string. The app uses `psycopg` and creates the `video_jobs` and `assembly_jobs` tables automatically. Job status, model, format, timestamps, estimates, source clip order and errors survive app restarts.
- **SQLite fallback:** if `DATABASE_URL` is not set, the app creates `reference2video.sqlite3` in the project directory. This is convenient for local development, but Render's free web-service filesystem is ephemeral; the SQLite file may be lost when the instance is replaced or redeployed.

The **Load history** panel is protected by the same `VIDEO_GENERATION_ACCESS_TOKEN` as paid generation. It lists the latest 20 jobs and lets the owner resume polling a still-running job. Abandoned `PROCESSING` jobs are marked interrupted after 20 minutes (the current worker timeout is 11 minutes).

## FFmpeg multi-scene MP4 assembly

The owner can load recent generation history, add available completed clips to an assembly queue, reorder the queue with the up/down controls, and select a final 16:9 or 9:16 canvas. The server checks that every selected clip is completed and still available before starting the job.

- Assembly is a server-side FFmpeg operation; it does not call Wan, Gemini, or the AI Gateway and does not create a video-provider generation charge.
- Each queued scene can be trimmed using source-file in/out seconds (trim out 0 means the measured source end). The server validates trim bounds against ffprobe metadata, falling back to the requested generation duration only for older/unprobed jobs.
- Each scene can use a hard cut or a 0.25–2.0 second crossfade into the next scene. FFmpeg groups hard-cut runs, then applies the crossfade filter between groups; overlapping crossfades are rejected when a scene is too short. The final scene always ends with a cut.
- The export preset is H.264 MP4, 30 fps, 720p (1280×720 landscape or 720×1280 portrait), and fast-start metadata.
- Each clip is normalized to the same output canvas. The full source frame is preserved; mismatched aspect ratios are padded with black rather than aggressively cropped.
- Optional user-supplied narration and background music can be mixed into the final export. Voiceover is padded to the video length; background music loops to the end and is automatically ducked under narration.
- Add up to six separate timed sound-effect cues. Each cue has its own uploaded audio file, start time in seconds (0–900), and gain (0–200%). FFmpeg delays each cue to the selected timestamp and mixes all cues into the final AAC track.
- The audio timeline shows a time ruler, separate voiceover/music/SFX lanes, source-trimmed durations, fade regions, waveform summaries and a movable playhead. The browser can play a synchronized local preview from the playhead, including trimmed voiceover, looping music and timed SFX. Selected audio files are decoded locally and are uploaded only when the owner starts assembly. Browser codec support can vary; a track that cannot be decoded may still be accepted by FFmpeg during export. The synchronized scene-video monitor uses ffprobe-measured source durations, applies the selected scene trims to its seek positions, and shares the shortened crossfade-aware timeline with audio preview. During a crossfade it plays two muted video elements at once: the outgoing clip remains the opaque base layer while the incoming clip's opacity rises linearly across the same overlap window used by FFmpeg. This provides a true two-layer browser blend; minor frame-timing differences can still occur because browser decoding is separate from the server export. Source clip audio is muted to avoid double playback.
- The manual subtitle editor supports up to 200 timed caption cues, each with a start/end time against the final trimmed timeline and at most two lines of text. Its visual caption lane places overlapping cues on separate rows, supports drag-to-move and edge trimming in 0.1-second increments, and lets you split a selected caption at the playhead or merge two neighboring selected captions. The timeline is a browser editing aid; the existing caption inputs and server-side validation remain authoritative. Choose top, middle or bottom placement, white/yellow/cyan text, and a size relative to output height. Captions are burned into both 16:9 and 9:16 MP4s after scene joins/crossfades and before audio muxing. This is a server-side FFmpeg operation and does not call an AI provider. The selected FFmpeg binary must include the subtitles filter compiled with libass (--enable-libass); the assembly worker checks this before processing and returns an actionable error if the filter is unavailable. Set FFMPEG_PATH to a full FFmpeg build with libass support when needed. Caption text is validated as plain text and ASS override braces are neutralized. Captions are burned in, not selectable subtitle tracks; automatic speech recognition, auto-captioning and TTS are not included.
- Supported extensions: MP3, WAV, M4A, AAC, OGG, FLAC, OPUS and AIFF. Voiceover/music files are limited to 20 MB each; SFX cues are limited to 10 MB each; keep the total multipart request below the 50 MB server limit (the UI warns at 48 MB). Voiceover and music start at 00:00 after source trimming. Each voiceover/music/SFX track supports a source trim start and optional trim end (0 means use the source end), fade-in duration, and fade-out start plus duration. Fade-out start is measured in seconds from the beginning of the trimmed track. Trim points are limited to 0–3600 seconds and fades to 0–10 seconds; when a trim end is specified, the server verifies that fades fit within the selected segment. Music loops to the video end and ducks under narration; an explicit music fade-out can silence it at the chosen time. Uploads live in the temporary assembly workspace and are deleted when that worker finishes. TTS, generated music and final audio mastering are not included yet. Manual timed subtitles are supported as burned-in captions; automatic speech recognition and TTS are not included. Final audio is AAC at 48 kHz / 192 kbps.
- Up to 30 completed scene clips can be included in one export. FFmpeg uses CPU, memory, temporary disk space and may take several minutes on a free web instance.

The app uses the ffmpeg-static npm package as a portable Linux binary. It attempts to install the package lazily when the first assembly is requested if FFmpeg is not already available. Node.js and npm must be present for that fallback. To avoid a first-use install, use the recommended Render build command above. For a local installation, either install FFmpeg on the system or set FFMPEG_PATH to its executable path. The /health endpoint reports whether FFmpeg is already available and whether Node/npm can install it.

Completed exports are stored under the private S3-compatible exports/ prefix when object storage is configured. Otherwise, they remain in the temporary Render filesystem and should be downloaded before a restart or redeploy. Assembly playback/download links are signed and expire after 15 minutes.

API:
- POST /api/assemble — owner-token protected; accepts multipart fields job_ids (JSON array), scene_edits (JSON array aligned with job_ids; each item has trim_start_seconds, trim_end_seconds where 0 means source end, transition_after cut|crossfade, and transition_duration_seconds), aspect_ratio, voiceover_gain, music_gain, voiceover_trim_start_seconds, voiceover_trim_end_seconds, voiceover_fade_in_seconds, voiceover_fade_out_start_seconds, voiceover_fade_out_seconds, equivalent music_* fields, sound_effects (JSON array of {field_name,start_seconds,gain,trim_start_seconds,trim_end_seconds,fade_in_seconds,fade_out_start_seconds,fade_out_seconds}), optional voiceover/music files, and up to six SFX files named sfx_0 through sfx_5. JSON-only requests remain supported for silent exports.
- GET /api/assemble/<assembly_id> — owner-token protected job status.
- GET /api/assemblies/<assembly_id>/file — short-lived signed playback/download link returned by the status endpoint.


## Manual subtitle editing and burned-in captions

The caption editor can prefill editable draft cues from the currently selected storyboard and the user's scene-text edits. Voice-over is split into readable two-line cues; on-screen text can be added as separate cues. When the assembly queue contains one valid completed clip per storyboard scene, draft times are proportionally mapped to the current measured/trimmed clip durations and crossfade offsets. Otherwise the original storyboard time ranges are used and the editor warns that timing needs manual review. Prefill runs locally in the browser, makes no Gemini/ASR/TTS request, and deliberately leaves “Burn into export” unchecked; every cue remains editable before export.

The assembly editor includes an optional caption panel. Enable it, add timed cues, and set each cue's start/end seconds against the **final trimmed/crossfaded timeline**. Up to 200 cues are accepted; each cue is limited to two lines and 220 characters. Choose top/middle/bottom placement, white/yellow/cyan text, and a font-size ratio that scales with the selected 720p output height.

- Captions are previewed as a text overlay on the synchronized scene monitor at the current playhead.
- On export, the server validates all cue ranges against the computed final timeline, writes a temporary SRT file, and burns it into the joined silent MP4 before the optional narration/music/SFX mux.
- The same caption timing is used for 16:9 (1280×720) and 9:16 (720×1280); font size and margins scale with output height.
- This is manual caption editing with optional storyboard-derived draft prefill. Speech-to-text/ASR, automatic transcription, editable caption animation and separate selectable subtitle streams are not included.
- Burn-in requires an FFmpeg build that contains the subtitles filter with libass support (--enable-libass). The worker checks the configured binary before processing. If the check fails, set FFMPEG_PATH to a full FFmpeg build with libass; non-captioned assembly continues to work with the existing binary.
- Caption text is validated and style choices are allow-listed. User text cannot pass arbitrary ASS style overrides into the FFmpeg filter.

No new API key, provider account or paid AI request is needed for manual captions.

## Durable generated-video storage

Generated MP4s can now be uploaded to a **private S3-compatible object bucket** after the provider finishes rendering. Supported targets include Cloudflare R2, AWS S3, and other S3-compatible services. The bucket is never made public: the app redirects playback/download requests to short-lived presigned GET URLs.

Set these variables in Render Environment (or your local `.env`):

- `S3_BUCKET` — private bucket name.
- `S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` — credentials restricted to this bucket and the `S3_PREFIX` path.
- `S3_ENDPOINT_URL` — required for R2 and most compatible providers; omit for standard AWS S3.
- `S3_REGION` — use `auto` for Cloudflare R2, or the bucket's region for AWS S3.
- `S3_PREFIX` — optional object prefix; defaults to `reference2video`.
- `S3_PRESIGNED_URL_TTL_SECONDS` — optional signed-link lifetime; defaults to 3600 seconds and is clamped to 60–604800 seconds.

### Cloudflare R2 example

1. Create a private R2 bucket; do not enable public access.
2. Create an R2 S3 API token with Object Read & Write permission scoped to that bucket.
3. Copy the account-specific S3 endpoint shown by Cloudflare.
4. Add the bucket, access key, secret, endpoint, and `S3_REGION=auto` to Render Environment.
5. Save the settings and wait for Render to restart. The public `/health` endpoint reports only whether storage is configured; it never returns credentials.

Example values (replace every placeholder; do not commit real values):

```dotenv
S3_ENDPOINT_URL=https://YOUR_ACCOUNT_ID.r2.cloudflarestorage.com
S3_BUCKET=your-private-video-bucket
S3_ACCESS_KEY_ID=your_r2_access_key
S3_SECRET_ACCESS_KEY=your_r2_secret_key
S3_REGION=auto
S3_PREFIX=reference2video
S3_PRESIGNED_URL_TTL_SECONDS=3600
```

For AWS S3, omit `S3_ENDPOINT_URL`, set `S3_REGION` to the bucket's region, and use an IAM access key with `s3:PutObject` and `s3:GetObject` permissions restricted to the configured prefix. S3 `HeadObject` checks are authorized by `s3:GetObject`.

If these settings are absent, the app safely falls back to local storage and displays a warning. If an upload fails after a provider has already generated a clip, the app marks the clip completed and keeps the local MP4 rather than encouraging a second paid generation; download it before the next redeploy. The history endpoint checks object availability, and completed clip links create a new short-lived signed URL when opened.

**Remaining limitations:** job metadata is still in SQLite unless `DATABASE_URL` is configured; no Render PostgreSQL instance is currently provisioned. Analysis jobs remain in process memory. The FFmpeg export supports uploaded narration, looping/ducked background music, timed SFX, per-track source trimming and fade-in/fade-out. The browser also provides local waveform summaries and synchronized audio preview; this preview does not exactly reproduce FFmpeg music ducking, limiting or AAC encoding. TTS, generated music, subtitles and final audio mastering are not included. Actual FFmpeg execution on the Render instance and an S3-backed export have not yet been verified.


## Measured generated-clip metadata and preview timing

After the video provider returns an MP4, the worker runs `ffprobe` against the actual file and stores its measured duration, pixel dimensions, frame rate, video codec and whether an audio stream is present. The preview sequence and audio timeline use this measured duration instead of the requested clip length, so scene boundaries are based on the encoded media.

- The requested duration remains stored separately for cost/audit history and as a backward-compatible fallback for older jobs.
- Existing SQLite and PostgreSQL databases are migrated automatically when the app starts.
- If `ffprobe` is unavailable or the MP4 cannot be inspected, the generated clip is still marked completed (the provider request may already have been billed). The job records the probe warning and the preview falls back to the requested duration rather than asking the user to generate again.
- The project installs `@w6s/ffprobe-static` with npm. The package exposes a platform-specific binary path; the app can also use a system `ffprobe` or an explicit `FFPROBE_PATH`.
- Add `FFPROBE_PATH` only when you manage the binary yourself. No API key or paid provider request is needed for probing.

The metadata probe itself has not been exercised against a real provider-generated clip in this repository's automated tests; its parser and failure handling are unit-tested with mocked ffprobe responses. A live Render/MP4 probe should be verified after deployment.


## Saved projects and portable project JSON

The Project Manager stores up to 20 projects in the current browser's local storage. It saves the selected Gemini storyboard (including manual scene edits), selected concept, generated clip job IDs and queue order, trim/crossfade settings, audio gain/trim/fade settings, SFX cue timing, subtitle text/timing/style, and the selected export aspect ratio.

- **Save project** stores the current editing state on this browser. It is not cloud sync; browser storage clearing, private browsing or switching devices can remove or hide local saves.
- **Export project JSON** creates a portable .r2v.json backup (maximum 2 MB). **Import project JSON** opens it as a new working copy; save it locally if you want it in the browser's project list.
- Project files contain media references, not media bytes. The original reference video and voiceover/music/SFX files must be selected again after reopening. The UI explicitly marks saved audio files that need re-selection and blocks assembly until those files are selected again.
- Generated clips are referenced by generation-job ID. After reopening, enter the owner access token manually and click **Load history** to reconnect the clip metadata and available MP4s. Missing or expired server media cannot be reconstructed from project JSON.
- The owner access token, AI_GATEWAY_API_KEY, GEMINI_API_KEY, and other secret/credential fields are excluded from the project schema and never saved or exported.
- Local project storage is limited to 20 projects and 2 MB per project. The portable JSON format uses schema version 1; unsupported future schema versions are rejected instead of being silently misread.
- **Debounced local auto-save:** after a project has been saved or imported, edits to scene prompts, project name, clip queue/order and trims/transitions, audio controls, SFX cues, subtitle text/style and caption-timeline edits are saved to the active browser project after 900 ms without further edits. A new analysis is not automatically added to the project list until you first save or import it.
- Auto-save flushes when the tab is hidden or closed. If browser storage is full or unavailable, the editor shows an error and warns before leaving; switching projects or starting a new analysis is blocked until the current changes can be saved. The manual **Save project** and **Export project JSON** controls remain available.
- Auto-save is browser-local only. It is not cloud sync and does not upload source media or call an AI provider.

Saving, importing, auto-saving or exporting a project makes no Gemini, Wan, TTS, transcription or other paid provider request.


## Export both aspect ratios

The assembly panel includes **Export both formats** in addition to the single-format export. It runs two independent FFmpeg assembly jobs sequentially—16:9 landscape (1280×720) followed by 9:16 portrait (720×1280)—using the same scene queue, trim/crossfade edits, uploaded audio tracks and subtitle cues. Sequential execution avoids running two CPU/memory-heavy FFmpeg processes at the same time on a small web instance. Each output has its own progress/result card and download link; if one fails, the other is still attempted.

The batch action locks assembly editing controls while the two jobs run so both outputs use the same settings. It restores the user's selected preview aspect ratio afterward. This is server-side FFmpeg processing only: it does not call Gemini, Wan, TTS or another paid AI provider. The two finished MP4s consume separate storage space. The user must still download temporary local-storage exports before a Render restart/redeploy, or configure the private S3-compatible bucket for durable output storage.


## Cloud audio to real FFmpeg export integration test

The CI suite now exercises the complete server-side cloud-audio export path without contacting a paid AI provider or a production storage account.

- The test creates a synthetic silent scene MP4 and synthetic WAV voiceover, music and SFX using the same bundled `ffmpeg-static` binary used by the app.
- It starts an in-process Moto S3 service, creates a private test bucket, and uses the real `media_store.py` S3 adapter to upload the source clip and project audio assets.
- It creates a saved project and completed scene-job record in a temporary SQLite database, then submits the normal owner-authenticated `POST /api/assemble` request with cloud asset IDs only.
- The real background assembly worker downloads the clip and all three audio assets from the S3-compatible test bucket, runs the real FFmpeg normalize/concat/audio-mix pipeline, and uploads the resulting MP4 back to the private test bucket.
- The audio mux is explicitly bounded to the final trimmed/crossfaded video duration, so looped music and padded audio filters cannot keep the export running indefinitely.
- The test downloads each completed export, uses ffprobe to verify the expected 1280×720 and 720×1280 dimensions and an audio stream, and runs FFmpeg volume detection to reject a silent audio output.
- It also checks that the worker removes its temporary cloud-audio workspace and local export after the durable upload succeeds.

Run locally after installing the production and test dependencies:

```bash
python -m pip install -r requirements.txt -r requirements-test.txt
npm install --no-package-lock --no-audit --no-fund
python -m unittest discover -s tests -v
```

The integration test uses Moto's in-process S3 implementation; it does not prove compatibility with a particular live R2/S3 account. CI uses real FFmpeg/ffprobe binaries and synthetic media, not Wan-generated footage. It makes no Gemini, Wan, AI Gateway, TTS or transcription request and has no provider-generation cost. Render deployment and a production bucket/export still require a separate live smoke test.
