# ytAuto — Project Context

> **Purpose of this file:** A living, single-source-of-truth describing what
> ytAuto is, how every module fits together, and the conventions / invariants
> the codebase relies on. Update this file whenever architecture, module
> responsibilities, data shapes, CLI commands, or external dependencies change.
>
> Last updated: 2026-05-29 (Phase 1+2+quality: reframe overhaul, single-pass encode, compilation mode added)

---

## 1. Project at a glance

**ytAuto** is a semi-automated YouTube **Shorts factory** for the
Entrepreneurship / B2B niche. It ingests long-form podcasts/interviews,
identifies viral 25–45s moments with an LLM, reframes them to 9:16, burns
animated captions, and uploads to YouTube with jittered scheduling.

Transformative-content posture (for YouTube's 2025+ inauthentic-content
policy / YPP eligibility) rests on the LLM-generated unique
title/description/tags + face-tracked 9:16 reframe + animated captions —
not on a separately-recorded human voice intro (the intro layer was
removed in favor of a fully unattended pipeline).

**Stated goal:** 1,000 subs + 10M Shorts views in 90 days → YPP monetization.

### High-level dataflow

```
URL → yt-dlp ─► faster-whisper ─► Groq Llama (detect) ─► ffmpeg cut
   ─► MediaPipe face-track + ffmpeg reframe (9:16) ─► ASS captions burn
   ─► YouTube Data API v3 upload
```

Every stage caches its output via a content-hashed filename, so re-running a
stage is a no-op when inputs are unchanged.

---

## 2. Repo layout

```
ytAuto/
├── pyproject.toml         # package metadata, deps, console-script entry
├── config.example.yaml    # template; user copies → config.yaml
├── README.md              # user-facing docs
├── CONTEXT.md             # ← this file (developer-facing)
├── .gitignore
├── data/                  # all artifacts (gitignored except .gitkeep)
│   ├── sources/           # downloaded mp4s
│   ├── transcripts/       # whisper JSON (segments + word timings)
│   ├── clips/             # raw cuts
│   ├── processed/         # reframed + captioned 9:16 mp4s
│   ├── final/             # ready-to-upload mp4s (== processed/; legacy dir kept)
│   ├── queue.json         # review-queue state (Pydantic-serialized)
│   └── youtube_token.json # OAuth refresh token (after `ytauto auth`)
├── scripts/
│   ├── auth_standalone.py # OAuth flow w/o importing ytauto (no heavy deps)
│   ├── run_daily.sh       # cron wrapper for `ytauto run`
│   └── upload_jittered.sh # cron wrapper for `ytauto upload --jitter`
└── src/ytauto/
    ├── __init__.py        # __version__ = "0.1.0"
    ├── cli.py             # Typer entry point — every user-facing command
    ├── pipeline.py        # process_url(): orchestrates ingest→...→captions
    ├── ingest.py          # yt-dlp download + channel listing
    ├── discover.py        # yt-dlp search + velocity/duration/age filters (Phase 1)
    ├── analytics.py       # YouTube Analytics API v2 client (Phase 2)
    ├── transcribe.py      # faster-whisper word-level transcription
    ├── detect.py          # Groq LLM viral-moment detection + repair/clamp
    ├── clip.py            # ffmpeg frame-accurate cut
    ├── reframe.py         # MediaPipe face track → ffmpeg 9:16 crop + zoom
    ├── compile.py         # ffmpeg xfade concatenation for montage compilations
    ├── captions.py         # ASS subtitle generation + ffmpeg burn
    ├── metadata.py         # build YouTube title/description/tags
    ├── upload.py          # YouTube Data API v3 OAuth + resumable upload
    ├── queue.py           # Pydantic-backed JSON review queue
    ├── config.py          # YAML+env Pydantic config loader
    └── utils.py           # logger, ffmpeg helpers, hashing, ASS timestamp
```

---

## 3. Module deep-dive

### 3.1 `config.py`

- **`PROJECT_ROOT`** = parent of `src/` (resolved from `__file__`).
- **`DATA_DIR`** = `PROJECT_ROOT / "data"`.
- Loads `config.yaml` (optional — defaults to empty dict) and `.env` via
  `python-dotenv`.
- Pydantic models: `Config`, `ChannelConfig`, `Branding`, `SourceConfig`,
  `PipelineConfig` (now includes `compilation`, `compilation_total_seconds`,
  `compilation_min_clips`, `compilation_segment_min`, `compilation_segment_max`),
  `UploadConfig`.
- Secrets injected from env: `GROQ_API_KEY`, `GROQ_MODEL`
  (default `llama-3.3-70b-versatile`), `LOG_LEVEL`.
- `ensure_data_dirs()` creates `sources/`, `transcripts/`, `clips/`,
  `processed/`, `final/`.
- **Edge case handled:** if `sources:` block in YAML has all entries
  commented out it parses to `None`; we coerce to `[]` before validation.

### 3.2 `queue.py`

- Single JSON file: `data/queue.json`.
- **`Status`** enum: `processed`, `ready`, `uploaded`, `skipped`, `failed`.
  - `READY` = has `final_path` — eligible for upload. New pipeline runs
    set this directly on success; `final_path == processed_path`.
  - `PROCESSED` is **legacy / back-compat only** (was the pre-intro
    intermediate state); kept in the enum so older `queue.json` files
    written before the intro layer was removed still load. `mark-ready`
    promotes any leftover PROCESSED items.
- **`ClipItem`** fields:
  `id, source_url, source_title, start, end, hook, reason,
   suggested_title, suggested_description, suggested_tags,
   processed_path, final_path, status, youtube_id,
   created_at, uploaded_at, metrics`.
- **`Queue`** methods: `load()`, `save()`, `add(**fields)` (auto-increments
  `next_id`), `get(id)`, `by_status(s)`, `already_processed(url)`.
- `already_processed(url)` is the de-dup guard the pipeline uses to skip
  source URLs that have already been ingested.

### 3.3 `ingest.py`

- `download_video(url) -> (Path, info_dict)` via `yt-dlp`.
- **Format selection prefers H.264 (avc1) over AV1**: YouTube's AV1 streams
  are typically 30-50% lower bitrate at the same resolution, which directly
  hurts the re-encoded output quality. Falls back gracefully:
  `bestvideo[h<=1080][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]
   / bestvideo[h<=1080][ext=mp4]+bestaudio[ext=m4a]
   / bestvideo[h<=1080]+bestaudio
   / best[h<=1080] / best`.
- Output template uses a 10-char URL hash so the same URL always resolves to
  the same file (caching).
- `list_channel_videos(url, max_count)` = `extract_flat` mode; reconstructs
  full `https://youtube.com/watch?v=…` URLs from bare ids.

### 3.4 `transcribe.py`

- Lazy global `_model_cache` dict keyed by `f"{model_size}:{device}"` —
  loads only on first use; reuses across pipeline calls in same process.
- `compute_type`: `"int8"` on CPU, `"float16"` on CUDA.
- Always requests `word_timestamps=True` and `vad_filter=True`,
  `beam_size=1`.
- **Output JSON shape** (consumed by `detect.py` and `captions.py`):
  ```json
  {
    "text": "...",
    "segments": [{"start": 0.0, "end": 3.2, "text": "..."}, ...],
    "words":    [{"start": 0.0, "end": 0.4, "word": "hello"}, ...]
  }
  ```
- Cache key: `f"{video.stem}__{short_hash(str(video))}.json"`.

### 3.5 `detect.py`

- Calls Groq via the official `groq` SDK (`response_format={"type":"json_object"}`).
- System prompt is built from `cfg.channel.niche`, `cfg.channel.audience_description`,
  `cfg.pipeline.clips_per_source`, `clip_min_seconds`, `clip_max_seconds`.
- Transcript is presented as compact `[start.s-end.s] text` lines, capped at
  60_000 chars.
- **Return contract from LLM:** `{"clips": [{start, end, hook, reason,
  suggested_title, suggested_description, suggested_tags}]}`.
- **Repair logic** (critical — LLMs commonly return only the hook timestamps):
  - If `end - start < clip_min_seconds`, extend `end` forward to the
    midpoint of the configured min/max range, capped at total transcript
    duration. Drop only if even after extending, the clip is still too short
    or runs off the end.
  - Always clamp `end` to `min(end, start + clip_max_seconds, total_duration)`.
- Defaults missing fields (`hook`, `reason`, `suggested_*`) to empty.

### 3.6 `clip.py`

- `extract_clip(source, start, end, tag) -> Path`.
- Uses ffmpeg `-ss` (input-side seek) + `-t` for re-encoded **frame-accurate**
  cuts. We deliberately re-encode (not stream-copy): `libx264 -preset medium
  -crf 18 -c:a aac -b:a 192k -movflags +faststart`.
- Cached at `data/clips/{source.stem[:40]}__{tag}_{hash}.mp4`.

### 3.7 `reframe.py` — face-tracked vertical reframe

- **Constants:** `TARGET_W=1080`, `TARGET_H=1920`,
  `HOOK_ZOOM_DURATION=1.5s`, `HOOK_ZOOM_AMOUNT=0.06` (6%).
  `SAMPLE_EVERY=0.2s`, `MAX_KEYFRAMES=60`, `DEAD_ZONE=0.04`,
  `CROP_EDGE_MARGIN=0.10`.
- **Algorithm:**
  1. `_track_face_centers`: cv2 + MediaPipe `FaceDetection(model_selection=1)`.
     Sample every ~0.2s (was 0.4s), pick the largest face per sample, store
     normalized X-center. Sticky tracking: when a sample has no face, hold
     the last X.
  2. `_smooth_ema`: EMA with `alpha = cfg.pipeline.reframe_smoothing` (default
     now **0.3**; was 0.85). Lower alpha means the crop follows the speaker
     responsively rather than lagging behind.
  3. `_apply_dead_zone`: prevents tiny face movements (breathing, nodding,
     glancing) from shifting the crop. Only updates the anchor point when
     the face moves more than `DEAD_ZONE` (4% of frame width) from the
     previous anchor.
  4. `_apply_edge_cushion`: quadratically pushes face centers away from the
     outer 8% of the frame so the crop has built-in breathing room and the
     speaker's face isn't at the literal edge of the output.
  5. `_build_crop_expr`:
     - 9:16 width from a 16:9 source: `crop_w = src_h * 9/16`. If the source
       is already narrower, use full `src_w`.
     - Builds a **Catmull-Rom cubic spline** ffmpeg expression for crop X
       over time using nested `if(lt(t,Ti),...)`. C¹ continuous — no velocity
       jumps at keyframe boundaries (was piecewise-linear which caused a
       perceptible lurch every ~1.5s).
     - Caps keyframes at **60** (was 30) for finer-grained camera motion.
     - Evaluated via Horner's method: `((a3*τ + a2)*τ + a1)*τ + a0` for
       compact expression size.
     - Falls back to linear interpolation when ≤2 keyframes.
     - CROP_EDGE_MARGIN clamps the crop left position so the face center
       stays at least 10% from the crop window edge.
     - **Comma-escape gotcha**: ffmpeg uses `,` as filter separator; commas
       *inside* `if(...)` args must be `\\,`-escaped.
  6. Filter chain: `crop=W:H:Xexpr:0` → scale to 1080x1920 with
     `force_original_aspect_ratio=decrease` + black pad → hook zoom-in.
- **`compute_reframe_filter(clip_path, smoothing)`** — new function that
  returns the filter graph string without running ffmpeg. Used by the
  pipeline for single-pass reframe+captions.
- **Hook zoom-in** filter (`HOOK_ZOOM_FILTER`): time-varying `scale=…eval=frame:flags=bicubic`
  followed by a centered `crop=1080:1920`. Single-quoted size expressions
  protect commas inside `max()` (do **not** add backslashes — they pass
  through literally and break the expression). `bicubic` is used because it
  is visually identical to lanczos for a 6% upscale and ~30% faster.
- Output cached at `data/processed/{stem}__vert_{hash}.mp4`. Final encode is
  `libx264 -preset medium -crf 18 -c:a copy -movflags +faststart`.

### 3.8 `captions.py` — ASS animated word-by-word captions

- Uses **Advanced SubStation Alpha (ASS)** because it supports inline color
  override + scale animation per character/word.
- ASS color encoding is `&HAABBGGRR` (alpha-blue-green-red).
- **Style** `Viral`: `Impact 112pt, white fill, black outline=8, shadow=4 @
  50% alpha, bold, MarginV=440, Alignment=2`.
- Words are grouped into 2-3-word chunks, breaking on terminal punctuation
  (`. , ! ?`). For each chunk, emits one Dialogue line per active word; the
  active word gets:
  ```
  {\c&H00FFFF&\t(0,90,\fscx122\fscy122)}WORD{\c&HFFFFFF&\fscx100\fscy100}
  ```
  → yellow color + a 90ms pop scale to 122% (the snappy "viral" feel).
- After the last word's active period, holds the chunk briefly with no
  highlight.
- **`burn_captions` now accepts `pre_vf` and `offset` parameters:**
  - `pre_vf`: optional video filter string applied *before* subtitles (used
    for single-pass reframe+captions in the pipeline — one ffmpeg call instead
    of two separate re-encodes).
  - `offset`: shifts all ASS timestamps by the given number of seconds (used
    in compilation mode so each segment's captions align after concatenation).
- **ffmpeg path-escaping workaround:** subtitle paths on Windows/with colons
  break the `subtitles=` filter. We `cd` into the ASS file's directory and
  reference by basename.
- Final pass also **normalizes audio to YouTube's −14 LUFS target**:
  `loudnorm=I=-14:LRA=11:TP=-1.5` (single-pass; fine for talk audio).
- Output: `data/processed/{stem}__cap_{hash}.mp4`.

### 3.9 `metadata.py` — YouTube metadata builder

- `build_title(item)`: prefers `suggested_title`, falls back to `hook`,
  then `"Founder insight"`. Hard-cap 95 chars (YouTube limit is 100; Shorts
  best ≤ 60).
- `build_description(cfg, item)`: `body + credit + hashtags`.
  - `cfg.channel.branding.credit_template` is `.format()`ed with both
    `source_url` and `source_title` (extra kwargs are silently ignored, so
    older templates referencing only `{source_url}` still work).
  - `#shorts` is **always first** in the hashtag list (signals Shorts
    format to YouTube). Pool is shuffled to avoid templating fingerprints;
    capped at 4 extra tags → final list is up to 5 hashtags
    (`["#shorts"] + pool[:4]`). Description capped at 4900 chars (YT limit 5000).
- `build_tags(cfg, item)`: dedupe-preserving merge of LLM-suggested tags +
  hashtag pool (with `#` stripped). Capped at 15.

### 3.10 `upload.py` — YouTube Data API v3

- Scopes: `["https://www.googleapis.com/auth/youtube.upload"]`.
- `CLIENT_SECRET_PATH = PROJECT_ROOT / "client_secret.json"` (user-provided).
- `TOKEN_PATH = DATA_DIR / "youtube_token.json"`.
- `_get_credentials()`:
  1. Load token → if valid, use it.
  2. If expired with `refresh_token`, refresh + persist.
  3. Otherwise raise (telling the user to run `ytauto auth`).
- `run_oauth_flow()`: `InstalledAppFlow.run_local_server(port=0)` — opens a
  browser; saves token. (Headless flow via SSH tunnel lives in
  `scripts/auth_standalone.py`.)
- `upload_clip(cfg, item, video_path) -> youtube_id`:
  - Body: `snippet{title, description, tags, categoryId}` +
    `status{privacyStatus, selfDeclaredMadeForKids=False}`.
  - `MediaFileUpload(chunksize=-1, resumable=True, mimetype="video/mp4")`.
  - Loops `request.next_chunk()` logging progress %.
  - Sets `item.uploaded_at` on success.

### 3.11 `pipeline.py` — orchestrator

`process_url(cfg, url) -> list[int]` — returns IDs of clips that **completed successfully**. Failed clips are still added to the queue with `Status.FAILED` but are excluded from the return list.

**Two modes:**

1. **Single-clip mode (default):** Each LLM candidate → one upload-ready Short.
   - `extract_clip` → `compute_reframe_filter` + `burn_captions(pre_vf=...)`
     in a **single pass** (was two separate re-encodes). The reframe filter
     graph is computed but applied during caption burn, saving one encode cycle.
   - Each clip lands in the queue with status `READY`.

2. **Compilation mode** (`pipeline.compilation = true`):
   - `_select_non_overlapping`: picks the best non-overlapping clips whose
     total duration fits within `compilation_total_seconds`.
   - Each segment: `extract_clip` → `compute_reframe_filter` +
     `burn_captions(pre_vf=..., offset=cumulative)` — captions are timestamp-
     shifted so they align after concatenation.
   - `concat_with_transitions` stitches all segments with 0.5s crossfade
     using ffmpeg's `xfade` filter.
   - A single queue item is created for the compiled montage.

### 3.12 `compile.py` — ffmpeg xfade concatenation

- `concat_with_transitions(clip_paths, fade_duration=0.5) -> Path`
- Uses ffmpeg's `xfade=transition=fade:duration=0.5:offset=…` filter to
  crossfade adjacent clips.
- Computes offsets from `ffprobe_duration()` for each input clip.
- Cached via content hash of the concatenated input paths.
- Falls back to a single input clip when `len(clip_paths) == 1`.

### 3.13 `cli.py` — Typer commands

| Command | Behavior |
|---|---|
| `ytauto auth` | Calls `run_oauth_flow()`. **Now requests both upload + yt-analytics scopes** — re-run if upgrading from pre-Phase-2. |
| `ytauto process <url>` | `process_url()` for one URL. |
| `ytauto run` | Iterates `cfg.sources`. For `type=video` sources, uses `[src.url]` directly (bypasses listing); otherwise calls `list_channel_videos(src.url, max_per_run)`. Each resolved URL → `process_url`. Errors logged, loop continues. |
| `ytauto discover [--limit N] [--json]` | **(Phase 1)** Runs `discover.discover_candidates()` against `cfg.discovery.queries`; prints a ranked Rich table. `--json` for scripting. |
| `ytauto auto [--dry-run] [--no-discover]` | **(Phase 1)** Daily autonomous loop: drain READY → promote PROCESSED → discover-new → process → upload, capped at `daily_limit`. Always jitters uploads. `--no-discover` skips search step (queue-drain only). |
| `ytauto pull-metrics [--only ID]` | **(Phase 2)** Calls `analytics.pull_metrics()`; appends a `MetricSnapshot` to each uploaded clip's time-series. Skips clips older than `cfg.analytics.max_age_days`. |
| `ytauto queue` | Rich `Table` of all queue items (id, status, title, dur, source). |
| `ytauto preview <id>` | Opens `final_path` (or `processed_path`) via `xdg-open` / `open`. |
| `ytauto mark-ready <id>` | Back-compat helper: promotes legacy `PROCESSED` → `READY` (sets `final_path = processed_path`). New clips skip this state and land in READY directly. **Refuses** if already `UPLOADED`. |
| `ytauto skip <id>` | Sets status `SKIPPED`. |
| `ytauto upload [--jitter] [--only ID]` | Targets `READY` (or single `--only`). Enforces `cfg.upload.daily_limit` by counting today's `uploaded_at`. With `--jitter`, sleeps `random.randint(0, jitter_minutes*60)` per upload. |
| `ytauto clean` | Removes artifact files for `UPLOADED`/`SKIPPED` items older than `cfg.retention_days`. |
| `ytauto status` | One-line health: niche, sources count, queue counts. Warns if `GROQ_API_KEY` missing or no `youtube_token.json`. |

### 3.14 `discover.py` — autonomous source discovery (Phase 1)

- Uses **yt-dlp's `ytsearch`** (not the YouTube Data API) so discovery costs zero quota.
- Two-stage extraction: list URLs cheaply (`extract_flat="in_playlist"`), then re-extract each for full metadata (`view_count`, `upload_date`, `duration`, `channel_id`).
- **Filters** (all from `cfg.discovery`): `min_views_per_hour` velocity floor, `max_age_days` recency, `[min,max]_duration_seconds` window, optional `allowed_channels` allowlist (matched against channel_id, uploader_id, or channel_url substring).
- **De-dup** via `data/candidates.json` (`{seen: [url, ...]}`) **plus** the queue's existing `already_processed` check. Only successfully-passing URLs are persisted to `seen` so a video that ages into the velocity threshold can still be picked up later.
- Returns hits sorted by velocity (views/hour) descending.

### 3.15 `analytics.py` — YouTube Analytics API v2 (Phase 2)

- Reuses `upload._get_credentials()` (single token, multi-scope).
- Adds scope `https://www.googleapis.com/auth/yt-analytics.readonly` to the SCOPES list — **users upgrading from Phase-1 must re-run `ytauto auth`** because the existing token doesn't grant analytics.
- Per-clip `reports.query` with `ids=channel==MINE&filters=video==<id>` over upload-day → today+1.
- Captures: `views`, `estimatedMinutesWatched`, `averageViewDuration`, `averageViewPercentage`, `likes`, `comments`, `shares`, `subscribersGained`.
- Each pull **appends** a `MetricSnapshot` (never overwrites) — clips accumulate a time-series we can later use for source ranking (Phase 3, not yet built).
- Pulls skip clips older than `cfg.analytics.max_age_days` (default 30).
- Single failed query (e.g. video private/deleted) doesn't kill the batch — logged + skipped.

### 3.16 `utils.py`

- `get_logger(name)`: configures Rich-handler logging once
  (`_log_configured` global guard).
- `require_ffmpeg()`: raises if ffmpeg not on PATH.
- `run_ffmpeg(args, *, quiet=True)`: prepends `-y -hide_banner [-loglevel
  error]`; raises with stderr on non-zero exit.
- `ffprobe_duration(path)`: `ffprobe -show_entries format=duration`.
- `short_hash(text, length=10)`: SHA-256 hex slice — used everywhere as a
  cache key.
- `sanitize_filename(s, max_len=80)`: alnum + `-_` only.
- `format_timestamp_ass(seconds)`: `H:MM:SS.cs` (centiseconds).

---

## 4. External dependencies & system requirements

### Python (`pyproject.toml`)

- **Python 3.11 or 3.12** strongly recommended (mediapipe / faster-whisper
  wheel availability lags on 3.13+).
- Runtime deps: `typer`, `rich`, `pydantic≥2.6`, `pyyaml`, `python-dotenv`,
  `yt-dlp`, `faster-whisper`, `groq`, `mediapipe>=0.10,<0.10.30` *(0.10.30+
  has a broken `mp.solutions` attribute on some Python builds)*,
  `opencv-python`, `numpy`, `google-api-python-client`,
  `google-auth-httplib2`, `google-auth-oauthlib`.
- Console script: `ytauto = "ytauto.cli:app"`.

### System

- **`ffmpeg`** must be on PATH (`apt install ffmpeg`).

### External services

| Service | Purpose | Credential |
|---|---|---|
| **Groq** | LLM viral-moment detection (default: `llama-3.3-70b-versatile`) | `GROQ_API_KEY` env var |
| **YouTube Data API v3** | Video upload | `client_secret.json` (Desktop OAuth Client) → `data/youtube_token.json` |

---

## 5. Configuration

### `.env`

```
GROQ_API_KEY=...
GROQ_MODEL=llama-3.3-70b-versatile   # optional override
LOG_LEVEL=INFO                        # optional
```

### `config.yaml`

See `config.example.yaml`. Key sections:

- `channel.niche`, `channel.audience_description` — fed to LLM prompt.
- `channel.branding.credit_template` — `.format()`'d with `{source_url}`,
  `{source_title}`. Auto-appended to every description.
- `sources: [{type: channel|playlist|video, url, max_per_run}]` — **legacy manual list**, used by `ytauto run`.
- `pipeline.{whisper_model, whisper_device, clips_per_source,
  clip_min_seconds, clip_max_seconds, caption_style,
  reframe_smoothing}` — default `clip_max_seconds` is **45** (was 58 when
  the intro layer existed; tightened for snappier Shorts pacing).
  `reframe_smoothing` default is now **0.3** (was 0.85) — less lag.
  Compilation mode fields: `compilation`, `compilation_total_seconds`,
  `compilation_min_clips`, `compilation_segment_min`, `compilation_segment_max`.
- `upload.{daily_limit, default_visibility, category_id, hashtag_pool,
  jitter_minutes}` — **default `daily_limit` is now 1** (ramp gradually).
- `discovery.{queries, results_per_query, min_views_per_hour, max_age_days,
  [min|max]_duration_seconds, allowed_channels}` — Phase 1.
- `analytics.{max_age_days}` — Phase 2.
- `retention_days` — used by `ytauto clean`.

---

## 6. Conventions & invariants

1. **Caching by content hash.** Every artifact path includes a
   `short_hash(...)` derived from inputs that meaningfully change the output
   (source URL, start/end timestamps, smoothing factor, etc.). Re-running a
   stage with identical inputs is a no-op (`if out.exists(): return out`).
2. **Re-encode, don't stream-copy.** All ffmpeg passes use `libx264 -preset
   medium -crf 18 -c:a aac -b:a 192k -movflags +faststart`. CRF 18 is
   roughly visually lossless and worth the speed tradeoff because outputs
   are re-encoded multiple times in the chain. Since the reframe overhaul,
   reframe + captions are combined into a single pass, reducing total
   encodes from 3 per clip to 2.
3. **Lazy imports for optional/heavy deps.** `mediapipe` is imported inside
   `_track_face_centers`, `faster_whisper.WhisperModel` inside `_get_model`.
4. **Queue is the single source of truth.** Every state change goes through
   `Queue.save()`. `pipeline.py` saves in a `finally` so partial pipeline
   failures still leave queue durable.
5. **Pipeline is idempotent at the URL level.** `Queue.already_processed`
   is the de-dup. To force re-run, manually delete the items.
6. **EMA `alpha` is retention, not response.** In `_smooth`, higher alpha =
   smoother / less reactive camera. (Counterintuitive but documented.)
   Default changed from 0.85 to 0.3 in the reframe overhaul for responsive
   face tracking.
7. **`ffmpeg` filter commas inside expression args must be escaped.**
   See `reframe.py::_build_crop_expr` — `x_expr.replace(",", "\\,")`.
   *Conversely*, inside the hook-zoom filter we use single-quoted size
   expressions; backslash-escaping there breaks the expression evaluator.
8. **YouTube upload flow refuses duplicates.** `ytauto mark-ready` refuses
   if status is already `UPLOADED`.
9. **`#shorts` is always the first hashtag in description.** This is what
   YouTube reads to classify the upload as a Short.
10. **AVC1 over AV1.** yt-dlp format string preferentially picks H.264
    streams to preserve bitrate through re-encodes.

---

## 7. CLI quick reference

```bash
ytauto auth                           # one-time YouTube OAuth
ytauto process <url>                  # full pipeline on one URL
ytauto run                            # process configured sources
ytauto queue                          # show review queue (rich table)
ytauto preview <id>                   # open file in default player
ytauto mark-ready <id>                # back-compat: promote legacy PROCESSED → READY
ytauto skip <id>                      # mark SKIPPED
ytauto upload [--jitter] [--only N]   # upload READY clips (daily_limit-capped)
ytauto clean                          # purge old artifacts
ytauto status                         # health line
```

Standalone OAuth (no heavy deps):
```bash
python scripts/auth_standalone.py [--port 8080] [--no-browser]
```

Cron wrappers:
```
0 6 * * *      /home/manan/ytAuto/scripts/run_daily.sh
15 9,14,19 * * * /home/manan/ytAuto/scripts/upload_jittered.sh
```

---

## 8. Anti-flag / compliance features

- ✅ **LLM-generated, per-clip metadata** (title/desc/tags) — no templating
  fingerprint.
- ✅ **Face-tracked 9:16 reframe + animated captions** = transformative
  re-edit, not a passthrough re-upload.
- ✅ **`--jitter`** randomizes upload time within `jitter_minutes`.
- ✅ Upload runs from the user's **residential IP**, not a data center.
- ✅ **`daily_limit`** (default 1) sits well below the YouTube API quota.
- ✅ **Source attribution** auto-injected via `credit_template`.

---

## 9. Known gotchas & lessons learned (encoded in the code)

- **Mediapipe `mp.solutions` attribute breakage** on some 0.10.30+ builds →
  pinned `<0.10.30`.
- **YAML `sources:` with all entries commented out** parses to `None` →
  coerced to `[]` in `load_config`.
- **ffmpeg subtitle filter path escaping** is hostile on Windows / paths
  with colons → `cd` into ASS's parent directory and reference by basename.
- **Step-function camera pan looks like 2.5fps** → switched to piecewise-
  linear interpolation between keyframes, capped at 30. **Further improved:
  Catmull-Rom spline (C¹ continuous, no velocity jumps) with cap raised to
  60 keyframes for finer camera motion.**
- **Catmull-Rom expression size:** 60 keyframes → 59 cubic segments, each
  ~80 chars via Horner's method → ~4700 chars total, well within ffmpeg's
  expression limit.
- **Edge cushion** (`_apply_edge_cushion` at `CROP_EDGE_MARGIN=0.10`)
  prevents the speaker from being at the literal edge of the crop — face
  centres within 8% of frame edge are quadratically pushed inward.
- **`-ss` before `-i`** for seeking + re-encoding to guarantee
  frame-accurate cuts.
- **`groq` JSON mode** (`response_format={"type":"json_object"}`) — but we
  still defensively `try/except` `JSONDecodeError`.
- **LLMs return hook-only timestamps**, so `detect.py` extends short clips
  forward to a target duration before discarding.
- **Sticky face tracking**: hold last X-center on frames where MediaPipe
  finds no face — avoids jittery jumps.
---

## 10. Roadmap

- [x] **Phase 1: autonomous loop** — `discover` + `auto` commands, daily limit, no-intro path.
- [x] **Phase 2: analytics ingestion** — per-clip `MetricSnapshot` time-series.
- [ ] **Phase 3: feedback loop** — score clips by retention/CTR, aggregate by source/channel, bias `discover` ranking via multi-armed bandit (Thompson sampling).
- [x] **Quality: reframe overhaul** — Catmull-Rom spline, edge cushion, dead zone, responsive smoothing (0.3).
- [x] **Compilation montage mode** — multi-clip crossfade stitching into 45s shorts.
- [ ] Quality gate (Groq rescore pass) before READY in `auto`.
- [ ] Speaker diarization (WhisperX) for multi-host podcasts.
- [ ] B-roll insertion for high-energy moments.
- [ ] A/B testing thumbnails via Studio API.
- [ ] First-frame text overlay ("stop scroll" pattern).
- [ ] Two-pass loudnorm + de-esser.

---

## 11. Maintainer checklist — when to update this file

Update **CONTEXT.md** in the same PR whenever you:

- Add / remove / rename a module under `src/ytauto/`.
- Change a Pydantic model field (`Config`, `ClipItem`, `Status`, …).
- Change a transcript / detection / queue JSON shape.
- Add or rename a CLI command or option.
- Add / remove a Python or system dependency.
- Change a ffmpeg filter chain in `reframe.py` / `captions.py` / `intro.py`
  in a way that affects output quality.
- Discover a new gotcha worth encoding in §9.
