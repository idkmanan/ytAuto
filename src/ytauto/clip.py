"""Cut raw clip segments from a source video using ffmpeg."""

from __future__ import annotations

from pathlib import Path

from .config import DATA_DIR
from .utils import get_logger, run_ffmpeg, short_hash

log = get_logger(__name__)


def extract_clip(source: Path, start: float, end: float, tag: str) -> Path:
    """Cut [start, end] from `source` to data/clips/.

    Re-encodes (not stream-copy) to guarantee frame-accurate cuts.
    """
    out_dir = DATA_DIR / "clips"
    out_dir.mkdir(parents=True, exist_ok=True)
    h = short_hash(f"{source}:{start}:{end}:{tag}")
    out = out_dir / f"{source.stem[:40]}__{tag}_{h}.mp4"

    if out.exists():
        return out

    duration = end - start
    log.info(f"✂️  Cutting {start:.1f}s–{end:.1f}s ({duration:.1f}s) → {out.name}")
    run_ffmpeg([
        "-ss", f"{start:.3f}",
        "-i", str(source),
        "-t", f"{duration:.3f}",
        # `medium`+CRF 18 is roughly visually lossless for 1080p+ and only
        # ~2x slower than veryfast on a typical CPU — worth it since this
        # output gets re-encoded twice more (reframe → captions).
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(out),
    ])
    return out
