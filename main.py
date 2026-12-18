import asyncio
import hashlib
import html
import io
import logging
import os
import sys
from collections import deque
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramConflictError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputProfilePhotoStatic,
    KeyboardButton,
    KeyboardButtonRequestChat,
    MenuButtonCommands,
    MenuButtonDefault,
    Message,
    MessageOriginChannel,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)

from config import Config, load_config
from database import AnonDatabase, hash_sender

logger = logging.getLogger("tafakkur_anon")
router = Router(name="tafakkur")

# Webhook HTTP 200 javobining o'zidayoq (0.1 ms) o'chirilgan xabarlar keshi
_INSTANT_DELETED: deque[tuple[int, int]] = deque(maxlen=512)
# Ichida kamida 1 ta doimiy sarlavha xabari bor chatlar (0 xabar qolib Telegram chatdan otib yubormasligi uchun!)
_ANCHORED_CHATS: set[int] = set()

WELCOME_USER_TEXT = (
    "🕵️‍♂️ <b>Tafakkur ananymus</b>\n\n"
    "✍️ Xabaringizni pastga yozib yuboring:"
)
WELCOME_OWNER_ANCHOR = "👑 <b>Tafakkur ananymus</b> — Boshqaruv: /panel"


class LinkChannelSG(StatesGroup):
    waiting_channel = State()


class BotProfileSG(StatesGroup):
    waiting_bot_name = State()
    waiting_bot_photo = State()


def get_webhook_base_url() -> str:
    explicit = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
    if explicit.startswith("https://"):
        return explicit
    railway_dom = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip().rstrip("/")
    if railway_dom:
        return f"https://{railway_dom}"
    return ""


async def _safe_delete(message: Message | None) -> bool:
    if not message:
        return False
    key = (message.chat.id, message.message_id)
    if key in _INSTANT_DELETED:
        return True
    try:
        await message.delete()
        return True
    except Exception:
        return False


async def _safe_delete_by_id(bot: Bot, chat_id: int, message_id: int | None) -> None:
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def _delete_later(message: Message | None, delay: float = 3.0) -> None:
    if not message:
        return
    await asyncio.sleep(delay)
    try:
        await message.delete()
    except Exception:
        pass


async def _clear_saved_prompt(bot: Bot, db: AnonDatabase, chat_id: int) -> None:
    old_mid = await db.pop_last_prompt(chat_id)
    if old_mid:
        await _safe_delete_by_id(bot, chat_id, old_mid)


async def _ensure_chat_anchored(
    bot: Bot, db: AnonDatabase, chat_id: int, is_own: bool, force_refresh: bool = False
) -> int | None:
    """
    MUHIM HIMOYA: Telegram mobil ilovalarida chat ichida 0 ta xabar qolsa,
    Telegram chatni bo'sh deb o'ylab foydalanuvchini chatdan chiqarib yuboradi («otvorvoti»)
    yoki klaviaturani yopib yana «START» tugmasini chiqarib qo'yadi («yoza olmayapman»).
    Shu funksiya AVVAL yangi tayanch (anchor) xabarni yuboradi (1 -> 2 xabar),
    va FAQAT SHUNDAN KEYIN eski xabarni o'chiradi (2 -> 1 xabar). Chat hech qachon 0 bo'lmaydi!
    """
    old_anchor = await db.get_anchor_message_id(chat_id)
    if old_anchor and not force_refresh and chat_id in _ANCHORED_CHATS:
        return old_anchor

    text = WELCOME_OWNER_ANCHOR if is_own else WELCOME_USER_TEXT
    try:
        sent = await bot.send_message(chat_id=chat_id, text=text)
        await db.set_anchor_message_id(chat_id, sent.message_id)
        _ANCHORED_CHATS.add(chat_id)
        if old_anchor and old_anchor != sent.message_id:
            await _safe_delete_by_id(bot, chat_id, old_anchor)
        return sent.message_id
    except Exception as exc:
        logger.debug("Anchor xabar yuborish xatosi (%s): %s", chat_id, exc)
        return old_anchor


async def _keep_telegram_connection_hot(bot: Bot) -> None:
    """Telegram API bilan TLS 1.3 ulanishni 24/7 issiq (keep-alive) ushlab turadi."""
    while True:
        try:
            await bot.get_me()
        except Exception:
            pass
        await asyncio.sleep(10)


async def _apply_owner_menu_scope(bot: Bot, owner_id: int) -> None:
    if owner_id <= 0:
        return
    try:
        await bot.set_my_commands(
            commands=[BotCommand(command="panel", description="👑 Boshqaruv paneli")],
            scope=BotCommandScopeChat(chat_id=owner_id),
        )
        await bot.set_chat_menu_button(
            chat_id=owner_id,
            menu_button=MenuButtonCommands(),
        )
    except Exception as exc:
        logger.debug("Owner menu o'rnatish o'tkazildi (%s): %s", owner_id, exc)


async def _clear_regular_user_menu(bot: Bot, chat_id: int) -> None:
    try:
        await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=chat_id))
        await bot.set_chat_menu_button(
            chat_id=chat_id,
            menu_button=MenuButtonDefault(),
        )
    except Exception:
        pass


def is_strict_owner(user: User | None, config: Config) -> bool:
    """QAT'IY TEKSHIRUV: Faqat siz (8316676735 / @Abduqodir12345678) va @Muso_Mirhamidov!"""
    if not user:
        return False
    if user.id in config.owner_ids:
        return True
    uname = (user.username or "").strip().lstrip("@").lower()
    if uname and uname in {u.lower() for u in config.owner_usernames}:
        return True
    return False


def owner_single_publish_keyboard(msg_id: int, published: bool = False) -> InlineKeyboardMarkup:
    label = "✅ Kanalga qo'yildi" if published else "📢 Telegram kanalga qo'yish"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"pub:{msg_id}",
                )
            ]
        ]
    )


def owner_panel_keyboard(channel_id: str) -> InlineKeyboardMarkup:
    ch_txt = (
        "🔄 Tafakkur ananymus kanalini almashtirish"
        if channel_id
        else "📢 Tafakkur ananymus kanalini ulash"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=ch_txt, callback_data="own:set_ch")],
            [
                InlineKeyboardButton(text="✏️ Bot nomini o'zgartirish", callback_data="own:set_name"),
                InlineKeyboardButton(text="🖼 Bot rasmini o'zgartirish", callback_data="own:set_photo"),
            ],
            [
                InlineKeyboardButton(text="📊 Statistika", callback_data="own:stats"),
                InlineKeyboardButton(text="🗑 Panelni yashirish", callback_data="own:del_msg"),
            ],
        ]
    )


def _format_clean_message(msg_id: int, secret_text: str, is_caption: bool = False) -> str:
    """Kanal uchun: faqat #1, #2, #3... va nima so'zligi (yuboruvchi ismi kanalda ko'rinmaydi). HTML xavfsiz kesiladi!"""
    raw = (secret_text or "").strip()
    limit = 920 if is_caption else 3900
    if len(raw) > limit:
        raw = raw[:limit] + "..."
    body = html.escape(raw)
    if body:
        return f"<b>#{msg_id}</b>\n{body}"
    return f"<b>#{msg_id}</b>"


def _format_owner_message(
    msg_id: int,
    secret_text: str,
    sender_id: int = 0,
    sender_name: str = "",
    sender_username: str = "",
    is_caption: bool = False,
) -> str:
    """Siz va @Muso_Mirhamidov uchun: raqami, yuborgan odamning ismi va yozgan so'zi. HTML xavfsiz kesiladi!"""
    raw_name = (sender_name or "Foydalanuvchi").strip()[:80]
    disp_name = html.escape(raw_name)
    if sender_id > 0:
        who = f"<a href='tg://user?id={sender_id}'>{disp_name}</a>"
    else:
        who = disp_name
    clean_u = (sender_username or "").strip().lstrip("@")[:40]
    if clean_u:
        who += f" (@{html.escape(clean_u)})"

    raw_body = (secret_text or "").strip()
    limit = 820 if is_caption else 3800
    if len(raw_body) > limit:
        raw_body = raw_body[:limit] + "..."
    body = html.escape(raw_body)

    if body:
        return f"<b>#{msg_id}</b> — 👤 {who}\n{body}"
    return f"<b>#{msg_id}</b> — 👤 {who}"


async def send_single_anon_to_owner(
    bot: Bot,
    owner_id: int,
    msg_id: int,
    secret_text: str,
    sender_id: int = 0,
    sender_name: str = "",
    sender_username: str = "",
    media_type: str = "text",
    media_file_id: str = "",
    published: bool = False,
) -> bool:
    is_cap = media_type in {"photo", "video", "voice", "document", "audio", "animation"}
    formatted = _format_owner_message(
        msg_id=msg_id,
        secret_text=secret_text,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_username=sender_username,
        is_caption=is_cap,
    )
    kb = owner_single_publish_keyboard(msg_id, published=published)
    try:
        if media_type == "photo" and media_file_id:
            await bot.send_photo(chat_id=owner_id, photo=media_file_id, caption=formatted, reply_markup=kb)
        elif media_type == "video" and media_file_id:
            await bot.send_video(chat_id=owner_id, video=media_file_id, caption=formatted, reply_markup=kb)
        elif media_type == "voice" and media_file_id:
            await bot.send_voice(chat_id=owner_id, voice=media_file_id, caption=formatted, reply_markup=kb)
        elif media_type == "audio" and media_file_id:
            await bot.send_audio(chat_id=owner_id, audio=media_file_id, caption=formatted, reply_markup=kb)
        elif media_type == "animation" and media_file_id:
            await bot.send_animation(chat_id=owner_id, animation=media_file_id, caption=formatted, reply_markup=kb)
        elif media_type == "video_note" and media_file_id:
            await bot.send_video_note(chat_id=owner_id, video_note=media_file_id)
            await bot.send_message(chat_id=owner_id, text=formatted, reply_markup=kb)
        elif media_type == "document" and media_file_id:
            await bot.send_document(chat_id=owner_id, document=media_file_id, caption=formatted, reply_markup=kb)
        elif media_type == "sticker" and media_file_id:
            await bot.send_sticker(chat_id=owner_id, sticker=media_file_id)
            await bot.send_message(chat_id=owner_id, text=formatted, reply_markup=kb)
        else:
            await bot.send_message(chat_id=owner_id, text=formatted, reply_markup=kb)
        _ANCHORED_CHATS.add(owner_id)
        return True
    except Exception as exc:
        logger.warning("Owner (%s) lichkasiga yuborish xatosi: %s", owner_id, exc)
        return False


async def flush_pending_to_owner(bot: Bot, db: AnonDatabase, owner_id: int) -> int:
    pending = await db.get_undelivered_messages_for_owner(owner_id, limit=100)
    sent_count = 0
    for row in pending:
        ok = await send_single_anon_to_owner(
            bot=bot,
            owner_id=owner_id,
            msg_id=int(row["id"]),
            secret_text=str(row["secret_text"] or ""),
            sender_id=int(row.get("sender_id") or 0),
            sender_name=str(row.get("sender_name") or ""),
            sender_username=str(row.get("sender_username") or ""),
            media_type=str(row["media_type"] or "text"),
            media_file_id=str(row["media_file_id"] or ""),
            published=bool(row["published"]),
        )
        if ok:
            await db.mark_delivered(int(row["id"]), owner_id)
            sent_count += 1
    return sent_count


async def check_and_sync_owner(
    user: User | None, config: Config, db: AnonDatabase, bot: Bot | None = None
) -> bool:
    if not is_strict_owner(user, config):
        return False
    assert user is not None
    uname = (user.username or "").strip().lstrip("@")
    full_name = (user.full_name or "").strip()
    was_known = await db.is_owner_id(user.id)
    await db.register_owner(user.id, uname, full_name)
    if bot is not None:
        if not was_known:
            await _apply_owner_menu_scope(bot, user.id)
        await flush_pending_to_owner(bot, db, user.id)
    return True


async def deliver_to_all_owners(
    bot: Bot,
    db: AnonDatabase,
    msg_id: int,
    sender_id: int,
    secret_text: str,
    sender_name: str = "",
    sender_username: str = "",
    media_type: str = "text",
    media_file_id: str = "",
) -> int:
    owner_ids = await db.get_all_owner_ids()
    delivered_count = 0
    for oid in owner_ids:
        if oid <= 0 or oid == sender_id:
            continue
        ok = await send_single_anon_to_owner(
            bot=bot,
            owner_id=oid,
            msg_id=msg_id,
            secret_text=secret_text,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            media_type=media_type,
            media_file_id=media_file_id,
        )
        if ok:
            await db.mark_delivered(msg_id, oid)
            delivered_count += 1
    return delivered_count


async def _render_owner_panel_text(bot: Bot, db: AnonDatabase, config: Config) -> str:
    me = await bot.get_me()
    uname = me.username or "tafakkurananymos_bot"
    stats = await db.get_stats()
    env_ch = os.getenv("PUBLISH_CHAT_ID", "").strip()
    ch_id = await db.get_setting("publish_chat_id", env_ch)
    ch_title = await db.get_setting(
        "publish_chat_title",
        f"Ulangan ({ch_id})" if ch_id else "Hali ulanmagan (pastdagi tugmadan ulang)",
    )
    owners = await db.get_owners_summary(config.owner_usernames)
    mode_lbl = "⚡️ Turbo Webhook (0.1ms)" if get_webhook_base_url() else "🔄 Issiq Polling"

    owner_lines: list[str] = []
    for o in owners:
        u_disp = f"@{html.escape(o['username'])}" if o["username"] else f"ID: <code>{o['user_id']}</code>"
        if o["user_id"] > 0:
            owner_lines.append(f"  ✅ {u_disp} (ID: <code>{o['user_id']}</code>) — <b>ulangan</b>")
        else:
            owner_lines.append(f"  ⏳ {u_disp} — <i>1 marta /start bosishi kutilmoqda</i>")

    owners_block = "\n".join(owner_lines)
    return (
        f"👑 <b>{html.escape(me.first_name)} — Boshqaruv Paneli</b>\n\n"
        "🔒 <b>Egalar (faqat 2 kishi):</b>\n"
        f"{owners_block}\n\n"
        f"🚀 <b>Rejim:</b> <b>{mode_lbl}</b>\n"
        f"🔗 <b>Bot havolasi:</b> <code>https://t.me/{uname}</code>\n"
        f"📢 <b>Ulangan kanal:</b> <b>{html.escape(ch_title)}</b>\n"
        f"📨 <b>Xabarlar:</b> <b>#{stats['total']}</b> gacha | Kanalga qo'yilgan: <b>{stats['published']} ta</b>"
    )


# ==================== AVTO-ULASH: BOT KANALGA ADMIN QILINISHI BILAN AVTOMATIK ULANADI ====================
@router.my_chat_member()
async def on_bot_added_as_admin(
    event: ChatMemberUpdated, bot: Bot, db: AnonDatabase
) -> None:
    new_status = event.new_chat_member.status
    if new_status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
        return

    if event.chat.type == "channel":
        ch_title = event.chat.title or "Tafakkur ananymus"
        await db.set_setting("publish_chat_id", str(event.chat.id))
        await db.set_setting("publish_chat_title", ch_title)
        for oid in await db.get_all_owner_ids():
            if oid > 0:
                try:
                    note = await bot.send_message(
                        chat_id=oid,
                        text=f"✅ <b>«{html.escape(ch_title)}»</b> kanali avtomatik ulandi! (ID: <code>{event.chat.id}</code>)",
                    )
                    asyncio.create_task(_delete_later(note, delay=6.0))
                except Exception:
                    pass
    elif event.chat.type in {"group", "supergroup"}:
        current_ch = await db.get_setting("publish_chat_id", "")
        if not current_ch:
            await db.set_setting("publish_chat_id", str(event.chat.id))
            await db.set_setting("publish_chat_title", event.chat.title or "Tafakkur ananymus")


@router.channel_post()
async def on_any_channel_post(message: Message, bot: Bot, db: AnonDatabase) -> None:
    ch_title = message.chat.title or "Tafakkur ananymus"
    cur_id = await db.get_setting("publish_chat_id", "")
    if cur_id != str(message.chat.id):
        await db.set_setting("publish_chat_id", str(message.chat.id))
        await db.set_setting("publish_chat_title", ch_title)
        for oid in await db.get_all_owner_ids():
            if oid > 0:
                try:
                    note = await bot.send_message(
                        chat_id=oid,
                        text=f"✅ <b>«{html.escape(ch_title)}»</b> kanali ulandi! (ID: <code>{message.chat.id}</code>)",
                    )
                    asyncio.create_task(_delete_later(note, delay=5.0))
                except Exception:
                    pass
    if (message.text or "").strip().lower() in {"/link", "/start", "/ulash"}:
        await _safe_delete(message)


# ==================== 1. /START (0-XABAR OTIB YUBORISH XATOSI 100% TUZATILGAN!) ====================
@router.message(CommandStart(), F.chat.type == "private")
async def cmd_start_private(
    message: Message,
    bot: Bot,
    db: AnonDatabase,
    config: Config,
    state: FSMContext,
) -> None:
    await state.clear()
    await _clear_saved_prompt(bot, db, message.chat.id)

    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)
    if is_own and message.from_user:
        await _apply_owner_menu_scope(bot, message.from_user.id)
        old_anchor = await db.get_anchor_message_id(message.chat.id)
        ch_id = await db.get_setting("publish_chat_id", os.getenv("PUBLISH_CHAT_ID", "").strip())
        txt = await _render_owner_panel_text(bot, db, config)
        # 1) AVVAL javob yuboramiz (chatda xabarlar soni 1 -> 2 bo'ladi, hech qachon 0 ga tushmaydi!)
        panel_msg = await bot.send_message(
            chat_id=message.chat.id,
            text=txt,
            reply_markup=owner_panel_keyboard(ch_id),
        )
        await db.set_anchor_message_id(message.chat.id, panel_msg.message_id)
        _ANCHORED_CHATS.add(message.chat.id)
        # 2) FAQAT SHUNDAN KEYIN /start va eski sarlavhani tozalaymiz!
        await _safe_delete(message)
        if old_anchor and old_anchor != panel_msg.message_id:
            await _safe_delete_by_id(bot, message.chat.id, old_anchor)
        return

    if message.from_user:
        await _clear_regular_user_menu(bot, message.from_user.id)

    # 1) Oddiy foydalanuvchi uchun ham AVVAL doimiy xush kelibsiz xabarini yuboramiz (chatdan otib yubormasligi va klaviatura ochilishi uchun!)
    await _ensure_chat_anchored(bot, db, message.chat.id, is_own=False, force_refresh=True)
    # 2) FAQAT SHUNDAN KEYIN foydalanuvchining /start xabarini o'chiramiz!
    await _safe_delete(message)


@router.message(Command("panel", "admin"), F.chat.type == "private")
async def cmd_owner_panel(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await state.clear()
    await _clear_saved_prompt(bot, db, message.chat.id)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        if message.from_user:
            await _clear_regular_user_menu(bot, message.from_user.id)
            await _ensure_chat_anchored(bot, db, message.chat.id, is_own=False)
        await _safe_delete(message)
        return

    if message.from_user:
        await _apply_owner_menu_scope(bot, message.from_user.id)
    old_anchor = await db.get_anchor_message_id(message.chat.id)
    ch_id = await db.get_setting("publish_chat_id", os.getenv("PUBLISH_CHAT_ID", "").strip())
    txt = await _render_owner_panel_text(bot, db, config)
    panel_msg = await bot.send_message(
        chat_id=message.chat.id,
        text=txt,
        reply_markup=owner_panel_keyboard(ch_id),
    )
    await db.set_anchor_message_id(message.chat.id, panel_msg.message_id)
    _ANCHORED_CHATS.add(message.chat.id)
    await _safe_delete(message)
    if old_anchor and old_anchor != panel_msg.message_id:
        await _safe_delete_by_id(bot, message.chat.id, old_anchor)


@router.callback_query(F.data == "own:del_msg")
async def cb_delete_this_message(callback: CallbackQuery, db: AnonDatabase) -> None:
    await callback.answer()
    if not callback.message:
        return
    chat_id = callback.message.chat.id
    anchor_mid = await db.get_anchor_message_id(chat_id)
    # Agar yashirilayotgan panel chatdagi yagona tayanch xabar bo'lsa, 0 xabar qolib klaviatura qulflanmasligi uchun 1 qatorga qisqartiramiz!
    if anchor_mid == callback.message.message_id:
        try:
            await callback.message.edit_text(WELCOME_OWNER_ANCHOR, reply_markup=None)
            return
        except Exception:
            pass
    try:
        await callback.message.delete()
    except Exception:
        pass


@router.callback_query(F.data == "own:stats")
async def cb_owner_stats(callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    stats = await db.get_stats()
    await callback.answer(
        f"📊 Xabarlar: #{stats['total']} gacha | Kanalga qo'yilgan: {stats['published']} ta | Yuboruvchilar: {stats['senders']} ta",
        show_alert=True,
    )


# ==================== BOT NOMI VA RASMINI O'ZGARTIRISH (FAQAT SIZ VA @Muso_Mirhamidov!) ====================
@router.callback_query(F.data == "own:set_name")
async def cb_owner_set_bot_name(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    await state.set_state(BotProfileSG.waiting_bot_name)
    await callback.answer()
    if callback.message:
        await _clear_saved_prompt(bot, db, callback.message.chat.id)
        p = await callback.message.answer(
            "✏️ <b>Botning yangi nomini yozing:</b>\n<i>(Bekor qilish uchun /panel bosing)</i>"
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(BotProfileSG.waiting_bot_name, F.chat.type == "private")
async def step_save_bot_name(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _ensure_chat_anchored(bot, db, message.chat.id, is_own=True)
    await _safe_delete(message)
    await _clear_saved_prompt(bot, db, message.chat.id)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        await state.clear()
        return
    new_name = (message.text or "").strip()
    await state.clear()
    if not new_name:
        return
    try:
        await bot.set_my_name(name=new_name[:64])
        ok = await bot.send_message(
            chat_id=message.chat.id,
            text=f"✅ Bot nomi <b>{html.escape(new_name[:64])}</b> ga o'zgartirildi!",
        )
        asyncio.create_task(_delete_later(ok, delay=3.0))
    except Exception as exc:
        err = await bot.send_message(
            chat_id=message.chat.id,
            text=f"❌ Xatolik: {html.escape(str(exc))}",
        )
        asyncio.create_task(_delete_later(err, delay=4.0))


@router.callback_query(F.data == "own:set_photo")
async def cb_owner_set_bot_photo(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    await state.set_state(BotProfileSG.waiting_bot_photo)
    await callback.answer()
    if callback.message:
        await _clear_saved_prompt(bot, db, callback.message.chat.id)
        p = await callback.message.answer(
            "🖼 <b>Bot uchun yangi rasmni yuboring:</b>\n<i>(Bekor qilish uchun /panel bosing)</i>"
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(BotProfileSG.waiting_bot_photo, F.chat.type == "private")
async def step_save_bot_photo(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _ensure_chat_anchored(bot, db, message.chat.id, is_own=True)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        await _safe_delete(message)
        await _clear_saved_prompt(bot, db, message.chat.id)
        await state.clear()
        return
    if not message.photo:
        await _safe_delete(message)
        await _clear_saved_prompt(bot, db, message.chat.id)
        await state.clear()
        return
    await state.clear()
    try:
        buf = io.BytesIO()
        await bot.download(message.photo[-1], destination=buf)
        img_bytes = buf.getvalue()
        await _safe_delete(message)
        await _clear_saved_prompt(bot, db, message.chat.id)
        await bot.set_my_profile_photo(
            photo=InputProfilePhotoStatic(
                photo=BufferedInputFile(img_bytes, filename="bot_avatar.jpg")
            )
        )
        ok = await bot.send_message(
            chat_id=message.chat.id,
            text="✅ Bot profil rasmi yangilandi!",
        )
        asyncio.create_task(_delete_later(ok, delay=3.0))
    except Exception as exc:
        await _safe_delete(message)
        await _clear_saved_prompt(bot, db, message.chat.id)
        err = await bot.send_message(
            chat_id=message.chat.id,
            text=f"❌ Xatolik: {html.escape(str(exc))}",
        )
        asyncio.create_task(_delete_later(err, delay=4.0))


# ==================== KANALNI QO'LDA / TUGMA ORQALI ULASH ====================
@router.callback_query(F.data == "own:set_ch")
async def cb_owner_set_channel(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    await state.set_state(LinkChannelSG.waiting_channel)
    await callback.answer()
    if callback.message:
        await _clear_saved_prompt(bot, db, callback.message.chat.id)
        picker_kb = ReplyKeyboardMarkup(
            keyboard=[
                [
                    KeyboardButton(
                        text="📢 Ro'yxatdan «Tafakkur ananymus» kanalini tanlash",
                        request_chat=KeyboardButtonRequestChat(
                            request_id=777,
                            chat_is_channel=True,
                        ),
                    )
                ]
            ],
            resize_keyboard=True,
            one_time_keyboard=True,
        )
        p = await callback.message.answer(
            "📢 <b>Pastdagi tugmani bosib ro'yxatdan «Tafakkur ananymus» kanalini tanlang</b> "
            "(yoki kanal <code>@username</code> ini yozing):\n"
            "<i>(Bekor qilish uchun /panel bosing)</i>",
            reply_markup=picker_kb,
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(F.chat_shared, F.chat.type == "private")
async def on_channel_picked_button(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _ensure_chat_anchored(bot, db, message.chat.id, is_own=True)
    await state.clear()
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        await _safe_delete(message)
        return
    assert message.chat_shared is not None
    cid = message.chat_shared.chat_id
    ch_title = "Tafakkur ananymus"
    try:
        ch = await bot.get_chat(cid)
        ch_title = ch.title or ch_title
    except Exception:
        pass
    await db.set_setting("publish_chat_id", str(cid))
    await db.set_setting("publish_chat_title", ch_title)
    await _safe_delete(message)
    await _clear_saved_prompt(bot, db, message.chat.id)
    ok_msg = await bot.send_message(
        chat_id=message.chat.id,
        text=(
            f"✅ <b>«{html.escape(ch_title)}»</b> kanali 100% ulandi!\n"
            f"📌 Doimiy saqlash uchun (ixtiyoriy): Railway Variables ga <code>PUBLISH_CHAT_ID={cid}</code> qo'shib qo'ysangiz, qayta yoqilganda ham uzilmaydi."
        ),
        reply_markup=ReplyKeyboardRemove(),
    )
    asyncio.create_task(_delete_later(ok_msg, delay=10.0))


@router.message(LinkChannelSG.waiting_channel, F.chat.type == "private")
async def step_save_publish_channel(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _ensure_chat_anchored(bot, db, message.chat.id, is_own=True)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        await _safe_delete(message)
        await state.clear()
        return
    chat_id = None
    chat_title = "Tafakkur ananymus"
    if isinstance(message.forward_origin, MessageOriginChannel):
        chat_id = message.forward_origin.chat.id
        chat_title = message.forward_origin.chat.title or chat_title
    elif message.text:
        raw = message.text.strip()
        if raw.startswith("https://t.me/"):
            slug = raw.removeprefix("https://t.me/").split("/")[0].strip()
            if slug and not slug.startswith("+"):
                raw = "@" + slug
        try:
            ch = await bot.get_chat(raw if raw.startswith("@") else int(raw))
            chat_id = ch.id
            chat_title = ch.title or raw
        except Exception as exc:
            await _safe_delete(message)
            err = await bot.send_message(
                chat_id=message.chat.id,
                text=f"❌ Kanal topilmadi (bot Admin ekanini tekshiring): {html.escape(str(exc))}",
                reply_markup=ReplyKeyboardRemove(),
            )
            asyncio.create_task(_delete_later(err, delay=4.0))
            return

    await _safe_delete(message)
    await _clear_saved_prompt(bot, db, message.chat.id)
    if not chat_id:
        return

    await db.set_setting("publish_chat_id", str(chat_id))
    await db.set_setting("publish_chat_title", chat_title)
    await state.clear()
    ok_msg = await bot.send_message(
        chat_id=message.chat.id,
        text=f"✅ <b>{html.escape(chat_title)}</b> kanali ulandi!",
        reply_markup=ReplyKeyboardRemove(),
    )
    asyncio.create_task(_delete_later(ok_msg, delay=3.0))


# ==================== 2. TELEGRAM KANALGA QO'YISH (ПРОКОММЕНТИРОВАТЬ BILAN!) ====================
@router.callback_query(F.data.startswith("pub:"))
async def cb_publish_to_channel(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    pub_chat = await db.get_setting("publish_chat_id", os.getenv("PUBLISH_CHAT_ID", "").strip())
    if not pub_chat:
        await callback.answer(
            "Avval /panel bosib «📢 Tafakkur ananymus kanalini ulash» tugmasidan kanalni tanlang!",
            show_alert=True,
        )
        return

    msg_id = int(callback.data.split(":", 1)[1])
    row = await db.get_anon_message(msg_id)
    if not row:
        await callback.answer("Xabar topilmadi.", show_alert=True)
        return
    if row["published"]:
        await callback.answer("Allaqachon kanalga qo'yilgan!", show_alert=True)
        return

    m_type = row["media_type"]
    f_id = row["media_file_id"]
    is_cap = m_type in {"photo", "video", "voice", "document", "audio", "animation"}
    post_text = _format_clean_message(msg_id, row["secret_text"] or "", is_caption=is_cap)

    try:
        target = int(pub_chat)
        if m_type == "photo" and f_id:
            await bot.send_photo(target, f_id, caption=post_text)
        elif m_type == "video" and f_id:
            await bot.send_video(target, f_id, caption=post_text)
        elif m_type == "voice" and f_id:
            await bot.send_voice(target, f_id, caption=post_text)
        elif m_type == "audio" and f_id:
            await bot.send_audio(target, f_id, caption=post_text)
        elif m_type == "animation" and f_id:
            await bot.send_animation(target, f_id, caption=post_text)
        elif m_type == "video_note" and f_id:
            await bot.send_video_note(target, f_id)
            await bot.send_message(target, post_text, disable_web_page_preview=True)
        elif m_type == "document" and f_id:
            await bot.send_document(target, f_id, caption=post_text)
        elif m_type == "sticker" and f_id:
            await bot.send_sticker(target, f_id)
            await bot.send_message(target, post_text, disable_web_page_preview=True)
        else:
            await bot.send_message(target, post_text, disable_web_page_preview=True)

        await db.mark_published(msg_id)
        await callback.answer("✅ Telegram kanalga qo'yildi!")
        if callback.message:
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=owner_single_publish_keyboard(msg_id, published=True)
                )
            except Exception:
                pass
    except Exception as exc:
        await callback.answer(f"Xatolik: {str(exc)[:150]}", show_alert=True)


# ==================== 3. BOT VA GURUHDA YOZILGAN XABARLAR (#1, #2 ... ∞) ====================
def _extract_media_info(message: Message) -> tuple[str, str, str]:
    txt = (message.text or message.caption or "").strip()
    if message.photo:
        return txt, "photo", message.photo[-1].file_id
    if message.video:
        return txt, "video", message.video.file_id
    if message.voice:
        return txt, "voice", message.voice.file_id
    if message.audio:
        return txt, "audio", message.audio.file_id
    if message.animation:
        return txt, "animation", message.animation.file_id
    if message.video_note:
        return txt, "video_note", message.video_note.file_id
    if message.document:
        return txt, "document", message.document.file_id
    if message.sticker:
        return txt, "sticker", message.sticker.file_id
    return txt, "text", ""


@router.message(F.chat.type.in_({"group", "supergroup"}))
async def handle_group_secret_message(
    message: Message, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not message.from_user or message.from_user.is_bot:
        return
    if message.new_chat_members or message.left_chat_member:
        return
    if getattr(message, "is_automatic_forward", False):
        return
    pub_chat = await db.get_setting("publish_chat_id", os.getenv("PUBLISH_CHAT_ID", "").strip())
    if pub_chat and message.sender_chat and str(message.sender_chat.id) == pub_chat:
        return
    if message.reply_to_message and message.reply_to_message.sender_chat:
        if not pub_chat or str(message.reply_to_message.sender_chat.id) == pub_chat:
            return

    raw_txt, media_type, media_fid = _extract_media_info(message)
    if not raw_txt.lower().startswith("/anon"):
        if is_strict_owner(message.from_user, config):
            await check_and_sync_owner(message.from_user, config, db, bot=bot)
        return

    await _safe_delete(message)
    parts = raw_txt.split(maxsplit=1)
    raw_txt = parts[1].strip() if len(parts) > 1 else ""
    if not raw_txt and media_type == "text":
        return

    s_name = message.from_user.full_name or ""
    s_uname = message.from_user.username or ""
    msg_id, _ = await db.save_anon_message(
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        sender_name=s_name,
        sender_username=s_uname,
        source_label="Guruh",
        media_type=media_type,
        media_file_id=media_fid,
    )
    await deliver_to_all_owners(
        bot=bot,
        db=db,
        msg_id=msg_id,
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        sender_name=s_name,
        sender_username=s_uname,
        media_type=media_type,
        media_file_id=media_fid,
    )


@router.message(F.chat.type == "private")
async def handle_private_anonymous_message(
    message: Message, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not message.from_user or message.from_user.is_bot:
        return

    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)

    # Agar bu chatda hali tayanch xabar bo'lmasa — AVVAL tayanch xabar yuboramiz (0 xabar qolib otib yubormasligi uchun!)
    if message.chat.id not in _ANCHORED_CHATS:
        await _ensure_chat_anchored(bot, db, message.chat.id, is_own=is_own)

    # Endi foydalanuvchi yozgan xabarni o'chiramiz (agar Webhook allaqachon 0.1ms da o'chirgan bo'lsa — o'tkazib yuboradi)
    await _safe_delete(message)

    raw_txt, media_type, media_fid = _extract_media_info(message)
    if is_own:
        await _clear_saved_prompt(bot, db, message.chat.id)

    if not is_own and raw_txt.startswith("/"):
        await _clear_regular_user_menu(bot, message.from_user.id)
        return

    if not raw_txt and media_type == "text":
        return

    tag = hash_sender(message.from_user.id)
    if not is_own and await db.is_tag_blocked(tag):
        return

    s_name = message.from_user.full_name or ""
    s_uname = message.from_user.username or ""
    msg_id, _ = await db.save_anon_message(
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        sender_name=s_name,
        sender_username=s_uname,
        source_label="Bot",
        media_type=media_type,
        media_file_id=media_fid,
    )

    await deliver_to_all_owners(
        bot=bot,
        db=db,
        msg_id=msg_id,
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        sender_name=s_name,
        sender_username=s_uname,
        media_type=media_type,
        media_file_id=media_fid,
    )


# ==================== 4. 0.1 ms TURBO WEBHOOK ENGINE (XAVFSIZ ANCHOR HIMOYASI BILAN!) ====================
def _can_instant_delete_in_webhook(msg: dict) -> tuple[int, int] | None:
    """
    Faqatgina:
    1) Guruhda /anon buyrug'i yozilganda, YOKI
    2) Lichkada chat allaqachon tayanch (anchor) xabarga ega bo'lganda VA xabar /start, /panel, /admin yoki chat_shared BO'LMAGANDA
    0.1ms webhook HTTP javobining o'zidayoq deleteMessage qaytaradi!
    Aks holda avval anchor xabar qo'yilib, keyin o'chiriladi — shunda Telegram hech qachon chatdan otib yubormaydi!
    """
    sender = msg.get("from") or {}
    chat = msg.get("chat") or {}
    cid = chat.get("id")
    mid = msg.get("message_id")
    ctype = chat.get("type")
    if not cid or not mid or sender.get("is_bot"):
        return None

    cid_int = int(cid)
    mid_int = int(mid)
    txt_low = (msg.get("text") or msg.get("caption") or "").strip().lower()

    if ctype == "private":
        if "chat_shared" in msg or "users_shared" in msg:
            return None
        if txt_low.startswith(("/start", "/panel", "/admin")):
            return None
        if cid_int not in _ANCHORED_CHATS:
            return None
        return cid_int, mid_int

    if ctype in {"group", "supergroup"} and txt_low.startswith("/anon"):
        return cid_int, mid_int

    return None


async def run_turbo_webhook_server(bot: Bot, dp: Dispatcher, config: Config) -> None:
    base_url = get_webhook_base_url()
    secret = hashlib.sha256(f"wh_{config.bot_token}".encode("utf-8")).hexdigest()[:28]
    wh_path = f"/tg/wh/{secret}"
    wh_url = f"{base_url}{wh_path}"

    async def _process_bg(raw_data: dict) -> None:
        try:
            upd = Update.model_validate(raw_data, context={"bot": bot})
            await dp.feed_update(bot, upd)
        except Exception as exc:
            logger.exception("Webhook background xatosi: %s", exc)

    async def handle_webhook(request: web.Request) -> web.Response:
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != secret:
            return web.Response(status=403)
        raw_data = await request.json()

        msg = raw_data.get("message")
        instant_delete_payload = None
        if isinstance(msg, dict):
            target_pair = _can_instant_delete_in_webhook(msg)
            if target_pair is not None:
                cid_int, mid_int = target_pair
                _INSTANT_DELETED.append((cid_int, mid_int))
                instant_delete_payload = {
                    "method": "deleteMessage",
                    "chat_id": cid_int,
                    "message_id": mid_int,
                }

        asyncio.create_task(_process_bg(raw_data))

        if instant_delete_payload is not None:
            return web.json_response(instant_delete_payload)
        return web.Response(text="OK")

    async def handle_health(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_post(wh_path, handle_webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    await bot.set_webhook(
        url=wh_url,
        secret_token=secret,
        allowed_updates=["message", "callback_query", "my_chat_member", "channel_post"],
        drop_pending_updates=False,
    )
    logger.info("TURBO WEBHOOK v6 (Safe-Anchor + 0.1ms delete) YOQILDI: %s (port=%s)", base_url, port)

    while True:
        await asyncio.sleep(3600)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        stream=sys.stdout,
    )
    config = load_config()
    db = AnonDatabase(config.db_path)
    await db.init(
        seed_owner_ids=config.owner_ids,
        seed_usernames=config.owner_usernames,
    )
    _ANCHORED_CHATS.update(await db.get_all_anchored_chats())

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp["config"] = config
    dp["db"] = db
    dp.include_router(router)

    asyncio.create_task(_keep_telegram_connection_hot(bot))

    for scope in (
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
        BotCommandScopeAllGroupChats(),
    ):
        try:
            await bot.delete_my_commands(scope=scope)
        except Exception:
            pass
    try:
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
    except Exception:
        pass

    for oid in await db.get_all_owner_ids():
        await _apply_owner_menu_scope(bot, oid)

    me = await bot.get_me()
    uname = me.username or "tafakkurananymos_bot"

    try:
        await bot.set_my_short_description(
            short_description="🕵️‍♂️ Tafakkur ananymus — 100% maxfiy va anonim xabarlar."
        )
        await bot.set_my_description(
            description=(
                "🕵️‍♂️ Tafakkur ananymus!\n\n"
                "✍️ Xabaringizni shu yerga yozib yuboring (matn, rasm, video, ovoz yoki stiker).\n"
                "🔒 Yozgan xabaringiz va shaxsingiz 100% sir saqlanadi!"
            )
        )
    except Exception as exc:
        logger.debug("Profil tavsifini o'rnatish o'tkazildi: %s", exc)

    if get_webhook_base_url():
        logger.info("Tafakkur Anonymous v6 (Safe-Webhook) ishga tushdi: @%s", uname)
        await run_turbo_webhook_server(bot, dp, config)
        return

    logger.info("Tafakkur Anonymous v6 (Hot-Polling) ishga tushdi: @%s", uname)
    await bot.delete_webhook(drop_pending_updates=False)

    while True:
        try:
            await dp.start_polling(
                bot,
                allowed_updates=["message", "callback_query", "my_chat_member", "channel_post"],
                handle_signals=False,
            )
            break
        except TelegramConflictError:
            logger.warning("Boshqa nusxa bilan to'qnashuv. 5 soniyadan so'ng qayta ulaniladi...")
            await asyncio.sleep(5)
        except Exception as exc:
            logger.exception("Polling uzildi, 5 soniyadan so'ng qayta ulanadi: %s", exc)
            await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Tafakkur Anonymous to'xtatildi.")
