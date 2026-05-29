"""Source discovery — find candidate long-form videos to clip from.

Uses yt-dlp's `ytsearch` to query YouTube without burning Data API quota.
Filters results by view-velocity, duration window, recency, and an optional
channel allowlist. Maintains a JSON cache (`data/candidates.json`) of
already-seen URLs so the same source is never returned twice.

This module is the entry point of the autonomous loop: `ytauto auto` calls
`discover_candidates(cfg)` to pick tomorrow's source.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yt_dlp

from .config import DATA_DIR, Config
from .queue import Queue
from .utils import get_logger

log = get_logger(__name__)

CANDIDATES_PATH = DATA_DIR / "candidates.json"


def _load_seen() -> set[str]:
    """URLs we've already scored or processed (so we don't re-discover)."""
    seen: set[str] = set()
    if CANDIDATES_PATH.exists():
        try:
            data = json.loads(CANDIDATES_PATH.read_text())
            seen.update(data.get("seen", []))
        except (json.JSONDecodeError, OSError):
            log.warning(f"Could not read {CANDIDATES_PATH}; ignoring.")
    # Also exclude URLs already in the queue (de-dup against past runs).
    q = Queue.load()
    seen.update(i.source_url for i in q.items)
    return seen


def _save_seen(seen: set[str]) -> None:
    CANDIDATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    CANDIDATES_PATH.write_text(
        json.dumps({"seen": sorted(seen), "updated_at": datetime.now(timezone.utc).isoformat()}, indent=2)
    )


def _hours_since_upload(upload_date: str | None) -> float:
    """`upload_date` is yt-dlp's YYYYMMDD string."""
    if not upload_date or len(upload_date) != 8:
        return 1e9  # treat unknown age as "ancient" → fails velocity filter
    try:
        dt = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return 1e9
    delta = datetime.now(timezone.utc) - dt
    return max(delta.total_seconds() / 3600.0, 1.0)  # min 1h to avoid div-by-zero


def _search_one_query(query: str, n: int) -> list[dict[str, Any]]:
    """Run a single YouTube search via yt-dlp. Returns full info dicts."""
    # `extract_flat="in_playlist"` gives us URLs cheaply, then we re-extract
    # each one for full metadata (view_count, upload_date, duration).
    list_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "noprogress": True,
    }
    # `ytsearchN:query` returns N results sorted by YouTube's relevance.
    # `ytsearchdate` would order by date but tends to surface low-quality
    # zero-view uploads; relevance + a velocity filter is a better pick.
    search_url = f"ytsearch{n}:{query}"
    try:
        with yt_dlp.YoutubeDL(list_opts) as ydl:
            info = ydl.extract_info(search_url, download=False)
    except Exception as e:  # yt-dlp can throw a wide variety
        log.warning(f"Search failed for '{query}': {e}")
        return []

    entries = (info or {}).get("entries", []) or []
    urls = []
    for e in entries:
        if not e:
            continue
        u = e.get("url") or e.get("webpage_url")
        if not u:
            continue
        if not u.startswith("http"):
            u = f"https://www.youtube.com/watch?v={u}"
        urls.append(u)

    # Now re-extract each URL for full metadata. This is ~1s per URL but
    # gives us reliable view_count + upload_date.
    detail_opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noprogress": True}
    results: list[dict[str, Any]] = []
    with yt_dlp.YoutubeDL(detail_opts) as ydl:
        for u in urls:
            try:
                d = ydl.extract_info(u, download=False, process=False)
            except Exception as e:
                log.debug(f"Skip {u}: {e}")
                continue
            if d:
                results.append(d)
    return results


def _passes_filters(info: dict[str, Any], cfg: Config) -> tuple[bool, str]:
    """Return (passes, reason). `reason` is for log output on rejection."""
    dc = cfg.discovery
    duration = info.get("duration") or 0
    if duration < dc.min_duration_seconds:
        return False, f"too short ({duration}s)"
    if duration > dc.max_duration_seconds:
        return False, f"too long ({duration}s)"

    age_h = _hours_since_upload(info.get("upload_date"))
    if age_h > dc.max_age_days * 24:
        return False, f"too old ({age_h / 24:.1f}d)"

    views = info.get("view_count") or 0
    velocity = views / age_h
    if velocity < dc.min_views_per_hour:
        return False, f"low velocity ({velocity:.1f} v/hr)"

    # Optional channel allowlist (handles or channel IDs).
    if dc.allowed_channels:
        ch_id = (info.get("channel_id") or "").lower()
        ch_handle = (info.get("uploader_id") or "").lower().lstrip("@")
        ch_url = (info.get("channel_url") or "").lower()
        allow = {c.lower().lstrip("@").rsplit("/", 1)[-1] for c in dc.allowed_channels}
        if not (ch_id in allow or ch_handle in allow or any(c in ch_url for c in allow)):
            return False, f"channel not allowlisted ({ch_handle or ch_id})"

    return True, "ok"


def discover_candidates(cfg: Config, limit: int | None = None) -> list[dict[str, Any]]:
    """Search configured queries, filter, and return ranked candidates.

    Side effects:
      - Updates `data/candidates.json` with every URL seen (for de-dup).

    Returns: list of {url, title, channel, duration, view_count, velocity}
    sorted by velocity descending.
    """
    if not cfg.discovery.queries:
        log.warning("No discovery queries configured. Edit config.yaml `discovery.queries`.")
        return []

    seen = _load_seen()
    all_hits: dict[str, dict[str, Any]] = {}  # de-dup across queries by URL

    per_query = max(cfg.discovery.results_per_query, 1)
    for q in cfg.discovery.queries:
        log.info(f"🔎 search: {q!r} (top {per_query})")
        for info in _search_one_query(q, per_query):
            url = info.get("webpage_url") or info.get("original_url")
            if not url:
                vid = info.get("id")
                if vid:
                    url = f"https://www.youtube.com/watch?v={vid}"
            if not url or url in seen or url in all_hits:
                continue
            ok, reason = _passes_filters(info, cfg)
            age_h = _hours_since_upload(info.get("upload_date"))
            views = info.get("view_count") or 0
            velocity = views / age_h
            entry = {
                "url": url,
                "title": info.get("title", ""),
                "channel": info.get("uploader") or info.get("channel", ""),
                "channel_url": info.get("channel_url", ""),
                "duration": info.get("duration") or 0,
                "view_count": views,
                "age_hours": round(age_h, 1),
                "velocity": round(velocity, 2),
                "passed": ok,
                "reason": reason,
            }
            all_hits[url] = entry
            if not ok:
                log.debug(f"  ✗ {entry['title'][:60]} — {reason}")

    # Mark every URL we've inspected as seen, so we don't re-search them
    # tomorrow. (We still re-evaluate non-passers if their velocity changes —
    # but only if discovery config changes, since cfg-driven re-runs mean a
    # different filter pass.) Conservative choice: only mark passing ones as
    # seen, so a video that "ages into" velocity threshold can be picked up
    # later. ← chosen.
    passed = [e for e in all_hits.values() if e["passed"]]
    passed.sort(key=lambda e: e["velocity"], reverse=True)

    # Persist seen set (only successful candidates we'll likely process).
    for e in passed:
        seen.add(e["url"])
    _save_seen(seen)

    if limit is not None:
        passed = passed[:limit]
    log.info(f"✓ {len(passed)} candidate(s) pass filters (out of {len(all_hits)} inspected)")
    return passed
