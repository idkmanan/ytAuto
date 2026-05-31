"""Generate animated word-by-word captions and burn them into a clip.

Uses ASS (Advanced SubStation Alpha) format because it supports:
- Per-word color highlighting via inline override tags
- Bold, large fonts with stroke (the "viral" caption look)
- Precise timing

We group words into 2-3 word chunks and, within each chunk, animate which
word is highlighted yellow/green at any given moment.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .config import DATA_DIR
from .utils import format_timestamp_ass, get_logger, require_ffmpeg, short_hash

log = get_logger(__name__)

# ASS color encoding is &HAABBGGRR (alpha-blue-green-red).
# Outline=8 + Shadow=4 with 50% alpha black gives a beefy stroke + soft shadow
# that stays legible against any background — the "viral caption" look.
ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Viral,Impact,112,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,2,0,1,8,4,2,80,80,440,1
Style: Highlight,Impact,112,&H0000FFFF,&H000000FF,&H00000000,&H80000000,1,0,0,0,100,100,2,0,1,8,4,2,80,80,440,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _load_clip_words(transcript_path: Path, clip_start: float, clip_end: float, offset: float = 0.0) -> list[dict]:
    """Return word-level timings shifted so clip_start = 0, then + offset.

    `offset` is used in compilation mode so each segment's captions align
    correctly in the concatenated final video.
    """
    data = json.loads(transcript_path.read_text())
    out = []
    for w in data.get("words", []):
        if w["start"] >= clip_start and w["end"] <= clip_end + 0.2:
            out.append({
                "start": max(0.0, w["start"] - clip_start) + offset,
                "end": max(0.05, w["end"] - clip_start) + offset,
                "word": w["word"],
            })
    return out


def _build_ass(words: list[dict]) -> str:
    """Build an ASS file. Groups words into chunks of 2-3 and highlights the active word."""
    if not words:
        return ASS_HEADER

    chunks: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        cur.append(w)
        # Break on punctuation or every 3 words.
        if w["word"].rstrip().endswith((".", ",", "!", "?")) or len(cur) >= 3:
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)

    events = []
    for chunk in chunks:
        chunk_end = chunk[-1]["end"] + 0.05
        # For each word in the chunk, emit an event with that word highlighted.
        for active_idx, active in enumerate(chunk):
            seg_start = active["start"]
            seg_end = active["end"]
            # Build the styled text: highlighted word in yellow, others white.
            parts = []
            for j, w in enumerate(chunk):
                clean = w["word"].strip().upper()
                if not clean:
                    continue
                if j == active_idx:
                    # Inline override: yellow + animated pop. \t(0,90,...)
                    # transitions from default scale (100) to 122 over 90ms,
                    # giving each highlighted word a snappy "pop".
                    parts.append(
                        r"{\c&H00FFFF&\t(0,90,\fscx122\fscy122)}"
                        + clean
                        + r"{\c&HFFFFFF&\fscx100\fscy100}"
                    )
                else:
                    parts.append(clean)
            text = " ".join(parts)
            events.append(
                f"Dialogue: 0,{format_timestamp_ass(seg_start)},"
                f"{format_timestamp_ass(seg_end)},Viral,,0,0,0,,{text}"
            )
        # After active period, hold the chunk briefly with no highlight.
        last_active_end = chunk[-1]["end"]
        if chunk_end > last_active_end:
            text = " ".join(w["word"].strip().upper() for w in chunk if w["word"].strip())
            events.append(
                f"Dialogue: 0,{format_timestamp_ass(last_active_end)},"
                f"{format_timestamp_ass(chunk_end)},Viral,,0,0,0,,{text}"
            )

    return ASS_HEADER + "\n".join(events) + "\n"


def burn_captions(
    video_path: Path,
    transcript_path: Path,
    clip_start: float,
    clip_end: float,
    *,
    pre_vf: str | None = None,
    offset: float = 0.0,
) -> Path:
    """Burn animated captions onto a vertical clip.

    Parameters
    ----------
    pre_vf : str, optional
        Video filter string to apply *before* subtitles (e.g. reframe crop+scale).
        When provided, reframe + caption burn happen in a single ffmpeg pass.
    offset : float
        Timestamp offset (seconds) added to every caption event — used in
        compilation mode to align segment captions after concatenation.

    Returns the captioned mp4 path.
    """
    out_dir = DATA_DIR / "processed"
    out_dir.mkdir(parents=True, exist_ok=True)
    h = short_hash(f"{video_path}:cap:{clip_start}:{clip_end}:prevf:{bool(pre_vf)}:off:{offset}")
    out = out_dir / f"{video_path.stem}__cap_{h}.mp4"
    ass_path = out_dir / f"{video_path.stem}__cap_{h}.ass"
    if out.exists():
        return out

    words = _load_clip_words(transcript_path, clip_start, clip_end, offset=offset)
    ass_path.write_text(_build_ass(words), encoding="utf-8")
    log.info(f"Burning captions ({len(words)} words) → {out.name}")

    require_ffmpeg()

    # Build filter chain: [optional pre_vf →] subtitles
    vf_parts: list[str] = []
    if pre_vf:
        vf_parts.append(pre_vf)
    vf_parts.append(f"subtitles={ass_path.name}")
    vf = ",".join(vf_parts)

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path.resolve()),
        "-vf", vf,
        "-af", "loudnorm=I=-14:LRA=11:TP=-1.5",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out.resolve()),
    ]
    result = subprocess.run(cmd, cwd=str(ass_path.parent), check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg subtitles step failed:\n{result.stderr}")
    return out
