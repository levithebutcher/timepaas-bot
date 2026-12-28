import time
from contextlib import asynccontextmanager
import aiosqlite
from bot.config import DATABASE_PATH, DUMP_CHANNEL_ID


@asynccontextmanager
async def _connect_db():
    async with aiosqlite.connect(DATABASE_PATH, timeout=15.0) as db:
        await db.execute("PRAGMA busy_timeout=15000")
        yield db


async def init_db():
    """Initialize database tables for user and bot settings with WAL mode for concurrency."""
    async with aiosqlite.connect(DATABASE_PATH, timeout=15.0) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA busy_timeout=15000")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER PRIMARY KEY,
                custom_thumb TEXT,
                custom_caption TEXT,
                auto_extract_zip INTEGER DEFAULT 1,
                auto_delete_link INTEGER DEFAULT 1
            )
        """)
        # Backward-compatible schema migration
        try:
            await db.execute("ALTER TABLE user_settings ADD COLUMN auto_delete_link INTEGER DEFAULT 1")
        except Exception:
            pass
        await db.execute("""
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS url_cache (
                canonical_key TEXT PRIMARY KEY,
                file_id TEXT,
                title TEXT,
                media_type TEXT DEFAULT 'video',
                created_at REAL
            )
        """)
        await db.commit()


async def get_user_settings(user_id: int):
    """Retrieve settings for a user."""
    async with _connect_db() as db:
        async with db.execute(
            "SELECT custom_thumb, custom_caption, auto_extract_zip, auto_delete_link FROM user_settings WHERE user_id = ?",
            (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {
                    "custom_thumb": row[0],
                    "custom_caption": row[1],
                    "auto_extract_zip": bool(row[2]),
                    "auto_delete_link": bool(row[3]) if len(row) > 3 and row[3] is not None else True
                }
            return {
                "custom_thumb": None,
                "custom_caption": None,
                "auto_extract_zip": True,
                "auto_delete_link": True
            }


async def set_user_auto_delete_link(user_id: int, enabled: bool):
    """Update or toggle user auto-delete link setting."""
    async with _connect_db() as db:
        await db.execute("""
            INSERT INTO user_settings (user_id, auto_delete_link)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET auto_delete_link = excluded.auto_delete_link
        """, (user_id, 1 if enabled else 0))
        await db.commit()


async def set_user_thumb(user_id: int, thumb_path: str):
    """Update or insert user custom thumbnail path."""
    async with _connect_db() as db:
        await db.execute("""
            INSERT INTO user_settings (user_id, custom_thumb)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET custom_thumb = excluded.custom_thumb
        """, (user_id, thumb_path))
        await db.commit()


async def clear_user_thumb(user_id: int):
    """Clear custom thumbnail for user."""
    async with _connect_db() as db:
        await db.execute(
            "UPDATE user_settings SET custom_thumb = NULL WHERE user_id = ?",
            (user_id,)
        )
        await db.commit()


async def set_user_caption(user_id: int, caption_template: str):
    """Set custom caption template for user."""
    async with _connect_db() as db:
        await db.execute("""
            INSERT INTO user_settings (user_id, custom_caption)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET custom_caption = excluded.custom_caption
        """, (user_id, caption_template))
        await db.commit()


async def get_dump_channel() -> int | str | None:
    """Retrieves dump channel ID from database, falling back to DUMP_CHANNEL_ID config."""
    try:
        async with _connect_db() as db:
            async with db.execute("SELECT value FROM bot_settings WHERE key = 'dump_channel_id'") as cursor:
                row = await cursor.fetchone()
                if row:
                    val = str(row[0]).strip() if row[0] is not None else ""
                    if val.lower() in ("", "0", "none", "disabled", "false"):
                        return None
                    try:
                        return int(val)
                    except ValueError:
                        return val
    except Exception:
        pass
    return DUMP_CHANNEL_ID


async def set_user_auto_extract_zip(user_id: int, enabled: bool):
    """Update or toggle user auto-extract archive setting."""
    async with _connect_db() as db:
        await db.execute("""
            INSERT INTO user_settings (user_id, auto_extract_zip)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET auto_extract_zip = excluded.auto_extract_zip
        """, (user_id, 1 if enabled else 0))
        await db.commit()


async def get_cached_media(canonical_key: str, max_age_seconds: float = 7 * 86400) -> dict | None:
    """Returns cached Telegram file_id entry for a previously delivered URL if fresh."""
    if not canonical_key:
        return None
    async with _connect_db() as db:
        async with db.execute(
            "SELECT file_id, title, media_type, created_at FROM url_cache WHERE canonical_key = ?",
            (canonical_key,),
        ) as cursor:
            row = await cursor.fetchone()
            if not row or not row[0]:
                return None
            if max_age_seconds > 0 and (time.time() - float(row[3] or 0.0)) > max_age_seconds:
                return None
            return {
                "file_id": row[0],
                "title": row[1] or "",
                "media_type": row[2] or "video",
                "created_at": row[3] or 0.0,
            }


async def save_cached_media(canonical_key: str, file_id: str, title: str = "", media_type: str = "video"):
    """Stores a delivered Telegram file_id keyed by canonical URL for instant dedup relay."""
    if not canonical_key or not file_id:
        return
    async with _connect_db() as db:
        await db.execute("""
            INSERT INTO url_cache (canonical_key, file_id, title, media_type, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(canonical_key) DO UPDATE SET
                file_id = excluded.file_id,
                title = excluded.title,
                media_type = excluded.media_type,
                created_at = excluded.created_at
        """, (canonical_key, file_id, title, media_type, time.time()))
        await db.commit()


async def delete_cached_media(canonical_key: str):
    """Deletes a stale cached URL entry (e.g. if Telegram rejects an expired file_id)."""
    if not canonical_key:
        return
    async with _connect_db() as db:
        await db.execute("DELETE FROM url_cache WHERE canonical_key = ?", (canonical_key,))
        await db.commit()


async def clear_url_cache():
    """Clears all cached URL -> file_id mappings."""
    async with _connect_db() as db:
        await db.execute("DELETE FROM url_cache")
        await db.commit()


async def set_dump_channel(channel_id: int | str | None):
    """Updates or clears the dump channel ID in the database."""
    async with _connect_db() as db:
        if channel_id is None:
            await db.execute("""
                INSERT INTO bot_settings (key, value)
                VALUES ('dump_channel_id', 'disabled')
                ON CONFLICT(key) DO UPDATE SET value = 'disabled'
            """)
        else:
            await db.execute("""
                INSERT INTO bot_settings (key, value)
                VALUES ('dump_channel_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """, (str(channel_id).strip(),))
        await db.commit()
