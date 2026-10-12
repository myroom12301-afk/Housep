import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .models import Listing, MAX_AGE_SECONDS
from .parser import HouseParser
from .storage import HouseStore

logger = logging.getLogger(__name__)
Notifier = Callable[[Listing], Awaitable[bool]]


@dataclass
class ScanResult:
    found: int
    new_ids: int
    initialized: bool
    notified: int
    duplicates: int = 0


class HouseMonitor:
    def __init__(self, parser: HouseParser, store: HouseStore, *, clock=time.time):
        self.parser = parser
        self.store = store
        self.clock = clock
        self._lock = asyncio.Lock()

    async def check(self, tracker_id: str, url: str, notify: Notifier, *, created_at: float) -> ScanResult:
        if not math.isfinite(created_at):
            raise ValueError("Некорректное время создания трекера")
        # One scheduler, one browser, sequential trackers, as in Lalaper.
        async with self._lock:
            initialized = await self.store.tracker(tracker_id, url)
            records = await self.store.records(tracker_id)
            # Raises on a failed search page. No partial baseline is committed.
            listings = await self.parser.fetch_listings(url)
            current = {item.id: item for item in listings}
            new_ids = len(current.keys() - records.keys())
            needs_details = []
            for item in current.values():
                record = records.get(item.id)
                cached = Listing(**json.loads(record["payload"])) if record else None
                if cached and cached.published_earliest is not None:
                    item.published_text = cached.published_text
                    item.published_earliest = cached.published_earliest
                    item.published_latest = cached.published_latest
                    item.raised_text = cached.raised_text
                    item.attributes = cached.attributes | item.attributes
                    # Search snippets must not replace a full description
                    # used to recognize reposts at district-only addresses.
                    item.description = cached.description or item.description
                elif not record or self.clock() - record["first_seen"] <= MAX_AGE_SECONDS:
                    needs_details.append(item)
            # Retry unknown dates even if an ad left the eight search pages.
            for ad_id, record in records.items():
                if (
                    record["status"] == "waiting" and ad_id not in current
                    and self.clock() - record["first_seen"] <= MAX_AGE_SECONDS
                ):
                    item = Listing(**json.loads(record["payload"]))
                    current[ad_id] = item
                    needs_details.append(item)
            for item in await self.parser.enrich(needs_details):
                current[item.id] = item
            duplicates = await self.store.save_scan(
                tracker_id, list(current.values()), self.clock(), created_at=created_at,
            )

            notified = 0
            for item in await self.store.pending(tracker_id):
                # Recheck legacy pending deliveries too, including ads that
                # left the search. A restart/pause never moves the cutoff.
                if not item.is_fresh(self.clock(), published_after=created_at):
                    await self.store.set_status(tracker_id, item.id, "ignored")
                    continue
                try:
                    delivered = await notify(item)
                except Exception:
                    logger.exception("Ошибка уведомления для %s", item.id)
                    delivered = False
                if delivered:
                    await self.store.set_status(tracker_id, item.id, "sent")
                    notified += 1
            return ScanResult(len(listings), new_ids, not initialized, notified, duplicates)
