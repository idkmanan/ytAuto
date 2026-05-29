# ytAuto — Semi-Auto YouTube Shorts Factory

Clip-repurposing automation for the **Entrepreneurship/B2B** niche. Designed for the 2026 YouTube landscape where fully-automated faceless channels get demonetized.

## What it does

```
  long podcast/stream URL
        │
        ▼
  [ yt-dlp ]            download source
        │
  [ faster-whisper ]    word-level transcript
        │
  [ Groq Llama-3 ]      detect 5-10 viral moments (JSON timestamps)
        │
  [ ffmpeg + MediaPipe] cut clips, reframe 16:9 → 9:16 (face-tracking)
        │
  [ ASS captions ]      burn animated word-by-word captions
        │
  [ review queue ]      JSON list — `ytauto skip` the bad ones
        │
  [ YouTube API ]       upload as Short (with jittered schedule)
```

Clips are capped at **45 seconds** for tighter Shorts pacing. Compliance with YouTube's 2025+ "inauthentic content" policy rests on the LLM-generated unique titles/descriptions/tags + face-tracked vertical reframe + animated captions, all of which add transformative value per upload.

## Goal

1,000 subs + 10M Shorts views in 90 days → YPP monetization.

## Quick start

### 1. System prerequisites

- **Python 3.11 or 3.12 recommended.** `mediapipe` and `faster-whisper` may not yet ship wheels for Python 3.13/3.14 — if `pip install` fails on those packages, use Python 3.11 or 3.12 (e.g. `python3.12 -m venv .venv`).
- `ffmpeg` (system package: `sudo apt install ffmpeg`)

### 2. Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

This installs `yt-dlp`, `faster-whisper`, `groq`, `mediapipe`, `opencv-python`, `google-api-python-client`, `typer`, etc.

> **Note:** Dependencies are declared in `pyproject.toml` — there is no
> `requirements.txt`. Always install with `pip install -e .` from the
> project root. (An older v0 prototype shipped a `requirements.txt`
> referencing `openai-whisper` / `moviepy` / `nltk` / `scikit-learn`;
> none of those are used by the current pipeline and the file was removed.)

### 3. Get free API keys

| Service | Why | Free tier | URL |
|---|---|---|---|
| **Groq** | Viral moment detection (Llama-3.1-70B) | 14k TPM, plenty | https://console.groq.com/keys |
| **YouTube Data API v3** | Upload videos | 10k units/day = 6 uploads | https://console.cloud.google.com/ |

For YouTube:
1. Create a Google Cloud project
2. Enable **YouTube Data API v3**
3. OAuth consent screen → External, add yourself as a test user, add scope `youtube.upload`
4. Create **OAuth 2.0 Client ID** (Desktop app type)
5. Download as `client_secret.json` → put it in project root

### 4. Configure

```bash
cp .env.example .env
# edit .env and add GROQ_API_KEY
cp config.example.yaml config.yaml
# edit config.yaml — add source channels, schedule, etc.
```

### 5. First run — authenticate YouTube

```bash
ytauto auth
```

Opens a browser window. Sign in to your channel's Google account. Token is saved to `data/youtube_token.json`.

### 6. Run the pipeline

```bash
# Pull a single source video and process it end-to-end (no upload)
ytauto process "https://www.youtube.com/watch?v=..."

# See what's in the review queue (clips land in READY automatically)
ytauto queue

# Skip any you don't want to publish
ytauto skip 3

# Upload everything READY (capped by daily_limit)
ytauto upload

# Or: full pipeline on configured sources (called by cron)
ytauto run
```

### 7. Schedule with cron

```bash
# Process new source content every morning at 6 AM
0 6 * * * cd /home/manan/ytAuto && .venv/bin/ytauto run >> data/cron.log 2>&1

# Upload approved clips with jittered timing 3x per day
15 9,14,19 * * * cd /home/manan/ytAuto && .venv/bin/ytauto upload --jitter >> data/cron.log 2>&1
```

## Suggested source channels (Entrepreneurship/B2B)

Add these to `config.yaml` under `sources`:

- **My First Million** (https://www.youtube.com/@MyFirstMillionPod) — gold for tactical biz ideas
- **Starter Story** (https://www.youtube.com/@StarterStoryHQ)
- **SaaStr** (https://www.youtube.com/@SaaStr)
- **The Hustle** (https://www.youtube.com/@TheHustleDaily)
- **Greg Isenberg** (https://www.youtube.com/@GregIsenberg)
- **Indie Hackers** (https://www.youtube.com/@IndieHackersHQ)
- **All-In Podcast** (caution: aggressive copyright; get permission first)

**🚨 Get permission first.** Email the host/manager. Most welcome the traffic; some don't. Without permission, you're relying on fair use, which is shaky for clip-channels.

## Project layout

```
ytAuto/
├── src/ytauto/        # python package
│   ├── cli.py          # typer entry
│   ├── pipeline.py     # orchestrator
│   ├── ingest.py       # yt-dlp
│   ├── transcribe.py   # faster-whisper
│   ├── detect.py       # Groq → viral moments
│   ├── clip.py         # ffmpeg cuts
│   ├── reframe.py      # 16:9 → 9:16 face-tracked
│   ├── captions.py     # ASS animated captions
│   ├── metadata.py     # title/desc/tags via LLM
│   ├── upload.py       # YouTube Data API v3
│   ├── queue.py        # review queue (JSON)
│   ├── config.py       # pydantic config
│   └── utils.py
├── data/               # all artifacts (gitignored)
│   ├── sources/        # downloaded mp4s
│   ├── transcripts/    # .json word timings
│   ├── clips/          # raw cuts
│   ├── processed/      # reframed + captioned
│   ├── final/          # ready-to-upload mp4s (== processed/, no intro layer)
│   └── queue.json      # state
├── client_secret.json  # YouTube OAuth (you provide)
├── config.yaml         # your config
└── .env                # GROQ_API_KEY
```

## Anti-flag best practices (built in)

- ✅ **LLM-generated metadata** = each title/description/tags is unique, not templated
- ✅ **Face-tracked 9:16 reframe + animated captions** = transformative re-edit, not a passthrough
- ✅ **Jittered uploads** = `--jitter` adds ±20 min randomness to upload times
- ✅ **Local IP** = uploads from your residential IP, not a data-center
- ✅ **Daily cap** = config-enforced max uploads/day (within API quota)

## Commands reference

| Command | What |
|---|---|
| `ytauto auth` | One-time YouTube OAuth flow |
| `ytauto process <url>` | Full processing pipeline on one URL (no upload) |
| `ytauto run` | Process new videos from configured sources |
| `ytauto queue` | Show review queue |
| `ytauto preview <id>` | Open the processed clip in default player |
| `ytauto skip <id>` | Mark clip as skipped (won't upload) |
| `ytauto upload [--jitter]` | Upload all READY clips |
| `ytauto clean` | Remove old artifacts > 14 days |

## Legal & ethics

This tool downloads and re-uploads other people's content. **You are responsible for:**

1. Getting permission from the original creator OR ensuring fair use applies
2. Crediting the source in every video description (auto-added by `metadata.py`)
3. Following YouTube's Terms of Service

We are not lawyers. When in doubt, ask the creator first — most podcasters love clips because it drives traffic to their full episodes.

## Roadmap (post-MVP)

- [ ] Speaker diarization (WhisperX) for multi-host podcasts
- [ ] B-roll insertion for high-energy moments
- [ ] A/B testing thumbnails via Studio API
- [ ] Auto-respond to comments with LLM (toggleable)
- [ ] Analytics dashboard pulling YouTube Analytics API
