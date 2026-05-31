"""Detect viral moments in a transcript using Groq's free LLM tier.

We split long transcripts into chunks (~25k chars each) to stay within the
free-tier TPM limit, then merge the results. This way the full transcript is
covered, not just the first N chars.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from groq import Groq

from .config import Config
from .utils import get_logger

log = get_logger(__name__)

MAX_CHARS_PER_CHUNK = 25_000


# ---------------------------------------------------------------------------
# Transcript chunking
# ---------------------------------------------------------------------------

def _split_into_chunks(segments: list[dict], max_chars: int = MAX_CHARS_PER_CHUNK) -> list[list[dict]]:
    """Split segments into chunks where each chunk's compact text <= max_chars.

    Returns list of segment groups. Each group is a list of segments.
    """
    chunks: list[list[dict]] = []
    current: list[dict] = []
    current_len = 0

    for seg in segments:
        ts = f"[{seg['start']:.1f}-{seg['end']:.1f}] {seg['text']}"
        seg_len = len(ts) + 1

        if current_len + seg_len > max_chars and current:
            chunks.append(current)
            current = []
            current_len = 0

        current.append(seg)
        current_len += seg_len

    if current:
        chunks.append(current)

    return chunks


def _compact_transcript(segments: list[dict]) -> str:
    lines = []
    for seg in segments:
        ts = f"[{seg['start']:.1f}-{seg['end']:.1f}]"
        lines.append(f"{ts} {seg['text']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

def _build_prompt(cfg: Config, timestamped: str, clips_wanted: int) -> tuple[str, str]:
    system = f"""You are a viral YouTube Shorts editor for a {cfg.channel.niche} channel.

Audience: {cfg.channel.audience_description.strip()}

Given a podcast/interview transcript with timestamps, find the {clips_wanted} BEST candidate Shorts.

A great Shorts clip has:
- A strong HOOK in the first 1-2 seconds (a surprising claim, specific number, or contrarian statement)
- A self-contained insight (no "as I was saying earlier" references)
- Tactical, actionable, or thought-provoking value
- Ends with a punchline, takeaway, or cliffhanger

CRITICAL TIMING RULES (read carefully):
- `start` is when the HOOK begins (the very first word of the clip).
- `end` is when the FULL CLIP ends — NOT when the hook sentence ends.
  The clip continues PAST the hook to deliver the full insight/payoff.
- `end - start` MUST be between {cfg.pipeline.clip_min_seconds} and {cfg.pipeline.clip_max_seconds} seconds.
  If a clip would be shorter than {cfg.pipeline.clip_min_seconds}s, extend `end` forward through the
  surrounding context until you reach a natural stopping point at least
  {cfg.pipeline.clip_min_seconds}s after `start`.
- Both `start` and `end` MUST be real timestamps that appear in the transcript.

Return ONLY valid JSON, no prose, no markdown fences. Schema:
{{
  "clips": [
    {{
      "start": 123.4,
      "end":   165.2,
      "hook":  "Most founders fail because they...",
      "reason": "Specific number + contrarian take = strong hook",
      "suggested_title": "60 chars max, mobile-optimized hook-style title",
      "suggested_description": "2-3 lines, conversational, ends with engagement question",
      "suggested_tags": ["founder", "saas", "startup advice"]
    }}
  ]
}}
"""
    user = f"Transcript:\n{timestamped}"
    return system, user


def _build_compilation_prompt(cfg: Config, timestamped: str, clips_wanted: int) -> tuple[str, str]:
    seg_min = cfg.pipeline.compilation_segment_min
    seg_max = cfg.pipeline.compilation_segment_max
    total_sec = cfg.pipeline.compilation_total_seconds

    system = f"""You are a viral YouTube Shorts editor for a {cfg.channel.niche} channel.

Audience: {cfg.channel.audience_description.strip()}

Given a podcast/interview transcript with timestamps, find up to {clips_wanted} SHORT highlights
that together make a compelling {total_sec}-second compilation Short.

Each highlight should:
- Be SHORT: {seg_min} to {seg_max} seconds
- Have a strong HOOK in the first 1-2 seconds
- Be self-contained (no "as I was saying earlier")
- End with a punchline, takeaway, or cliffhanger

CRITICAL RULES:
- Clips MUST NOT overlap each other — each clip must start AFTER the previous clip ends.
- Sort clips by score descending (most viral first).
- Both `start` and `end` MUST be real transcript timestamps.
- Each clip's duration ({seg_min}-{seg_max}s) is much shorter than the normal
  Short length — be precise about the punchline moment.

Return ONLY valid JSON, no prose, no markdown fences. Schema:
{{
  "clips": [
    {{
      "start": 12.3,
      "end":   24.2,
      "hook":  "The hook sentence...",
      "reason": "Why this works",
      "suggested_title": "60 chars max, hook-style",
      "suggested_description": "2-3 lines",
      "suggested_tags": ["startup", "founder"]
    }}
  ]
}}
"""
    user = f"Transcript:\n{timestamped}"
    return system, user


# ---------------------------------------------------------------------------
# Per-chunk detection
# ---------------------------------------------------------------------------

def _detect_in_chunk(
    cfg: Config,
    client: Groq,
    segments: list[dict],
    total_duration: float,
    clips_wanted: int,
) -> list[dict[str, Any]]:
    """Run detection on a single chunk of the transcript."""
    timestamped = _compact_transcript(segments)
    if not timestamped.strip():
        return []

    if cfg.pipeline.compilation:
        system, user = _build_compilation_prompt(cfg, timestamped, clips_wanted)
    else:
        system, user = _build_prompt(cfg, timestamped, clips_wanted)

    log.info(f"🤖 Asking {cfg.groq_model} for {clips_wanted} clips in chunk "
             f"[{segments[0]['start']:.0f}s–{segments[-1]['end']:.0f}s]…")
    resp = client.chat.completions.create(
        model=cfg.groq_model,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        temperature=0.4,
        response_format={"type": "json_object"},
    )
    raw = resp.choices[0].message.content or "{}"

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        log.error(f"LLM returned invalid JSON:\n{raw[:500]}")
        return []

    clips = parsed.get("clips", [])
    valid: list[dict[str, Any]] = []
    target_dur = (cfg.pipeline.clip_min_seconds + cfg.pipeline.clip_max_seconds) / 2

    for c in clips:
        try:
            start = float(c["start"])
            end = float(c["end"])
        except (KeyError, ValueError, TypeError):
            continue
        if start < 0 or start >= total_duration or end <= start:
            continue
        duration = end - start

        if duration < cfg.pipeline.clip_min_seconds:
            end = min(start + target_dur, total_duration)
            duration = end - start
            if duration < cfg.pipeline.clip_min_seconds:
                continue

        end = min(end, start + cfg.pipeline.clip_max_seconds, total_duration)
        if end - start < cfg.pipeline.clip_min_seconds:
            continue
        c["start"] = start
        c["end"] = end
        c.setdefault("hook", "")
        c.setdefault("reason", "")
        c.setdefault("suggested_title", "")
        c.setdefault("suggested_description", "")
        c.setdefault("suggested_tags", [])
        valid.append(c)

    log.info(f"  → {len(valid)} viable clips in chunk")
    return valid


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def detect_clips(cfg: Config, transcript_path: Path) -> list[dict[str, Any]]:
    if not cfg.groq_api_key:
        raise RuntimeError("GROQ_API_KEY is not set. Add it to your .env file.")

    data = json.loads(transcript_path.read_text())
    segments = data.get("segments", [])
    if not segments:
        log.warning("Transcript has no segments; skipping detection.")
        return []

    total_duration = max((s["end"] for s in segments), default=0)
    chunks = _split_into_chunks(segments, MAX_CHARS_PER_CHUNK)
    log.info(f"📄 Transcript split into {len(chunks)} chunk(s) for detection")

    client = Groq(api_key=cfg.groq_api_key)
    all_clips: list[dict[str, Any]] = []

    for chunk in chunks:
        clips_wanted = cfg.pipeline.clips_per_source
        chunk_clips = _detect_in_chunk(cfg, client, chunk, total_duration, clips_wanted)
        all_clips.extend(chunk_clips)

    log.info(f"✓ {len(all_clips)} total viable clips across all chunks")
    return all_clips
