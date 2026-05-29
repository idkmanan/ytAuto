"""Build YouTube upload metadata.

The LLM (in detect.py) already suggested title/desc/tags. This module merges
those with the channel branding, hashtag pool, and source-attribution credit.
"""

from __future__ import annotations

import random

from .config import Config
from .queue import ClipItem


def build_title(item: ClipItem) -> str:
    title = (item.suggested_title or item.hook or "Founder insight").strip()
    # YouTube hard cap is 100 chars. Shorts work best <= 60.
    if len(title) > 95:
        title = title[:92] + "…"
    if "#shorts" not in title.lower():
        # Some creators put #shorts in title; we'll let it live in description/tags.
        pass
    return title


def build_description(cfg: Config, item: ClipItem) -> str:
    base = (item.suggested_description or item.hook or "").strip()
    # str.format silently ignores extra kwargs, so older templates that only
    # reference {source_url} still work.
    credit = cfg.channel.branding.credit_template.format(
        source_url=item.source_url,
        source_title=item.source_title,
    )
    # Shuffle hashtags to avoid templating fingerprints.
    pool = list(cfg.upload.hashtag_pool)
    random.shuffle(pool)
    # Always include #shorts first (signals format to YouTube).
    if "#shorts" in pool:
        pool.remove("#shorts")
    hashtags = ["#shorts"] + pool[:4]
    desc = f"{base}\n\n{credit}\n\n{' '.join(hashtags)}"
    return desc[:4900]  # YT cap is 5000


def build_tags(cfg: Config, item: ClipItem) -> list[str]:
    seen: set[str] = set()
    tags: list[str] = []
    for t in (item.suggested_tags or []) + [h.lstrip("#") for h in cfg.upload.hashtag_pool]:
        t = t.strip().lower()
        if t and t not in seen:
            seen.add(t)
            tags.append(t)
    return tags[:15]
