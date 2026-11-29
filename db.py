import aiosqlite
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).resolve().parent.parent / "fameds_vpn.sqlite3"


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                referred_by INTEGER,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tariff_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP
            )
            """
        )
        await db.commit()


async def get_or_create_user(
    user_id: int,
    username: str | None = None,
    first_name: str | None = None,
    referred_by: int | None = None,
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO users
                (user_id, username, first_name, referred_by)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, username, first_name, referred_by),
        )
        await db.execute(
            """
            UPDATE users
            SET username = ?, first_name = ?
            WHERE user_id = ?
            """,
            (username, first_name, user_id),
        )
        await db.commit()


async def get_user(user_id: int) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def list_users(limit: int = 100) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM users ORDER BY joined_at DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]


async def list_subscriptions(
    user_id: int | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if user_id is None:
            query = """
                SELECT * FROM subscriptions
                ORDER BY created_at DESC LIMIT ?
            """
            params = (limit,)
        else:
            query = """
                SELECT * FROM subscriptions
                WHERE user_id = ?
                ORDER BY created_at DESC LIMIT ?
            """
            params = (user_id, limit)

        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]


async def get_stats() -> dict[str, int]:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as cursor:
            users_row = await cursor.fetchone()
        async with db.execute(
            "SELECT COUNT(*) FROM subscriptions"
        ) as cursor:
            subs_row = await cursor.fetchone()
        async with db.execute(
            "SELECT COUNT(*) FROM subscriptions WHERE status = 'active'"
        ) as cursor:
            active_row = await cursor.fetchone()

    return {
        "users": int(users_row[0]) if users_row else 0,
        "subscriptions": int(subs_row[0]) if subs_row else 0,
        "active_subscriptions": int(active_row[0]) if active_row else 0,
    }
