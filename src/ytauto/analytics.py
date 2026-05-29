"""YouTube Analytics — pull per-clip performance metrics.

Uses the YouTube Analytics API v2 (`reports.query`) which is **separate**
from the Data API used for uploads. It requires a different OAuth scope
(`yt-analytics.readonly`) — first call after upgrading will trigger a
re-auth prompt.

Phase 2 only collects metrics; the feedback loop that biases discovery
based on these metrics is Phase 3 (not yet implemented).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from googleapiclient.discovery import build

from .queue import ClipItem, MetricSnapshot, Queue
from .upload import _get_credentials  # reuses the shared token w/ analytics scope
from .utils import get_logger

log = get_logger(__name__)

# Metrics we ask the API for. These are the ones that exist for Shorts
# and that we actually use for ranking. `averageViewPercentage` is the
# single best signal of a Short's quality.
_METRICS = ",".join(
    [
        "views",
        "estimatedMinutesWatched",
        "averageViewDuration",
        "averageViewPercentage",
        "likes",
        "comments",
        "shares",
        "subscribersGained",
    ]
)


def _query_one_video(youtube_id: str, start: date, end: date) -> dict[str, Any] | None:
    """Run reports.query for a single video. Returns a metric→value dict
    or None on failure (so a single bad video doesn't kill the batch)."""
    creds = _get_credentials()
    ya = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    try:
        resp = (
            ya.reports()
            .query(
                ids="channel==MINE",
                startDate=start.isoformat(),
                endDate=end.isoformat(),
                metrics=_METRICS,
                filters=f"video=={youtube_id}",
            )
            .execute()
        )
    except Exception as e:
        log.warning(f"Analytics query failed for {youtube_id}: {e}")
        return None

    headers = [h["name"] for h in resp.get("columnHeaders", [])]
    rows = resp.get("rows", []) or []
    if not rows:
        return {h: 0 for h in headers}
    return dict(zip(headers, rows[0]))


def _snapshot_from_row(row: dict[str, Any], age_hours: float) -> MetricSnapshot:
    """Coerce API row → typed MetricSnapshot (defaulting missing fields to 0)."""
    return MetricSnapshot(
        captured_at=datetime.now(timezone.utc).isoformat(),
        age_hours=round(age_hours, 1),
        views=int(row.get("views", 0) or 0),
        estimated_minutes_watched=float(row.get("estimatedMinutesWatched", 0) or 0),
        average_view_duration=float(row.get("averageViewDuration", 0) or 0),
        average_view_percentage=float(row.get("averageViewPercentage", 0) or 0),
        likes=int(row.get("likes", 0) or 0),
        comments=int(row.get("comments", 0) or 0),
        shares=int(row.get("shares", 0) or 0),
        subscribers_gained=int(row.get("subscribersGained", 0) or 0),
    )


def pull_metrics(
    only_id: int | None = None,
    max_age_days: int = 30,
) -> list[tuple[int, MetricSnapshot]]:
    """Pull current metrics for every UPLOADED clip (or just `only_id`).

    Appends a `MetricSnapshot` to each clip's `metrics` list and persists
    the queue. Returns the list of (clip_id, snapshot) pairs touched.

    Skips clips whose upload is older than `max_age_days` (we don't keep
    polling forever — Phase 3 ranking only needs ~7-14d of data).
    """
    q = Queue.load()
    targets: list[ClipItem] = []
    if only_id is not None:
        it = q.get(only_id)
        if it.youtube_id:
            targets.append(it)
    else:
        for it in q.items:
            if not it.youtube_id or not it.uploaded_at:
                continue
            uploaded = datetime.fromisoformat(it.uploaded_at)
            if uploaded.tzinfo is None:
                uploaded = uploaded.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - uploaded).days > max_age_days:
                continue
            targets.append(it)

    if not targets:
        log.info("No uploaded clips eligible for metrics pull.")
        return []

    today = date.today()
    out: list[tuple[int, MetricSnapshot]] = []
    for it in targets:
        uploaded_dt = datetime.fromisoformat(it.uploaded_at)  # type: ignore[arg-type]
        if uploaded_dt.tzinfo is None:
            uploaded_dt = uploaded_dt.replace(tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - uploaded_dt).total_seconds() / 3600.0
        # Analytics API operates in whole-day windows; query from upload-day
        # to today (inclusive). One day later = +1 to be safe.
        start_d = uploaded_dt.date()
        end_d = today + timedelta(days=1)
        row = _query_one_video(it.youtube_id, start_d, end_d)  # type: ignore[arg-type]
        if row is None:
            continue
        snap = _snapshot_from_row(row, age_hours)
        it.metrics.append(snap)
        out.append((it.id, snap))
        log.info(
            f"📊 #{it.id} ({it.youtube_id}) @ {age_hours:.0f}h: "
            f"views={snap.views} avd={snap.average_view_duration:.1f}s "
            f"avp={snap.average_view_percentage:.1f}% likes={snap.likes}"
        )

    q.save()
    return out
