import hashlib
import aiosqlite
from pathlib import Path
from typing import Any


def hash_sender(user_id: int) -> str:
    """Yuboruvchining shaxsini oshkor qilmaslik uchun qisqa anonim kod (masalan: #A94F2A) yasaydi."""
    return hashlib.sha256(f"tafakkur_salt_{user_id}".encode("utf-8")).hexdigest()[:6].upper()


class AnonDatabase:
    def __init__(self, db_path: Path):
        self.db_path = db_path

    async def init(self, seed_owner_ids: list[int] | None = None, seed_usernames: list[str] | None = None) -> None:
        async with aiosqlite.connect(self.db_path) as db:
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

                CREATE TABLE IF NOT EXISTS allowed_owner_usernames (
                    username_lower TEXT PRIMARY KEY,
                    display_username TEXT NOT NULL,
                    added_at TEXT NOT NULL DEFAULT (datetime('now'))
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_id INTEGER NOT NULL,
                    sender_tag TEXT NOT NULL,
                    source_label TEXT NOT NULL DEFAULT 'Bot lichkasi',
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

                CREATE TABLE IF NOT EXISTS group_modes (
                    chat_id INTEGER PRIMARY KEY,
                    mode TEXT NOT NULL DEFAULT 'silent'
                );

                CREATE TABLE IF NOT EXISTS last_prompts (
                    chat_id INTEGER PRIMARY KEY,
                    message_id INTEGER NOT NULL
                );
                """
            )
            # Eski bazada source_label ustuni bo'lmasa qo'shamiz
            cur = await db.execute("PRAGMA table_info(messages)")
            cols = {row[1] for row in await cur.fetchall()}
            if "source_label" not in cols:
                await db.execute(
                    "ALTER TABLE messages ADD COLUMN source_label TEXT NOT NULL DEFAULT 'Bot lichkasi'"
                )

            cur_gm = await db.execute("PRAGMA table_info(group_modes)")
            gm_cols = {row[1] for row in await cur_gm.fetchall()}
            if "mode" not in gm_cols:
                await db.execute(
                    "ALTER TABLE group_modes ADD COLUMN mode TEXT NOT NULL DEFAULT 'silent'"
                )

            for uid in seed_owner_ids or []:
                if uid > 0:
                    await db.execute(
                        "INSERT OR IGNORE INTO owners (user_id) VALUES (?)",
                        (uid,),
                    )
            for uname in seed_usernames or []:
                clean = uname.strip().lstrip("@")
                if clean:
                    await db.execute(
                        "INSERT OR REPLACE INTO allowed_owner_usernames (username_lower, display_username) VALUES (?, ?)",
                        (clean.lower(), clean),
                    )
            await db.commit()

    async def get_setting(self, key: str, default: str = "") -> str:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
            row = await cur.fetchone()
            return row[0] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
            await db.commit()

    async def register_owner(self, user_id: int, username: str = "", full_name: str = "") -> None:
        clean_u = username.strip().lstrip("@")
        async with aiosqlite.connect(self.db_path) as db:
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
            if clean_u:
                await db.execute(
                    "INSERT OR REPLACE INTO allowed_owner_usernames (username_lower, display_username) VALUES (?, ?)",
                    (clean_u.lower(), clean_u),
                )
            await db.commit()

    async def add_allowed_owner_username(self, username: str) -> None:
        clean = username.strip().lstrip("@")
        if not clean:
            return
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO allowed_owner_usernames (username_lower, display_username) VALUES (?, ?)",
                (clean.lower(), clean),
            )
            await db.commit()

    async def is_allowed_username(self, username: str) -> bool:
        clean = username.strip().lstrip("@").lower()
        if not clean:
            return False
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT 1 FROM allowed_owner_usernames WHERE username_lower = ? LIMIT 1",
                (clean,),
            )
            return (await cur.fetchone()) is not None

    async def is_owner_id(self, user_id: int) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT 1 FROM owners WHERE user_id = ? LIMIT 1",
                (user_id,),
            )
            return (await cur.fetchone()) is not None

    async def get_all_owner_ids(self) -> list[int]:
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute("SELECT user_id FROM owners WHERE user_id > 0 ORDER BY added_at ASC")
            return [int(r[0]) for r in await cur.fetchall()]

    async def get_owners_summary(self) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT user_id, username, full_name FROM owners ORDER BY added_at ASC")
            connected = [dict(r) for r in await cur.fetchall()]
            known_unames = {r["username"].lower() for r in connected if r["username"]}
            cur2 = await db.execute("SELECT display_username FROM allowed_owner_usernames")
            for (disp,) in await cur2.fetchall():
                if disp.lower() not in known_unames:
                    connected.append({"user_id": 0, "username": disp, "full_name": "(Hali /start bosmagan)"})
            return connected

    async def mark_delivered(self, msg_id: int, owner_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO message_deliveries (msg_id, owner_id) VALUES (?, ?)",
                (msg_id, owner_id),
            )
            await db.commit()

    async def get_undelivered_messages_for_owner(self, owner_id: int, limit: int = 50) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.db_path) as db:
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
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO last_prompts (chat_id, message_id) VALUES (?, ?)",
                (chat_id, message_id),
            )
            await db.commit()

    async def pop_last_prompt(self, chat_id: int) -> int | None:
        async with aiosqlite.connect(self.db_path) as db:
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
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT 1 FROM blocked_senders WHERE sender_tag = ? LIMIT 1",
                (sender_tag,),
            )
            return (await cur.fetchone()) is not None

    async def toggle_block_tag(self, sender_tag: str) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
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
        source_label: str = "Bot lichkasi",
        media_type: str = "text",
        media_file_id: str = "",
    ) -> tuple[int, str]:
        tag = hash_sender(sender_id)
        preview = (secret_text or f"[{media_type}]")[:180]
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO messages (sender_id, sender_tag, source_label, text_preview, secret_text, media_type, media_file_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sender_id, tag, source_label, preview, secret_text, media_type, media_file_id),
            )
            msg_id = int(cur.lastrowid)
            await db.commit()
            return msg_id, tag

    async def get_anon_message(self, msg_id: int) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT * FROM messages WHERE id = ?", (msg_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def mark_published(self, msg_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE messages SET published = 1 WHERE id = ?", (msg_id,))
            await db.commit()

    async def get_group_mode(self, chat_id: int) -> str:
        """
        'silent'  -> Guruhga yozilgan xabar darhol o'chiriladi, guruhda HECH NARSA ko'rinmaydi, srazu egalarga tushadi!
        'whisper' -> Guruhdan o'chirilib, faqat egalar ocha oladigan qulflangan tugma qoladi.
        'command' -> Faqat /anon bilan yozilgan xabarlar yashiriladi.
        """
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "SELECT mode FROM group_modes WHERE chat_id = ?", (chat_id,)
            )
            row = await cur.fetchone()
            return str(row[0]) if row and row[0] else "silent"

    async def set_group_mode(self, chat_id: int, mode: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO group_modes (chat_id, mode) VALUES (?, ?)",
                (chat_id, mode),
            )
            await db.commit()

    async def get_stats(self) -> dict[str, int]:
        async with aiosqlite.connect(self.db_path) as db:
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
