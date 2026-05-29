"""Detect viral moments in a transcript using Groq's free LLM tier.

We send the full transcript with second-level timestamps and ask the model
to return a JSON list of high-potential clips for our niche.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from groq import Groq

from .config import Config
from .utils import get_logger

log = get_logger(__name__)


def _build_prompt(cfg: Config, transcript_text: str, segments: list[dict]) -> tuple[str, str]:
    # Build a compact, timestamped transcript that fits in a single prompt.
    lines = []
    for seg in segments:
        ts = f"[{seg['start']:.1f}-{seg['end']:.1f}]"
        lines.append(f"{ts} {seg['text']}")
    timestamped = "\n".join(lines)

    # Truncate if absurdly long (Groq context is large but token quota matters).
    max_chars = 60_000
    if len(timestamped) > max_chars:
        timestamped = timestamped[:max_chars] + "\n[...truncated]"

    system = f"""You are a viral YouTube Shorts editor for a {cfg.channel.niche} channel.

Audience: {cfg.channel.audience_description.strip()}

Given a podcast/interview transcript with timestamps, find the {cfg.pipeline.clips_per_source} BEST candidate Shorts.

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


def detect_clips(cfg: Config, transcript_path: Path) -> list[dict[str, Any]]:
    if not cfg.groq_api_key:
        raise RuntimeError("GROQ_API_KEY is not set. Add it to your .env file.")

    data = json.loads(transcript_path.read_text())
    segments = data.get("segments", [])
    if not segments:
        log.warning("Transcript has no segments; skipping detection.")
        return []

    system, user = _build_prompt(cfg, data.get("text", ""), segments)

    log.info(f"🤖 Asking {cfg.groq_model} for viral moments…")
    client = Groq(api_key=cfg.groq_api_key)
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
    # Validate, repair, and clamp.
    valid: list[dict[str, Any]] = []
    total_duration = max((s["end"] for s in segments), default=0)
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

        # Repair: LLMs often return timestamps for just the hook line
        # (a few seconds). Extend forward to a reasonable clip length
        # rather than discarding an otherwise-good candidate.
        if duration < cfg.pipeline.clip_min_seconds:
            end = min(start + target_dur, total_duration)
            duration = end - start
            if duration < cfg.pipeline.clip_min_seconds:
                # Not enough content remaining in the source.
                continue

        # Clamp end if it exceeds max length or runs past the source.
        end = min(end, start + cfg.pipeline.clip_max_seconds, total_duration)
        # Re-check after the final clamp; clamping near end-of-source can
        # push duration back below the minimum.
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

    log.info(f"✓ {len(valid)} viable clips identified")
    return valid
