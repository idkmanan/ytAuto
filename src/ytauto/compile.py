"""Concatenate multiple captioned clips into a single video with crossfade transitions.

Used by compilation mode in the pipeline to stitch several highlight segments
into one 45-second Short.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .config import DATA_DIR
from .utils import ffprobe_duration, get_logger, short_hash

log = get_logger(__name__)

FADE_DURATION = 0.5  # seconds


def concat_with_transitions(clip_paths: list[Path], fade_duration: float = FADE_DURATION) -> Path:
    """Concatenate clips with crossfade transitions using ffmpeg's xfade filter.

    For a single clip, returns it unchanged.  For 2+ clips, builds a filter
    chain that crossfades each adjacent pair, keeping audio sync.

    Returns path to the final compiled video (or the single input path).
    """
    if len(clip_paths) == 1:
        return clip_paths[0]

    out_dir = DATA_DIR / "processed"
    out_dir.mkdir(parents=True, exist_ok=True)
    h = short_hash("concat:" + ":".join(str(p) for p in clip_paths))
    out = out_dir / f"compilation_{h}.mp4"
    if out.exists():
        log.info(f"Using cached compilation: {out.name}")
        return out

    # Get durations for offset calculation
    durations = [ffprobe_duration(p) for p in clip_paths]

    log.info(
        f"Concatenating {len(clip_paths)} clips with {fade_duration}s crossfade "
        f"(durations: {[f'{d:.1f}s' for d in durations]})"
    )

    # Build the ffmpeg command
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for p in clip_paths:
        cmd.extend(["-i", str(p.resolve())])

    # Build filter graph for video (xfade) and audio (acrossfade).
    #
    # Video chain (xfade handles only video streams):
    #   [0:v][1:v]xfade=…[v1]; [v1][2:v]xfade=…[v2]; …
    #
    # Audio chain (acrossfade handles only audio streams):
    #   [0:a][1:a]acrossfade=d=D[af1]; [af1][2:a]acrossfade=d=D[af2]; …
    #
    # Both chains must produce the same output duration for sync.
    #
    # Offset for the k-th xfade = sum(durations[0..k]) - fade_duration.
    v_parts: list[str] = []
    a_parts: list[str] = []
    cumulative = durations[0]

    for i in range(1, len(clip_paths)):
        offset = cumulative - fade_duration
        v_tag_out = f"v{i}"
        a_tag_out = f"a{i}"

        # Video xfade
        v_input_a = f"v{i-1}" if i > 1 else "0"
        v_input_b = f"{i}:v"
        v_parts.append(
            f"[{v_input_a}][{v_input_b}]xfade="
            f"transition=fade:duration={fade_duration:.1f}:offset={offset:.1f}"
            f"[{v_tag_out}]"
        )

        # Audio acrossfade
        a_input_a = f"a{i-1}" if i > 1 else "0"
        a_input_b = f"{i}:a"
        a_parts.append(
            f"[{a_input_a}][{a_input_b}]acrossfade=d={fade_duration:.1f}"
            f"[{a_tag_out}]"
        )

        cumulative += durations[i]

    filter_complex = "; ".join(v_parts + a_parts)
    last_v_tag = f"v{len(clip_paths) - 1}"
    last_a_tag = f"a{len(clip_paths) - 1}"

    cmd.extend(["-filter_complex", filter_complex])
    cmd.extend(["-map", f"[{last_v_tag}]", "-map", f"[{last_a_tag}]"])
    cmd.extend(["-c:v", "libx264", "-preset", "medium", "-crf", "18"])
    cmd.extend(["-c:a", "aac", "-b:a", "192k"])
    cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(out.resolve()))

    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            f"ffmpeg concat failed (returncode={result.returncode}):\n{result.stderr}"
        )

    log.info(f"✓ Compiled {len(clip_paths)} clips → {out.name}")
    return out
