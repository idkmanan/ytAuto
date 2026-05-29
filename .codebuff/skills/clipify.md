# Skill: clipify

> **Purpose:** End-to-end "clipify" workflow for the ytAuto project — turn a
> long-form YouTube video into one or more 9:16 Shorts and upload them to the
> configured channel. This skill encodes the safe operating procedure
> (validation, dedup, daily-limit, anti-flag conventions) so any future
> session can drive the pipeline reliably.

> **Project assumed:** `/home/manan/ytAuto` (Python package `ytauto`,
> Typer CLI). See `CONTEXT.md` in that repo for the full architectural map.

---

## When to load this skill

Load `clipify` whenever the user asks to:

- "Make a Short / clip" from a YouTube URL.
- "Run the pipeline" / "process" / "ingest" a video.
- "Record an intro" / "splice intro" for a clip.
- "Upload a clip" / "publish a Short" to YouTube.
- "Test the pipeline" / "create a test video" using ytAuto.
- **"Run the autonomous loop"** / "auto-discover and post" / "daily run" — this is `ytauto auto` (Phase 1).
- **"Pull metrics"** / "analyze yesterday's videos" — this is `ytauto pull-metrics` (Phase 2).

If the user just wants to read or modify *code* in `src/ytauto/`, prefer the
project's `CONTEXT.md` directly — this skill is for *operating* the pipeline,
not for editing it.

---

## Pre-flight checks (always run first)

Before any pipeline command, verify:

1. **Working directory** is `/home/manan/ytAuto`.
2. **Virtualenv** is active (or use the project's `.venv`):
   ```bash
   cd /home/manan/ytAuto && source .venv/bin/activate
   ```
3. **`ytauto status`** prints without errors and shows current queue counts.
4. **Secrets present:**
   - `.env` contains `GROQ_API_KEY=...` (check with `grep -c GROQ_API_KEY .env`).
   - `data/youtube_token.json` exists (run `ytauto auth` once if not).
   - `client_secret.json` exists at the repo root.
5. **System deps:** `which ffmpeg` resolves. `intro` step also needs PortAudio.

If any check fails, **stop and report** — do not attempt a partial run.

---

## The five-stage workflow

```
URL → ingest → transcribe → detect → clip+reframe+caption → (intro) → upload
                                              ▲                ▲
                                       cached, idempotent      │
                                                  human-in-the-loop
```

Every stage caches to `data/<stage>/<hash>.<ext>`. Re-running with identical
inputs is a no-op. The queue (`data/queue.json`) is the single source of
truth for clip state.

### Stage 1 — Ingest a source URL (creates PROCESSED clips)

```bash
ytauto process <youtube_url>
```

- De-duplicates against the queue (`Queue.already_processed(url)`).
- Downloads (yt-dlp, prefers H.264), transcribes (faster-whisper),
  detects viral moments (Groq Llama), cuts, reframes 9:16 with face
  tracking, burns captions.
- Adds up to `pipeline.clips_per_source` items to the queue with status
  `processed`. Failures are recorded as `failed` and logged.

For batch runs across configured `sources:` in `config.yaml`:
```bash
ytauto run
```

### Stage 2 — Inspect & curate

```bash
ytauto queue                # rich table of all items
ytauto preview <id>         # opens processed_path in default player
ytauto skip <id>            # mark a bad clip SKIPPED
```

Review `hook`, `suggested_title`, `suggested_description` in the queue
before promoting to upload.

### Stage 3 — Promote to READY (one of two paths)

**Path A — with voice intro (preferred for YPP compliance):**
```bash
ytauto intro <id>           # interactive: records mic, splices intro
```
- Lazy-imports `.intro` (PortAudio dep).
- Records mono 44.1 kHz int16 from default mic; ENTER stops early;
  hard cap at `pipeline.intro_max_seconds`.
- Splices a still-frame + intro audio segment in front of the clip.
- Sets `final_path`, transitions to `ready`.
- **Only path that satisfies the "transformative content" YPP requirement.**

**Path B — skip intro (test/smoke runs only):**
```bash
ytauto mark-ready <id>      # final_path := processed_path; status := READY
```
- Refuses if status is already `uploaded` (anti-duplicate guard).
- Use only for testing the upload path; not recommended for production.

### Stage 4 — Upload

```bash
ytauto upload --only <id>          # single clip
ytauto upload                      # all READY, up to daily_limit
ytauto upload --jitter             # add random delay per clip (anti-fingerprint)
```

### Stage 6 — Autonomous loop (Phase 1)

```bash
ytauto discover [--limit 10]       # show ranked candidates from cfg.discovery.queries
ytauto auto [--dry-run]            # daily loop: drain → discover → process → upload
ytauto auto --no-discover          # only drain existing PROCESSED/READY clips
```

- `auto` respects `cfg.upload.daily_limit` (default 1; ramp up only after
  analytics confirm retention).
- Always jitters uploads internally — cron should fire at a fixed time, the
  actual upload time will vary by `cfg.upload.jitter_minutes`.
- **Skips intro recording** — auto-promotes PROCESSED → READY (no human
  voice). This is a YPP-compliance trade-off the user explicitly chose.

### Stage 7 — Analytics ingestion (Phase 2)

```bash
ytauto pull-metrics                # snapshot every uploaded clip < max_age_days
ytauto pull-metrics --only <id>    # one clip
```

- Each call appends a `MetricSnapshot` to the clip — clips accumulate a
  time-series, not a single value.
- **First run after Phase-2 upgrade requires re-auth** (`ytauto auth`)
  because the analytics scope is new. If you see a scope error, that's why.
- Schedule: cron at +25h post-upload (most useful), and a second pull at
  +7d for retention curve.

```cron
0 9 * * *  /home/manan/ytAuto/scripts/run_auto.sh
0 11 * * * cd /home/manan/ytAuto && source .venv/bin/activate && ytauto pull-metrics
```

- Targets only `ready` items. Enforces `upload.daily_limit` (default 5;
  YouTube API allows 6 — leave a buffer).
- Uses `default_visibility` from config (`private` | `unlisted` | `public`).
- On success, records `youtube_id` and `uploaded_at` in the queue.

### Stage 5 — Cleanup (periodic)

```bash
ytauto clean                # purge artifacts older than retention_days
```

Removes processed/intro/final files for items in `uploaded` or `skipped`
older than `retention_days`. Queue rows are kept (for de-dup history).

---

## Safety rules — irreversible operations

These commands have real-world side effects. **Always confirm with the user
before invoking them**, and prefer `default_visibility: private` for any
test:

| Command | Why dangerous |
|---|---|
| `ytauto upload …` | Publishes to a real YouTube channel; counts toward daily quota; may be public depending on config. |
| Any change to `client_secret.json` / `data/youtube_token.json` | Breaks auth. |
| `ytauto clean` | Deletes media files (queue rows are preserved, but artifacts are not). |

Non-dangerous (safe to run without explicit re-confirmation): `process`,
`run`, `queue`, `preview`, `intro`, `mark-ready`, `skip`, `status`.

---

## Conventions (must-follow when operating)

1. **Always check `ytauto queue` before and after a state change** so the
   user sees what changed.
2. **Never bypass the queue** by manually editing `data/queue.json` unless
   the user explicitly asks; the schema is Pydantic-validated and a
   malformed file will crash every command.
3. **Use `--only <id>` for test uploads** — never `ytauto upload` without
   `--only` during a test, or you'll publish every `ready` clip.
4. **Respect `default_visibility`** in `config.yaml`. If the user wants a
   different visibility for one upload, propose editing config first or
   uploading then changing visibility manually in YouTube Studio
   (the CLI doesn't accept an ad-hoc visibility flag).
5. **Lazy intro import is intentional.** If `ytauto intro` errors with a
   PortAudio message, install `libportaudio2` (apt) — don't try to bypass
   sounddevice.
6. **`#shorts` must be the first hashtag.** This is enforced in
   `metadata.py::build_description`; do not reorder.
7. **Cache-key invariants.** Path stems include `short_hash(...)` derived
   from inputs; if you see "duplicate" cached files for the "same" inputs,
   inputs actually differ (smoothing factor, start/end float precision,
   etc.) — investigate, don't delete blindly.

---

## Quick recipes

### Recipe: smoke-test the upload path with an existing PROCESSED clip
```bash
ID=1
ytauto queue                          # find candidate id
ytauto mark-ready $ID                 # skip intro (test only!)
ytauto upload --only $ID              # uploads as default_visibility
# verify:
python -c "import json,sys; q=json.load(open('data/queue.json')); \
  it=[x for x in q['items'] if x['id']==int(sys.argv[1])][0]; \
  print(it['status'], it['youtube_id'], it['uploaded_at'])" $ID
```

### Recipe: full end-to-end with intro
```bash
ID=42
ytauto process "https://www.youtube.com/watch?v=..."
ytauto queue                          # pick best id
ytauto preview $ID                    # eyeball it
ytauto intro $ID                      # record mic
ytauto upload --only $ID
```

### Recipe: daily batch
```bash
ytauto run                            # process all configured sources
# manually intro the best ids
ytauto upload --jitter                # uploads up to daily_limit
```

---

## Diagnostic snippets

- **Queue snapshot (one-liner):**
  ```bash
  python -c "import json; q=json.load(open('data/queue.json')); \
    [print(x['id'], x['status'], x.get('youtube_id') or '-', x['suggested_title'][:60]) for x in q['items']]"
  ```
- **Verify a processed file exists for an id** (set `ID` first):
  ```bash
  ID=1; python -c "import json,os,sys; q=json.load(open('data/queue.json')); \
    p=[x for x in q['items'] if x['id']==int(sys.argv[1])][0]['processed_path']; \
    print(p, os.path.getsize(p))" $ID
  ```
- **List today's uploads (for daily_limit awareness):**
  ```bash
  python -c "import json,datetime; q=json.load(open('data/queue.json')); \
    today=datetime.date.today().isoformat(); \
    print(sum(1 for x in q['items'] if (x.get('uploaded_at') or '').startswith(today)))"
  ```

---

## Reporting back to the user

After running the workflow, always report:

- The queue id(s) affected and their new status.
- For uploads: the YouTube video id + URL (`https://youtu.be/<youtube_id>`).
- For failures: the failure log line + which stage crashed.
- A reminder of the visibility setting used (so the user knows whether
  the video is live).

---

## Cross-reference

- Code map & per-module deep-dive: `/home/manan/ytAuto/CONTEXT.md`
- User-facing docs: `/home/manan/ytAuto/README.md`
- Config schema: `/home/manan/ytAuto/src/ytauto/config.py`
- Queue schema: `/home/manan/ytAuto/src/ytauto/queue.py`
