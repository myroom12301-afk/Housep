import json
import logging
from pathlib import Path

import aiosqlite

from .duplicates import fingerprints
from .models import Listing, MAX_AGE_SECONDS
from .parser import search_url


logger = logging.getLogger(__name__)


class HouseStore:
    """Separate tables: Lalaper's seven-day seen_ads cleanup cannot erase these IDs."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self.connection: aiosqlite.Connection | None = None

    async def __aenter__(self):
        self.connection = await aiosqlite.connect(self.path)
        self.connection.row_factory = aiosqlite.Row
        await self.connection.executescript("""
            PRAGMA foreign_keys = ON;
            PRAGMA busy_timeout = 5000;
            CREATE TABLE IF NOT EXISTS house_trackers (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                is_initialized INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS house_seen_ads (
                tracker_id TEXT NOT NULL REFERENCES house_trackers(id),
                ad_id TEXT NOT NULL,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN ('baseline', 'waiting', 'pending', 'ignored', 'sent')
                ),
                PRIMARY KEY (tracker_id, ad_id)
            );
            CREATE TABLE IF NOT EXISTS house_publications (
                ad_id TEXT PRIMARY KEY,
                published_text TEXT NOT NULL,
                published_earliest REAL NOT NULL,
                published_latest REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS house_fingerprints (
                tracker_id TEXT NOT NULL REFERENCES house_trackers(id),
                fingerprint TEXT NOT NULL,
                ad_id TEXT NOT NULL,
                PRIMARY KEY (tracker_id, fingerprint)
            );
        """)
        await self.connection.commit()
        return self

    async def __aexit__(self, *args):
        await self.connection.close()
        self.connection = None

    async def tracker(self, tracker_id: str, url: str) -> bool:
        url = search_url(url)
        await self.connection.execute(
            "INSERT OR IGNORE INTO house_trackers(id, url) VALUES (?, ?)", (tracker_id, url)
        )
        await self.connection.commit()
        async with self.connection.execute(
            "SELECT * FROM house_trackers WHERE id = ?", (tracker_id,)
        ) as cursor:
            row = await cursor.fetchone()
        # Existing databases retain the old search= URL. Its q= equivalent is
        # the same tracker; compare normalized URLs without resetting history
        # or rewriting the saved URL. Real filter changes still require a new ID.
        if search_url(row["url"]) != url:
            raise ValueError("URL трекера изменился: создайте новый tracker_id для новой выдачи")
        return bool(row["is_initialized"])

    async def records(self, tracker_id: str) -> dict[str, dict]:
        async with self.connection.execute(
            "SELECT * FROM house_seen_ads WHERE tracker_id = ?", (tracker_id,)
        ) as cursor:
            return {row["ad_id"]: dict(row) for row in await cursor.fetchall()}

    async def publications(self, ad_ids: list[str]) -> dict[str, dict]:
        result = {}
        identifiers = list(dict.fromkeys(ad_ids))
        for start in range(0, len(identifiers), 500):
            batch = identifiers[start:start + 500]
            placeholders = ','.join('?' for _ in batch)
            async with self.connection.execute(
                f"SELECT * FROM house_publications WHERE ad_id IN ({placeholders})", batch,
            ) as cursor:
                for row in await cursor.fetchall():
                    values = dict(row)
                    result[values.pop('ad_id')] = values
        return result

    async def save_scan(self, tracker_id: str, items: list[Listing], now: float, *, created_at: float) -> int:
        """Commit the complete scan and initialization together, before sending."""
        await self.connection.execute("BEGIN IMMEDIATE")
        try:
            async with self.connection.execute(
                "SELECT is_initialized FROM house_trackers WHERE id = ?", (tracker_id,)
            ) as cursor:
                tracker = await cursor.fetchone()
            initialized = bool(tracker[0])
            await self.connection.execute(
                "UPDATE house_seen_ads SET status = 'ignored' "
                "WHERE tracker_id = ? AND status = 'waiting' AND first_seen < ?",
                (tracker_id, now - MAX_AGE_SECONDS),
            )
            existing = await self.records(tracker_id)
            async with self.connection.execute(
                "SELECT fingerprint, ad_id FROM house_fingerprints WHERE tracker_id = ?", (tracker_id,),
            ) as cursor:
                owners = {row["fingerprint"]: row["ad_id"] for row in await cursor.fetchall()}
            additions = {}

            def remember(item):
                # Unknown/future publication dates cannot reserve a property
                # and prevent a later, verifiable listing from being sent.
                if (item.published_earliest is None or item.published_latest is None
                        or not item.published_earliest <= item.published_latest <= now):
                    return
                keys = fingerprints(item)
                owner = next((owners[key] for key in keys if key in owners), item.id)
                for key in keys:
                    if key not in owners:
                        owners[key] = owner
                        additions[key] = owner

            # Backfill from existing SQLite payloads on upgrade, including
            # ads no longer in the search. Prefer previously sent originals.
            for record in sorted(existing.values(), key=lambda row: (
                row["status"] != "sent", row["first_seen"], row["ad_id"],
            )):
                if record["status"] != "waiting":
                    remember(Listing(**json.loads(record["payload"])))
            # On the first scan an older original must suppress its fresh
            # repost even if the site placed the repost before the original.
            for item in sorted(items, key=lambda item: (
                item.published_earliest if item.published_earliest is not None else float("inf"), item.id,
            )):
                remember(item)
            for item in items:
                if (
                    item.published_earliest is not None
                    and item.published_latest is not None
                    and item.published_earliest <= item.published_latest <= now
                ):
                    # Absolute bounds survive restarts and remain old as time
                    # passes. No tracker or notification status is shared.
                    await self.connection.execute("""
                        INSERT OR IGNORE INTO house_publications
                            (ad_id, published_text, published_earliest, published_latest)
                        VALUES (?, ?, ?, ?)
                    """, (item.id, item.published_text,
                          item.published_earliest, item.published_latest))
                previous = existing.get(item.id)
                if previous and previous["status"] in {"baseline", "ignored", "sent"}:
                    status = previous["status"]
                elif item.published_earliest is None or item.published_latest is None:
                    status = "waiting"
                elif item.is_fresh(now, published_after=created_at):
                    # A new publication between tracker creation and its first
                    # completed scan must not be silently put in the baseline.
                    status = "pending"
                else:
                    status = "ignored" if initialized else "baseline"
                await self.connection.execute("""
                    INSERT INTO house_seen_ads
                        (tracker_id, ad_id, first_seen, last_seen, payload, status)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (tracker_id, ad_id) DO UPDATE SET
                        last_seen = excluded.last_seen,
                        payload = excluded.payload,
                        status = excluded.status
                """, (tracker_id, item.id, now, item.fetched_at,
                      json.dumps(item.to_dict(), ensure_ascii=False), status))
            await self.connection.executemany(
                "INSERT INTO house_fingerprints (tracker_id, fingerprint, ad_id) VALUES (?, ?, ?)",
                [(tracker_id, key, ad_id) for key, ad_id in additions.items()],
            )
            duplicates = 0
            # Include pending deliveries from before the upgrade and ads
            # that left the current search. Keep the representative pending
            # on delivery failure; suppress only the other IDs in its group.
            for item in await self.pending(tracker_id):
                duplicate_of = next((owners[key] for key in fingerprints(item)
                                     if key in owners and owners[key] != item.id), None)
                if duplicate_of is not None:
                    await self.connection.execute(
                        "UPDATE house_seen_ads SET status = 'ignored' WHERE tracker_id = ? AND ad_id = ?",
                        (tracker_id, item.id),
                    )
                    duplicates += 1
                    logger.info("Трекер %s: дубликат по параметрам %s, исходное объявление %s",
                                tracker_id, item.id, duplicate_of)
            await self.connection.execute(
                "UPDATE house_trackers SET is_initialized = 1 WHERE id = ?", (tracker_id,)
            )
            await self.connection.commit()
            return duplicates
        except BaseException:
            await self.connection.rollback()
            raise

    async def pending(self, tracker_id: str) -> list[Listing]:
        async with self.connection.execute(
            "SELECT payload FROM house_seen_ads WHERE tracker_id = ? AND status = 'pending'",
            (tracker_id,),
        ) as cursor:
            return [Listing(**json.loads(row[0])) for row in await cursor.fetchall()]

    async def set_status(self, tracker_id: str, ad_id: str, status: str):
        await self.connection.execute(
            "UPDATE house_seen_ads SET status = ? WHERE tracker_id = ? AND ad_id = ?",
            (status, tracker_id, ad_id),
        )
        await self.connection.commit()
