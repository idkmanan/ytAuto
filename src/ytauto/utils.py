"""Shared utilities."""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
from pathlib import Path

from rich.logging import RichHandler

_log_configured = False


def get_logger(name: str = "ytauto") -> logging.Logger:
    global _log_configured
    if not _log_configured:
        logging.basicConfig(
            level=logging.INFO,
            format="%(message)s",
            datefmt="[%X]",
            handlers=[RichHandler(rich_tracebacks=True, show_path=False)],
        )
        _log_configured = True
    return logging.getLogger(name)


def require_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found on PATH. Install it (e.g. `sudo apt install ffmpeg`).")


def run_ffmpeg(args: list[str], *, quiet: bool = True) -> None:
    """Run an ffmpeg command, raising on non-zero exit."""
    require_ffmpeg()
    cmd = ["ffmpeg", "-y", "-hide_banner"]
    if quiet:
        cmd += ["-loglevel", "error"]
    cmd += args
    result = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed:\n{result.stderr}")


def ffprobe_duration(path: Path) -> float:
    """Return media duration in seconds."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
    )
    return float(out.strip())


def short_hash(text: str, length: int = 10) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:length]


def sanitize_filename(s: str, max_len: int = 80) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in s)
    return safe[:max_len].strip("_")


def format_timestamp_ass(seconds: float) -> str:
    """Format seconds as ASS timestamp: H:MM:SS.cs."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"
