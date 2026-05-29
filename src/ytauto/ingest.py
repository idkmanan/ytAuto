"""Source ingestion via yt-dlp."""

from __future__ import annotations

from pathlib import Path

import yt_dlp

from .config import DATA_DIR
from .utils import get_logger, sanitize_filename, short_hash

log = get_logger(__name__)


def download_video(url: str) -> tuple[Path, dict]:
    """Download a single video to data/sources/. Returns (mp4_path, info_dict)."""
    out_dir = DATA_DIR / "sources"
    out_dir.mkdir(parents=True, exist_ok=True)

    h = short_hash(url)
    out_template = str(out_dir / f"%(title).80s_{h}.%(ext)s")

    ydl_opts = {
        # Prefer high-bitrate H.264 (avc1) over AV1 — YouTube's AV1 streams are
        # often 30-50% lower bitrate than the AVC equivalent at the same
        # resolution, which directly hurts our re-encoded output. Fall back
        # gracefully to whatever's available.
        "format": (
            "bestvideo[height<=1080][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
            "bestvideo[height<=1080]+bestaudio/"
            "best[height<=1080]/best"
        ),
        "merge_output_format": "mp4",
        "outtmpl": out_template,
        "quiet": True,
        "no_warnings": True,
        "writeinfojson": False,
        "noprogress": True,
    }

    log.info(f"⬇️  Downloading {url}")
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        # yt-dlp returns the actual file path in 'requested_downloads'
        if "requested_downloads" in info and info["requested_downloads"]:
            path = Path(info["requested_downloads"][0]["filepath"])
        else:
            # Fallback: reconstruct from template
            title = sanitize_filename(info.get("title", "video"))[:80]
            path = out_dir / f"{title}_{h}.mp4"
    log.info(f"✓ Saved to {path}")
    return path, info


def list_channel_videos(url: str, max_count: int = 1) -> list[str]:
    """List recent video URLs from a channel/playlist URL (no download)."""
    ydl_opts = {
        "quiet": True,
        "extract_flat": True,
        "playlistend": max_count,
        "no_warnings": True,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    entries = info.get("entries", []) if info else []
    urls: list[str] = []
    for e in entries[:max_count]:
        if not e:
            continue
        # Extract-flat returns 'url' as the video id or URL depending on extractor.
        u = e.get("url") or e.get("webpage_url")
        if u and u.startswith("http"):
            urls.append(u)
        elif u:
            urls.append(f"https://www.youtube.com/watch?v={u}")
    return urls
