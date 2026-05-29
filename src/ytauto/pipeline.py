"""End-to-end processing pipeline (everything except upload)."""

from __future__ import annotations

from pathlib import Path

from .captions import burn_captions
from .clip import extract_clip
from .config import Config, ensure_data_dirs
from .detect import detect_clips
from .ingest import download_video
from .queue import Queue, Status
from .reframe import reframe_to_vertical
from .transcribe import transcribe
from .utils import get_logger

log = get_logger(__name__)


def process_url(cfg: Config, url: str) -> list[int]:
    """Run the full processing pipeline for a single source URL.

    Returns the list of clip IDs added to the queue.
    """
    ensure_data_dirs()
    queue = Queue.load()
    if queue.already_processed(url):
        log.warning(f"⚠️  Already processed: {url}. Skipping.")
        return []

    # 1. Download
    source_path, info = download_video(url)
    source_title = info.get("title", source_path.stem)

    # 2. Transcribe
    transcript_path = transcribe(
        source_path,
        model_size=cfg.pipeline.whisper_model,
        device=cfg.pipeline.whisper_device,
    )

    # 3. Detect viral moments
    candidates = detect_clips(cfg, transcript_path)
    if not candidates:
        log.warning("No clips detected.")
        return []

    new_ids: list[int] = []
    for i, c in enumerate(candidates[: cfg.pipeline.clips_per_source]):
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
            # 4. Cut
            raw = extract_clip(source_path, c["start"], c["end"], tag=f"c{item.id}")
            # 5. Reframe
            vert = reframe_to_vertical(raw, smoothing=cfg.pipeline.reframe_smoothing)
            # 6. Captions
            captioned = burn_captions(vert, transcript_path, c["start"], c["end"])
            item.processed_path = str(captioned)
            # No intro layer → the captioned mp4 IS the final upload artifact.
            item.final_path = str(captioned)
            item.status = Status.READY
            new_ids.append(item.id)
            log.info(f"✅ Clip #{item.id} READY: {item.suggested_title[:60]}")
        except Exception:
            log.exception(f"❌ Clip #{item.id} failed")
            item.status = Status.FAILED
        finally:
            queue.save()

    return new_ids
