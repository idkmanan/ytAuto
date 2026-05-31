"""End-to-end processing pipeline (everything except upload).

Supports two modes:
  - Single-clip mode (default):   each LLM candidate → one upload-ready Short.
  - Compilation mode:             multiple short clips → one 45s montage.
"""

from __future__ import annotations

from pathlib import Path

from .captions import burn_captions
from .clip import extract_clip
from .compile import concat_with_transitions
from .config import Config, ensure_data_dirs
from .detect import detect_clips
from .ingest import download_video
from .queue import Queue, Status
from .reframe import compute_reframe_filter
from .transcribe import transcribe
from .utils import get_logger

log = get_logger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _select_non_overlapping(candidates: list[dict], cfg: Config) -> list[dict]:
    """Pick the best non-overlapping clips for a compilation, sorted by score.

    Respects `compilation_total_seconds` and `compilation_min_clips`.
    Falls back to the single highest-scored clip if not enough fit.
    """
    total_max = cfg.pipeline.compilation_total_seconds
    min_clips = cfg.pipeline.compilation_min_clips

    selected: list[dict] = []
    for c in candidates:
        dur = c["end"] - c["start"]
        current_total = sum(sc["end"] - sc["start"] for sc in selected)

        # Would this clip push us over budget?
        if current_total + dur > total_max:
            continue

        # Check overlap with already-selected clips
        overlap = False
        for sc in selected:
            if not (c["end"] <= sc["start"] or c["start"] >= sc["end"]):
                overlap = True
                break
        if overlap:
            continue

        selected.append(c)

    if len(selected) < min_clips and candidates:
        # Not enough non-overlapping clips; fall back to the single best one
        return [candidates[0]]

    return selected


# ---------------------------------------------------------------------------
# Compilation mode
# ---------------------------------------------------------------------------

def _process_compilation(
    cfg: Config,
    queue: Queue,
    url: str,
    source_path: Path,
    source_title: str,
    transcript_path: Path,
    candidates: list[dict],
) -> list[int]:
    """Process URL in compilation mode: multiple clips → single final Short."""
    clips = _select_non_overlapping(candidates, cfg)
    log.info(
        f"Compilation mode: {len(clips)} segments selected "
        f"(min={cfg.pipeline.compilation_min_clips})"
    )

    if len(clips) == 1:
        log.info("Only one clip available — falling back to single-clip processing.")
        return _process_single_clip(cfg, queue, url, source_path, source_title,
                                     transcript_path, clips[0], tag="comp_fallback")

    first = clips[0]

    # Add a placeholder item immediately so it gets an id
    item = queue.add(
        source_url=url,
        source_title=source_title,
        start=first["start"],
        end=clips[-1]["end"],
        hook=first.get("hook", ""),
        reason=f"Compilation of {len(clips)} highlights",
        suggested_title=first.get("suggested_title", ""),
        suggested_description=first.get("suggested_description", ""),
        suggested_tags=first.get("suggested_tags", []),
        status=Status.PROCESSED,
    )

    processed_clips: list[Path] = []
    cumulative_offset = 0.0

    try:
        for i, c in enumerate(clips):
            tag = f"comp_{item.id}_{i}"
            raw = extract_clip(source_path, c["start"], c["end"], tag=tag)

            # Single-pass: compute reframe filter and combine with captions
            reframe_vf = compute_reframe_filter(raw, smoothing=cfg.pipeline.reframe_smoothing)
            captioned = burn_captions(
                raw, transcript_path, c["start"], c["end"],
                pre_vf=reframe_vf,
                offset=cumulative_offset,
            )
            processed_clips.append(captioned)
            dur = c["end"] - c["start"]
            cumulative_offset += dur
            log.info(f"  Segment {i + 1}/{len(clips)}: {dur:.1f}s → {captioned.name}")

        if len(processed_clips) < cfg.pipeline.compilation_min_clips:
            raise RuntimeError(
                f"Only {len(processed_clips)} segments succeeded "
                f"(need {cfg.pipeline.compilation_min_clips})"
            )

        # Stitch with crossfade
        compiled = concat_with_transitions(processed_clips)
        item.processed_path = str(compiled)
        item.final_path = str(compiled)
        item.status = Status.READY
        log.info(f"✅ Compilation #{item.id} READY ({len(clips)} segments)")

    except Exception:
        log.exception(f"❌ Compilation #{item.id} failed")
        item.status = Status.FAILED
    finally:
        queue.save()

    return [item.id]


# ---------------------------------------------------------------------------
# Single-clip mode (default)
# ---------------------------------------------------------------------------

def _process_single_clip(
    cfg: Config,
    queue: Queue,
    url: str,
    source_path: Path,
    source_title: str,
    transcript_path: Path,
    c: dict,
    tag: str = "",
) -> list[int]:
    """Process one LLM-detected clip: cut → reframe+captions (single pass)."""
    item = queue.add(
        source_url=url,
        source_title=source_title,
        start=c["start"],
        end=c["end"],
        hook=c.get("hook", ""),
        reason=c.get("reason", ""),
        suggested_title=c.get("suggested_title", ""),
        suggested_description=c.get("suggested_description", ""),
        suggested_tags=c.get("suggested_tags", []),
        status=Status.PROCESSED,
    )

    try:
        tag = tag or f"c{item.id}"
        raw = extract_clip(source_path, c["start"], c["end"], tag=tag)

        # Single-pass reframe + captions (instead of two separate re-encodes)
        reframe_vf = compute_reframe_filter(raw, smoothing=cfg.pipeline.reframe_smoothing)
        captioned = burn_captions(
            raw, transcript_path, c["start"], c["end"],
            pre_vf=reframe_vf,
        )

        item.processed_path = str(captioned)
        item.final_path = str(captioned)
        item.status = Status.READY
        log.info(f"✅ Clip #{item.id} READY: {item.suggested_title[:60]}")
    except Exception:
        log.exception(f"❌ Clip #{item.id} failed")
        item.status = Status.FAILED
    finally:
        queue.save()

    return [item.id]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def process_url(
    cfg: Config,
    url: str,
    *,
    mode: str | None = None,
    force: bool = False,
) -> list[int]:
    """Run the full processing pipeline for a single source URL.

    Parameters
    ----------
    mode : {"single", "compilation", None}
        Override `cfg.pipeline.compilation`. ``None`` honours config.
    force : bool
        If ``True``, bypass the queue's ``already_processed`` de-dup check.
        Used for A/B comparing single-clip vs compilation mode on the same
        source URL.

    Returns the list of clip IDs added to the queue.
    """
    ensure_data_dirs()
    queue = Queue.load()
    if not force and queue.already_processed(url):
        log.warning(f"Already processed: {url}. Skipping (use force=True to override).")
        return []

    # Resolve mode
    if mode is None:
        compilation = cfg.pipeline.compilation
    elif mode == "compilation":
        compilation = True
    elif mode == "single":
        compilation = False
    else:
        raise ValueError(f"Invalid mode {mode!r}; expected 'single', 'compilation', or None.")

    # 1. Download (cached on URL hash — re-running same URL is a no-op)
    source_path, info = download_video(url)
    source_title = info.get("title", source_path.stem)

    # 2. Transcribe (cached)
    transcript_path = transcribe(
        source_path,
        model_size=cfg.pipeline.whisper_model,
        device=cfg.pipeline.whisper_device,
    )

    # 3. Detect viral moments. detect.py picks the prompt based on
    # cfg.pipeline.compilation, so when mode is overridden we work on a
    # deep copy to avoid mutating the caller's cfg (matters for A/B runs
    # that call process_url twice on the same loaded cfg).
    if mode is not None and compilation != cfg.pipeline.compilation:
        cfg = cfg.model_copy(deep=True)
        cfg.pipeline.compilation = compilation
    candidates = detect_clips(cfg, transcript_path)
    if not candidates:
        log.warning("No clips detected.")
        return []

    # Branch: compilation vs single-clip
    if compilation:
        return _process_compilation(
            cfg, queue, url, source_path, source_title, transcript_path, candidates,
        )

    # Default: process each candidate as a separate upload-ready Short
    new_ids: list[int] = []
    for c in candidates[: cfg.pipeline.clips_per_source]:
        ids = _process_single_clip(
            cfg, queue, url, source_path, source_title, transcript_path, c,
        )
        new_ids.extend(ids)

    return new_ids
