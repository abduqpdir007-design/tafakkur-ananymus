import hashlib
import aiosqlite
from pathlib import Path
from typing import Any


def hash_sender(user_id: int) -> str:
    """Yuboruvchining shaxsini oshkor qilmaslik uchun qisqa anonim kod yasaydi."""
    return hashlib.sha256(f"tafakkur_salt_{user_id}".encode("utf-8")).hexdigest()[:6].upper()


class AnonDatabase:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.db_path, timeout=20.0)

    async def init(self, seed_owner_ids: list[int] | None = None, seed_usernames: list[str] | None = None) -> None:
        allowed_ids = [uid for uid in (seed_owner_ids or []) if uid > 0]
        allowed_unames = [u.strip().lstrip("@").lower() for u in (seed_usernames or []) if u.strip()]

        async with self._connect() as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA synchronous=NORMAL;")
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS owners (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL DEFAULT '',
                    full_name TEXT NOT NULL DEFAULT '',
                    added_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_id INTEGER NOT NULL,
                    sender_tag TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    sender_username TEXT NOT NULL DEFAULT '',
                    source_label TEXT NOT NULL DEFAULT 'Bot',
                    text_preview TEXT NOT NULL DEFAULT '',
                    secret_text TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT 'text',
                    media_file_id TEXT NOT NULL DEFAULT '',
                    published INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS message_deliveries (
                    msg_id INTEGER NOT NULL,
                    owner_id INTEGER NOT NULL,
                    delivered_at TEXT NOT NULL DEFAULT (datetime('now')),
                    PRIMARY KEY (msg_id, owner_id)
                );

                CREATE TABLE IF NOT EXISTS blocked_senders (
                    sender_tag TEXT PRIMARY KEY,
                    blocked_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS last_prompts (
                    chat_id INTEGER PRIMARY KEY,
                    message_id INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS anchor_messages (
                    chat_id INTEGER PRIMARY KEY,
                    message_id INTEGER NOT NULL
                );
                """
            )
            cur = await db.execute("PRAGMA table_info(messages)")
            cols = {row[1] for row in await cur.fetchall()}
            if "source_label" not in cols:
                await db.execute(
                    "ALTER TABLE messages ADD COLUMN source_label TEXT NOT NULL DEFAULT 'Bot'"
                )
            if "sender_name" not in cols:
                await db.execute(
                    "ALTER TABLE messages ADD COLUMN sender_name TEXT NOT NULL DEFAULT ''"
                )
            if "sender_username" not in cols:
                await db.execute(
                    "ALTER TABLE messages ADD COLUMN sender_username TEXT NOT NULL DEFAULT ''"
                )

            # Qat'iy himoya: faqat ruxsat berilgan 2 ta egadan boshqa hech kim owners jadvalida qolmaydi
            cur_o = await db.execute("SELECT user_id, username FROM owners")
            for uid, uname in await cur_o.fetchall():
                u_low = (uname or "").strip().lstrip("@").lower()
                if uid not in allowed_ids and (not u_low or u_low not in allowed_unames):
                    await db.execute("DELETE FROM owners WHERE user_id = ?", (uid,))

            for uid in allowed_ids:
                await db.execute(
                    "INSERT OR IGNORE INTO owners (user_id) VALUES (?)",
                    (uid,),
                )
            await db.commit()

    async def get_setting(self, key: str, default: str = "") -> str:
        async with self._connect() as db:
            cur = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = await cur.fetchone()
            return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
            await db.commit()

    async def get_anchor_message_id(self, chat_id: int) -> int | None:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT message_id FROM anchor_messages WHERE chat_id = ?",
                (chat_id,),
            )
            row = await cur.fetchone()
            return int(row[0]) if row else None

    async def set_anchor_message_id(self, chat_id: int, message_id: int) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT OR REPLACE INTO anchor_messages (chat_id, message_id) VALUES (?, ?)",
                (chat_id, message_id),
            )
            await db.commit()

    async def get_all_anchored_chats(self) -> set[int]:
        async with self._connect() as db:
            cur = await db.execute("SELECT chat_id FROM anchor_messages")
            return {int(r[0]) for r in await cur.fetchall()}

    async def register_owner(self, user_id: int, username: str = "", full_name: str = "") -> None:
        clean_u = username.strip().lstrip("@")
        async with self._connect() as db:
            await db.execute(
                """
                INSERT INTO owners (user_id, username, full_name)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = CASE WHEN excluded.username != '' THEN excluded.username ELSE owners.username END,
                    full_name = CASE WHEN excluded.full_name != '' THEN excluded.full_name ELSE owners.full_name END
                """,
                (user_id, clean_u, full_name.strip()),
            )
            await db.commit()

    async def is_owner_id(self, user_id: int) -> bool:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT 1 FROM owners WHERE user_id = ? LIMIT 1",
                (user_id,),
            )
            return (await cur.fetchone()) is not None

    async def get_all_owner_ids(self) -> list[int]:
        async with self._connect() as db:
            cur = await db.execute("SELECT user_id FROM owners WHERE user_id > 0 ORDER BY added_at ASC")
            return [int(r[0]) for r in await cur.fetchall()]

    async def get_owners_summary(self, config_usernames: list[str]) -> list[dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT user_id, username, full_name FROM owners ORDER BY added_at ASC")
            connected = [dict(r) for r in await cur.fetchall()]
            known_unames = {r["username"].lower() for r in connected if r["username"]}
            for disp in config_usernames:
                if disp.lower() not in known_unames:
                    connected.append({"user_id": 0, "username": disp, "full_name": ""})
            return connected

    async def mark_delivered(self, msg_id: int, owner_id: int) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO message_deliveries (msg_id, owner_id) VALUES (?, ?)",
                (msg_id, owner_id),
            )
            await db.commit()

    async def get_undelivered_messages_for_owner(self, owner_id: int, limit: int = 100) -> list[dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                """
                SELECT m.* FROM messages m
                LEFT JOIN message_deliveries d
                    ON d.msg_id = m.id AND d.owner_id = ?
                WHERE d.msg_id IS NULL AND m.sender_id != ?
                ORDER BY m.id ASC
                LIMIT ?
                """,
                (owner_id, owner_id, limit),
            )
            return [dict(r) for r in await cur.fetchall()]

    async def save_last_prompt(self, chat_id: int, message_id: int) -> None:
        async with self._connect() as db:
            await db.execute(
                "INSERT OR REPLACE INTO last_prompts (chat_id, message_id) VALUES (?, ?)",
                (chat_id, message_id),
            )
            await db.commit()

    async def pop_last_prompt(self, chat_id: int) -> int | None:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT message_id FROM last_prompts WHERE chat_id = ?",
                (chat_id,),
            )
            row = await cur.fetchone()
            if row:
                await db.execute("DELETE FROM last_prompts WHERE chat_id = ?", (chat_id,))
                await db.commit()
                return int(row[0])
            return None

    async def is_tag_blocked(self, sender_tag: str) -> bool:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT 1 FROM blocked_senders WHERE sender_tag = ? LIMIT 1",
                (sender_tag,),
            )
            return (await cur.fetchone()) is not None

    async def toggle_block_tag(self, sender_tag: str) -> bool:
        async with self._connect() as db:
            cur = await db.execute(
                "SELECT 1 FROM blocked_senders WHERE sender_tag = ?", (sender_tag,)
            )
            if await cur.fetchone():
                await db.execute(
                    "DELETE FROM blocked_senders WHERE sender_tag = ?", (sender_tag,)
                )
                await db.commit()
                return False
            await db.execute(
                "INSERT INTO blocked_senders (sender_tag) VALUES (?)", (sender_tag,)
            )
            await db.commit()
            return True

    async def save_anon_message(
        self,
        sender_id: int,
        secret_text: str,
        sender_name: str = "",
        sender_username: str = "",
        source_label: str = "Bot",
        media_type: str = "text",
        media_file_id: str = "",
    ) -> tuple[int, str]:
        tag = hash_sender(sender_id)
        preview = (secret_text or f"[{media_type}]")[:180]
        async with self._connect() as db:
            cur = await db.execute(
                """
                INSERT INTO messages (sender_id, sender_tag, sender_name, sender_username, source_label, text_preview, secret_text, media_type, media_file_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sender_id,
                    tag,
                    sender_name.strip(),
                    sender_username.strip().lstrip("@"),
                    source_label,
                    preview,
                    secret_text,
                    media_type,
                    media_file_id,
                ),
            )
            msg_id = int(cur.lastrowid)
            await db.commit()
            return msg_id, tag

    async def get_anon_message(self, msg_id: int) -> dict[str, Any] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM messages WHERE id = ?", (msg_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def mark_published(self, msg_id: int) -> None:
        async with self._connect() as db:
            await db.execute("UPDATE messages SET published = 1 WHERE id = ?", (msg_id,))
            await db.commit()

    async def get_stats(self) -> dict[str, int]:
        async with self._connect() as db:
            total = (await (await db.execute("SELECT COUNT(*) FROM messages")).fetchone())[0]
            pub = (
                await (
                    await db.execute("SELECT COUNT(*) FROM messages WHERE published = 1")
                ).fetchone()
            )[0]
            senders = (
                await (
                    await db.execute("SELECT COUNT(DISTINCT sender_tag) FROM messages")
                ).fetchone()
            )[0]
            return {"total": total, "published": pub, "senders": senders}
