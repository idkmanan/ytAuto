"""Review queue: tracks every clip's status from generation to upload.

Backed by a single JSON file (`data/queue.json`).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field

from .config import DATA_DIR

QUEUE_PATH = DATA_DIR / "queue.json"


class Status(str, Enum):
    # PROCESSED is retained for back-compat with older queue.json files
    # written before the intro layer was removed. New pipeline runs go
    # straight to READY.
    PROCESSED = "processed"
    READY = "ready"           # final video on disk, awaiting upload
    UPLOADED = "uploaded"
    SKIPPED = "skipped"
    FAILED = "failed"


class MetricSnapshot(BaseModel):
    """A point-in-time read of a clip's YouTube Analytics performance.

    Captured by `ytauto pull-metrics`. We append (never overwrite) so a
    clip accumulates a time-series we can later use for ranking sources.
    """
    captured_at: str
    age_hours: float
    views: int = 0
    estimated_minutes_watched: float = 0.0
    average_view_duration: float = 0.0       # seconds
    average_view_percentage: float = 0.0     # 0-100
    likes: int = 0
    comments: int = 0
    shares: int = 0
    subscribers_gained: int = 0


class ClipItem(BaseModel):
    id: int
    source_url: str
    source_title: str
    start: float
    end: float
    hook: str                          # the LLM-detected hook line
    reason: str                        # why the LLM thought this would go viral
    suggested_title: str
    suggested_description: str
    suggested_tags: list[str] = Field(default_factory=list)
    processed_path: Optional[str] = None   # reframed + captioned
    final_path: Optional[str] = None       # ready to upload (== processed_path)
    status: Status = Status.PROCESSED
    youtube_id: Optional[str] = None
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    uploaded_at: Optional[str] = None
    # Phase 2: per-clip analytics time-series (appended by `pull-metrics`).
    metrics: list[MetricSnapshot] = Field(default_factory=list)


class Queue(BaseModel):
    next_id: int = 1
    items: list[ClipItem] = Field(default_factory=list)

    @classmethod
    def load(cls) -> "Queue":
        if not QUEUE_PATH.exists():
            return cls()
        return cls.model_validate_json(QUEUE_PATH.read_text())

    def save(self) -> None:
        QUEUE_PATH.parent.mkdir(parents=True, exist_ok=True)
        QUEUE_PATH.write_text(self.model_dump_json(indent=2))

    def add(self, **fields) -> ClipItem:
        item = ClipItem(id=self.next_id, **fields)
        self.next_id += 1
        self.items.append(item)
        return item

    def get(self, item_id: int) -> ClipItem:
        for it in self.items:
            if it.id == item_id:
                return it
        raise KeyError(f"No clip with id {item_id}")

    def by_status(self, status: Status) -> list[ClipItem]:
        return [i for i in self.items if i.status == status]

    def already_processed(self, source_url: str) -> bool:
        return any(i.source_url == source_url for i in self.items)
