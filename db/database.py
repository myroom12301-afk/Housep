from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import aiosqlite

BISHKEK = timezone(timedelta(hours=6))


def today():
    return datetime.now(BISHKEK).date()


def now():
    return datetime.now(timezone.utc).isoformat()


@asynccontextmanager
async def connection(path, *, write=False):
    async with aiosqlite.connect(path, timeout=30) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys = ON")
        if write:
            await db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            if write:
                await db.commit()
        except BaseException:
            await db.rollback()
            raise


async def init_db(path):
    async with connection(path) as db:
        await db.execute("PRAGMA journal_mode = WAL")
        await db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, username TEXT, created_at TEXT NOT NULL,
                subscription_until TEXT, extra_trackers INTEGER NOT NULL DEFAULT 0,
                is_blocked INTEGER NOT NULL DEFAULT 0, last_promo_sent TEXT
            );
            CREATE TABLE IF NOT EXISTS trackers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                name TEXT NOT NULL, house_url TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                is_deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tracker_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(user_id), description TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
                admin_notified INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                kind TEXT NOT NULL CHECK(kind IN ('new_sub','renewal','extra_slots')),
                days INTEGER NOT NULL, slot_count INTEGER NOT NULL, base_slots INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                status TEXT NOT NULL DEFAULT 'awaiting_receipt',
                receipt_file_id TEXT, receipt_kind TEXT,
                created_at TEXT NOT NULL, decided_at TEXT, reason TEXT,
                admin_notified INTEGER NOT NULL DEFAULT 0,
                user_notified INTEGER NOT NULL DEFAULT 0, result TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_open_payment_per_user
                ON payments(user_id) WHERE status IN ('awaiting_receipt','pending');
            CREATE TABLE IF NOT EXISTS sent_reminders (
                user_id INTEGER NOT NULL REFERENCES users(user_id),
                type TEXT NOT NULL, date TEXT NOT NULL,
                PRIMARY KEY(user_id, type, date)
            );
            CREATE INDEX IF NOT EXISTS trackers_user ON trackers(user_id, is_deleted);
        """)
