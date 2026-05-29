"""Transcription via faster-whisper.

We always request word-level timestamps because they're needed for both
viral-moment detection and animated captions.
"""

from __future__ import annotations

import json
from pathlib import Path

from .config import DATA_DIR
from .utils import get_logger, short_hash

log = get_logger(__name__)

_model_cache: dict[str, object] = {}


def _get_model(model_size: str, device: str):
    key = f"{model_size}:{device}"
    if key not in _model_cache:
        # Imported lazily — model loading is heavy.
        from faster_whisper import WhisperModel

        log.info(f"🧠 Loading whisper model: {model_size} on {device}")
        compute_type = "int8" if device == "cpu" else "float16"
        _model_cache[key] = WhisperModel(model_size, device=device, compute_type=compute_type)
    return _model_cache[key]


def transcribe(video_path: Path, model_size: str = "base.en", device: str = "cpu") -> Path:
    """Transcribe a video. Returns the path to the JSON transcript.

    JSON shape:
        {
          "text": "...full text...",
          "segments": [{"start": 0.0, "end": 3.2, "text": "..."}, ...],
          "words":    [{"start": 0.0, "end": 0.4, "word": "hello"}, ...]
        }
    """
    out_dir = DATA_DIR / "transcripts"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{video_path.stem}__{short_hash(str(video_path))}.json"

    if out_path.exists():
        log.info(f"✓ Cached transcript: {out_path.name}")
        return out_path

    model = _get_model(model_size, device)
    log.info(f"🎙️  Transcribing {video_path.name} (this can take a while)…")

    segments_iter, _info = model.transcribe(  # type: ignore[attr-defined]
        str(video_path),
        word_timestamps=True,
        vad_filter=True,
        beam_size=1,
    )

    segments_out = []
    words_out = []
    full_text_parts: list[str] = []

    for seg in segments_iter:
        segments_out.append({"start": seg.start, "end": seg.end, "text": seg.text.strip()})
        full_text_parts.append(seg.text.strip())
        for w in (seg.words or []):
            words_out.append({"start": w.start, "end": w.end, "word": w.word.strip()})

    out = {
        "text": " ".join(full_text_parts),
        "segments": segments_out,
        "words": words_out,
    }
    out_path.write_text(json.dumps(out, ensure_ascii=False))
    log.info(f"✓ Transcript saved: {out_path.name} ({len(words_out)} words)")
    return out_path
