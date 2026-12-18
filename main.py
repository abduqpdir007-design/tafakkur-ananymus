import asyncio
import hashlib
import html
import logging
import os
import sys
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramConflictError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    MenuButtonCommands,
    MenuButtonWebApp,
    Message,
    MessageOriginChannel,
    User,
    WebAppInfo,
)
from aiogram.utils.web_app import safe_parse_webapp_init_data

from config import Config, load_config
from database import AnonDatabase, hash_sender

logger = logging.getLogger("tafakkur_anon")
router = Router(name="tafakkur")


class OwnerReplySG(StatesGroup):
    waiting_reply = State()


class LinkChannelSG(StatesGroup):
    waiting_channel = State()


class AddOwnerSG(StatesGroup):
    waiting_owner = State()


def get_public_webapp_url() -> str:
    explicit = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    if explicit.startswith("https://"):
        return explicit
    railway_dom = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip().rstrip("/")
    if railway_dom:
        return f"https://{railway_dom}"
    return ""


async def _safe_delete(message: Message | None) -> bool:
    if not message:
        return False
    try:
        await message.delete()
        return True
    except Exception:
        return False


async def _delete_later(message: Message | None, delay: float = 2.0) -> None:
    if not message:
        return
    await asyncio.sleep(delay)
    await _safe_delete(message)


async def _clear_saved_prompt(bot: Bot, db: AnonDatabase, chat_id: int) -> None:
    old_mid = await db.pop_last_prompt(chat_id)
    if old_mid:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=old_mid)
        except Exception:
            pass


def owner_moderation_keyboard(
    msg_id: int, sender_tag: str, can_reply: bool = True, published: bool = False
) -> InlineKeyboardMarkup:
    pub_label = "✅ Kanalga chiqarilgan" if published else "📢 Kanal/Guruhga anonim chiqarish"
    rows: list[list[InlineKeyboardButton]] = []
    if can_reply:
        rows.append(
            [
                InlineKeyboardButton(
                    text="💬 Anonim javob yozish", callback_data=f"rep:{msg_id}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=pub_label, callback_data=f"pub:{msg_id}"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=f"🚫 Bloklash (#{sender_tag})",
                callback_data=f"blk:{sender_tag}",
            ),
            InlineKeyboardButton(
                text="🗑 O'chirish",
                callback_data="own:del_msg",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def locked_whisper_keyboard(msg_id: int, target_label: str, bot_username: str = "") -> InlineKeyboardMarkup:
    webapp_url = get_public_webapp_url()
    rows = [
        [
            InlineKeyboardButton(
                text=f"👁 Xabarni o'qish (Faqat {target_label})",
                callback_data=f"read_sec:{msg_id}",
            )
        ]
    ]
    if webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="👻 Umuman ko'rinmas yozish",
                    url=webapp_url,
                )
            ]
        )
    elif bot_username:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🕵️‍♂️ Maxfiy xabar yozish",
                    url=f"https://t.me/{bot_username}?start=anon",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def owner_panel_keyboard(channel_id: str) -> InlineKeyboardMarkup:
    ch_txt = "🔄 E'lon kanalini almashtirish" if channel_id else "📢 Anonim e'lon kanali/guruhini ulash"
    rows: list[list[InlineKeyboardButton]] = []
    webapp_url = get_public_webapp_url()
    if webapp_url:
        rows.append(
            [
                InlineKeyboardButton(
                    text="👻 100% Izsiz oyna (Mini App)",
                    web_app=WebAppInfo(url=webapp_url),
                )
            ]
        )
    rows.extend(
        [
            [InlineKeyboardButton(text="👥 Ulangan egalar / Akkaunt qo'shish", callback_data="own:owners")],
            [InlineKeyboardButton(text=ch_txt, callback_data="own:set_ch")],
            [
                InlineKeyboardButton(text="📊 Statistika", callback_data="own:stats"),
                InlineKeyboardButton(text="🗑 Panelni yashirish", callback_data="own:del_msg"),
            ],
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_single_anon_to_owner(
    bot: Bot,
    owner_id: int,
    msg_id: int,
    sender_tag: str,
    secret_text: str,
    source_label: str,
    media_type: str = "text",
    media_file_id: str = "",
    published: bool = False,
    can_reply: bool = True,
) -> bool:
    header = (
        f"🕵️‍♂️ <b>Yangi Maxfiy Xabar #{msg_id}</b>\n"
        f"🏷 Kod: <code>#{sender_tag}</code>  |  📍 {html.escape(source_label)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
    )
    kb = owner_moderation_keyboard(msg_id, sender_tag, can_reply=can_reply, published=published)
    try:
        if media_type == "photo" and media_file_id:
            await bot.send_photo(
                chat_id=owner_id,
                photo=media_file_id,
                caption=(header + html.escape(secret_text))[:1024],
                reply_markup=kb,
            )
        elif media_type == "video" and media_file_id:
            await bot.send_video(
                chat_id=owner_id,
                video=media_file_id,
                caption=(header + html.escape(secret_text))[:1024],
                reply_markup=kb,
            )
        elif media_type == "voice" and media_file_id:
            await bot.send_voice(
                chat_id=owner_id,
                voice=media_file_id,
                caption=(header + html.escape(secret_text))[:1024],
                reply_markup=kb,
            )
        elif media_type == "video_note" and media_file_id:
            await bot.send_video_note(chat_id=owner_id, video_note=media_file_id)
            await bot.send_message(
                chat_id=owner_id,
                text=header + "<i>(Dumaloq video)</i>",
                reply_markup=kb,
            )
        elif media_type == "document" and media_file_id:
            await bot.send_document(
                chat_id=owner_id,
                document=media_file_id,
                caption=(header + html.escape(secret_text))[:1024],
                reply_markup=kb,
            )
        elif media_type == "sticker" and media_file_id:
            await bot.send_sticker(chat_id=owner_id, sticker=media_file_id)
            await bot.send_message(
                chat_id=owner_id,
                text=header + "<i>(Stiker)</i>",
                reply_markup=kb,
            )
        else:
            await bot.send_message(
                chat_id=owner_id,
                text=header + html.escape(secret_text),
                reply_markup=kb,
            )
        return True
    except Exception as exc:
        logger.warning("Owner (%s) lichkasiga yuborish xatosi: %s", owner_id, exc)
        return False


async def flush_pending_to_owner(bot: Bot, db: AnonDatabase, owner_id: int) -> int:
    pending = await db.get_undelivered_messages_for_owner(owner_id, limit=50)
    sent_count = 0
    for row in pending:
        sid = int(row["sender_id"] or 0)
        ok = await send_single_anon_to_owner(
            bot=bot,
            owner_id=owner_id,
            msg_id=int(row["id"]),
            sender_tag=str(row["sender_tag"]),
            secret_text=str(row["secret_text"] or ""),
            source_label=str(row.get("source_label") or "Bot lichkasi"),
            media_type=str(row["media_type"] or "text"),
            media_file_id=str(row["media_file_id"] or ""),
            published=bool(row["published"]),
            can_reply=(sid > 0),
        )
        if ok:
            await db.mark_delivered(int(row["id"]), owner_id)
            sent_count += 1
    return sent_count


async def check_and_sync_owner(
    user: User | None, config: Config, db: AnonDatabase, bot: Bot | None = None
) -> bool:
    if not user:
        return False
    uname = (user.username or "").strip().lstrip("@")
    full_name = (user.full_name or "").strip()

    is_owner = False
    if user.id in config.owner_ids or await db.is_owner_id(user.id):
        is_owner = True
    elif uname and (
        uname.lower() in {u.lower() for u in config.owner_usernames}
        or await db.is_allowed_username(uname)
    ):
        is_owner = True

    if is_owner:
        await db.register_owner(user.id, uname, full_name)
        if bot is not None:
            await flush_pending_to_owner(bot, db, user.id)
        return True
    return False


async def deliver_to_all_owners(
    bot: Bot,
    db: AnonDatabase,
    msg_id: int,
    sender_id: int,
    sender_tag: str,
    secret_text: str,
    source_label: str,
    media_type: str = "text",
    media_file_id: str = "",
) -> int:
    owner_ids = await db.get_all_owner_ids()
    delivered_count = 0
    for oid in owner_ids:
        if oid <= 0 or (sender_id > 0 and oid == sender_id):
            continue
        ok = await send_single_anon_to_owner(
            bot=bot,
            owner_id=oid,
            msg_id=msg_id,
            sender_tag=sender_tag,
            secret_text=secret_text,
            source_label=source_label,
            media_type=media_type,
            media_file_id=media_file_id,
            can_reply=(sender_id > 0),
        )
        if ok:
            await db.mark_delivered(msg_id, oid)
            delivered_count += 1
    return delivered_count


async def _render_owner_panel_text(bot: Bot, db: AnonDatabase, config: Config) -> str:
    me = await bot.get_me()
    uname = me.username or "tafakkurananymos_bot"
    stats = await db.get_stats()
    ch_title = await db.get_setting("publish_chat_title", "Ulanmagan")
    owners = await db.get_owners_summary()
    webapp_url = get_public_webapp_url()

    owner_lines: list[str] = []
    for o in owners:
        u_disp = f"@{html.escape(o['username'])}" if o["username"] else f"ID: <code>{o['user_id']}</code>"
        if o["user_id"] > 0:
            owner_lines.append(f"  ✅ {u_disp} — <b>ulangan (srazu tushadi)</b>")
        else:
            owner_lines.append(f"  ⏳ {u_disp} — <i>botga 1 marta START bosishi kutilmoqda</i>")

    owners_block = "\n".join(owner_lines) if owner_lines else "  ⏳ Hali hech kim ulanmagan"
    ghost_block = ""
    if webapp_url:
        ghost_block = (
            f"👻 <b>100% Izsiz Ghost Oyna (chatda UMUMAN pufakcha chiqmaydi!):</b>\n"
            f"• Bot pastki chap burchagidagi <b>«👻 Yozish»</b> tugmasi yoki ushbu silka orqali yozilganda Telegram chatda hatto 0.001 soniyaga ham xabar chiqmaydi:\n"
            f"<code>{html.escape(webapp_url)}</code>\n\n"
        )

    return (
        "👑 <b>Tafakkur Anonymous — Maxfiy Boshqaruv Paneli</b>\n\n"
        f"{ghost_block}"
        "⚡️ <b>To'liq Sukut Rejimi:</b>\n"
        "• Botga yoki guruhga yozilgan har qanday xabar <b>birinchi milisoniyadayoq</b> o'chiriladi va chatga hech qanday javob pufakchasi chiqarilmaydi (umuman bilinmaydi)!\n"
        "• Xabar srazu quyidagi akkauntlarga tushadi:\n"
        f"{owners_block}\n\n"
        f"🔗 <b>Bot havolasi:</b> <code>https://t.me/{uname}?start=anon</code>\n"
        f"🔑 <b>Yangi egaga ulash:</b> <code>https://t.me/{uname}?start={config.owner_claim_key}</code>\n"
        f"📢 <b>E'lon kanali:</b> <b>{html.escape(ch_title)}</b> | 📨 Xabarlar: <b>{stats['total']} ta</b>"
    )


# ==================== 1. /START (SUKUT REJIMI) VA /PANEL ====================
@router.message(CommandStart(), F.chat.type == "private")
async def cmd_start_private(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db: AnonDatabase,
    config: Config,
    state: FSMContext,
) -> None:
    # 1-QATOR: Baza so'rovidan ham OLDIN lahzadayoq /start ni o'chiramiz!
    await _safe_delete(message)
    await state.clear()
    await _clear_saved_prompt(bot, db, message.chat.id)

    arg = (command.args or "").strip()
    if arg and arg == config.owner_claim_key and message.from_user:
        await db.register_owner(
            message.from_user.id,
            message.from_user.username or "",
            message.from_user.full_name or "",
        )

    # Agar Owner bo'lsa — bazaga ulanadi va kutib turgan xabarlari srazu chiqadi; ortiqcha yozuv qolmasligi uchun panel faqat /panel da yoki claim qilinganda chiqadi
    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)
    if is_own and arg == config.owner_claim_key:
        ch_id = await db.get_setting("publish_chat_id", "")
        txt = await _render_owner_panel_text(bot, db, config)
        await bot.send_message(
            chat_id=message.chat.id,
            text=txt,
            reply_markup=owner_panel_keyboard(ch_id),
        )
    # Oddiy foydalanuvchiga ham, oddiy /start da ham chat bo'm-bo'sh (0 xabar) qoladi — bot tavsifi o'rtada ko'rinib turadi va yozilgani umuman bilinmaydi!


@router.message(Command("panel", "admin"), F.chat.type == "private")
async def cmd_owner_panel(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _safe_delete(message)
    await state.clear()
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        return
    ch_id = await db.get_setting("publish_chat_id", "")
    txt = await _render_owner_panel_text(bot, db, config)
    await bot.send_message(
        chat_id=message.chat.id,
        text=txt,
        reply_markup=owner_panel_keyboard(ch_id),
    )


@router.callback_query(F.data == "own:del_msg")
async def cb_delete_this_message(callback: CallbackQuery) -> None:
    await callback.answer()
    await _safe_delete(callback.message)


@router.callback_query(F.data == "own:stats")
async def cb_owner_stats(callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    stats = await db.get_stats()
    await callback.answer(
        f"📊 Jami: {stats['total']} ta | Kanalga chiqqan: {stats['published']} ta | Yuboruvchilar: {stats['senders']} ta",
        show_alert=True,
    )


@router.callback_query(F.data == "own:owners")
async def cb_manage_owners(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    await state.set_state(AddOwnerSG.waiting_owner)
    await callback.answer()
    if callback.message:
        p = await callback.message.answer(
            "👤 <b>Yangi qabul qiluvchi akkaunt qo'shish:</b>\n\n"
            "Qo'shmoqchi bo'lgan akkauntning <code>@username</code> ini yoki ID raqamini yozing:\n"
            "<i>(Bekor qilish uchun /panel bosing)</i>"
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(AddOwnerSG.waiting_owner, F.chat.type == "private")
async def step_add_owner(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _safe_delete(message)
    await _clear_saved_prompt(bot, db, message.chat.id)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        await state.clear()
        return
    raw = (message.text or "").strip()
    await state.clear()
    if not raw:
        return
    if raw.isdigit():
        await db.register_owner(int(raw))
        label = f"ID <code>{raw}</code>"
    else:
        uname = raw.lstrip("@").split("/")[-1]
        await db.add_allowed_owner_username(uname)
        label = f"<b>@{html.escape(uname)}</b>"

    ack = await bot.send_message(
        chat_id=message.chat.id,
        text=f"✅ {label} qo'shildi!",
    )
    asyncio.create_task(_delete_later(ack, delay=3.0))


@router.callback_query(F.data == "own:set_ch")
async def cb_owner_set_channel(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Faqat bot egasi uchun!", show_alert=True)
        return
    await state.set_state(LinkChannelSG.waiting_channel)
    await callback.answer()
    if callback.message:
        p = await callback.message.answer(
            "📢 <b>Anonim e'lon kanali yoki guruhini ulash:</b>\n\n"
            "1️⃣ Avval botni o'sha kanal yoki guruhga <b>Admin</b> qiling.\n"
            "2️⃣ Kanaldan bitta xabarni shu yerga <b>Forward</b> qiling yoki <code>@username</code> yozing:\n"
            "<i>(Bekor qilish uchun /panel bosing)</i>"
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(LinkChannelSG.waiting_channel, F.chat.type == "private")
async def step_save_publish_channel(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _safe_delete(message)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        return
    chat_id = None
    chat_title = "Tafakkur Anonymous"
    if isinstance(message.forward_origin, MessageOriginChannel):
        chat_id = message.forward_origin.chat.id
        chat_title = message.forward_origin.chat.title or chat_title
    elif message.text:
        raw = message.text.strip()
        if raw.startswith("https://t.me/"):
            raw = "@" + raw.removeprefix("https://t.me/").split("/")[0]
        try:
            ch = await bot.get_chat(raw if raw.startswith("@") else int(raw))
            chat_id = ch.id
            chat_title = ch.title or raw
        except Exception as exc:
            err = await bot.send_message(
                chat_id=message.chat.id,
                text=f"❌ Kanal topilmadi: {html.escape(str(exc))}",
            )
            asyncio.create_task(_delete_later(err, delay=4.0))
            return

    await _clear_saved_prompt(bot, db, message.chat.id)
    if not chat_id:
        return

    await db.set_setting("publish_chat_id", str(chat_id))
    await db.set_setting("publish_chat_title", chat_title)
    await state.clear()
    ok_msg = await bot.send_message(
        chat_id=message.chat.id,
        text=f"✅ <b>{html.escape(chat_title)}</b> ulandi!",
    )
    asyncio.create_task(_delete_later(ok_msg, delay=3.0))


# ==================== 2. OWNER JAVOB QAYTARISHI, BLOKLASH VA E'LON QILISHI ====================
@router.callback_query(F.data.startswith("rep:"))
async def cb_start_owner_reply(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    msg_id = int(callback.data.split(":", 1)[1])
    row = await db.get_anon_message(msg_id)
    if not row or int(row["sender_id"] or 0) <= 0:
        await callback.answer("Ushbu yuboruvchiga qayta aloqa yo'q (brauzerdan yozilgan).", show_alert=True)
        return
    await state.set_state(OwnerReplySG.waiting_reply)
    await state.update_data(reply_msg_id=msg_id)
    await callback.answer()
    if callback.message:
        p = await callback.message.answer(
            f"💬 <b>Anonim #{msg_id}</b> (<code>#{row['sender_tag']}</code>) xabariga javobingizni yozing:\n"
            "<i>(Bekor qilish uchun /panel bosing)</i>"
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(OwnerReplySG.waiting_reply, F.chat.type == "private")
async def step_send_owner_reply(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await _safe_delete(message)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        return
    data = await state.get_data()
    await state.clear()
    await _clear_saved_prompt(bot, db, message.chat.id)
    msg_id = int(data.get("reply_msg_id") or 0)
    row = await db.get_anon_message(msg_id)
    if not row or int(row["sender_id"] or 0) <= 0:
        return

    try:
        if message.text:
            await bot.send_message(
                chat_id=int(row["sender_id"]),
                text=(
                    f"📩 <b>Tafakkur Anonymous — #{msg_id}-xabaringizga javob:</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"{html.escape(message.text)}"
                ),
            )
        else:
            await message.copy_to(chat_id=int(row["sender_id"]))
    except Exception:
        pass


@router.callback_query(F.data.startswith("pub:"))
async def cb_publish_to_channel(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    pub_chat = await db.get_setting("publish_chat_id", "")
    if not pub_chat:
        await callback.answer(
            "Avval /panel bosib e'lon kanali yoki guruhini ulang!", show_alert=True
        )
        return

    msg_id = int(callback.data.split(":", 1)[1])
    row = await db.get_anon_message(msg_id)
    if not row:
        await callback.answer("Xabar topilmadi.", show_alert=True)
        return
    if row["published"]:
        await callback.answer("Bu xabar allaqachon e'lon qilingan!", show_alert=True)
        return

    me = await bot.get_me()
    uname = me.username or ""
    webapp_url = get_public_webapp_url()
    write_link = webapp_url if webapp_url else f"https://t.me/{uname}?start=anon"
    post_text = (
        f"🕵️‍♂️ <b>Tafakkur Anonymous #{msg_id}</b>\n\n"
        f"{html.escape(row['secret_text'])}\n\n"
        f"👻 <a href='{write_link}'>Izsiz anonim xabar yuborish</a>"
    )
    try:
        m_type = row["media_type"]
        f_id = row["media_file_id"]
        target = int(pub_chat)
        if m_type == "photo" and f_id:
            await bot.send_photo(target, f_id, caption=post_text[:1024])
        elif m_type == "video" and f_id:
            await bot.send_video(target, f_id, caption=post_text[:1024])
        elif m_type == "voice" and f_id:
            await bot.send_voice(target, f_id, caption=post_text[:1024])
        else:
            await bot.send_message(target, post_text, disable_web_page_preview=True)

        await db.mark_published(msg_id)
        await callback.answer("📢 Kanal/guruhga anonim chiqarildi!")
        if callback.message:
            try:
                await callback.message.edit_reply_markup(
                    reply_markup=owner_moderation_keyboard(
                        msg_id,
                        row["sender_tag"],
                        can_reply=(int(row["sender_id"] or 0) > 0),
                        published=True,
                    )
                )
            except Exception:
                pass
    except Exception as exc:
        await callback.answer(f"Xatolik: {str(exc)[:150]}", show_alert=True)


@router.callback_query(F.data.startswith("blk:"))
async def cb_toggle_block_sender(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Ruxsat yo'q!", show_alert=True)
        return
    tag = callback.data.split(":", 1)[1]
    now_blocked = await db.toggle_block_tag(tag)
    await callback.answer(
        f"🚫 #{tag} bloklandi!" if now_blocked else f"✅ #{tag} blokdan ochildi!",
        show_alert=True,
    )


# ==================== 3. INLINE QULFLANGAN TUGMA ====================
@router.callback_query(F.data.startswith("read_sec:"))
async def cb_read_secret_whisper(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    is_own = await check_and_sync_owner(callback.from_user, config, db, bot=bot)
    if not is_own:
        await callback.answer(
            "⛔️ Maxfiy xabar!\nUshbu xabarni faqat ruxsat etilgan akkaunt egasi o'qiy oladi!",
            show_alert=True,
        )
        return

    msg_id = int(callback.data.split(":", 1)[1])
    row = await db.get_anon_message(msg_id)
    if not row:
        await callback.answer("Xabar bazadan topilmadi.", show_alert=True)
        return

    body = (row["secret_text"] or f"[{row['media_type']} xabar]").strip()
    popup = f"🔐 Xabar #{msg_id} (#{row['sender_tag']}):\n\n{body}"
    if len(popup) > 195:
        popup = popup[:170] + "...\n(To'liq matn bot lichkasida!)"
    await callback.answer(popup, show_alert=True)


# ==================== 4. GURUH CHATIDA 0-IZLI LAHZALI TOZALASH ====================
@router.message(Command("mode"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_toggle_group_mode(
    message: Message, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    await _safe_delete(message)
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        return
    cur = await db.get_group_mode(message.chat.id)
    nxt = "whisper" if cur == "silent" else ("command" if cur == "whisper" else "silent")
    await db.set_group_mode(message.chat.id, nxt)


def _extract_media_info(message: Message) -> tuple[str, str, str]:
    txt = (message.text or message.caption or "").strip()
    if message.photo:
        return txt, "photo", message.photo[-1].file_id
    if message.video:
        return txt, "video", message.video.file_id
    if message.voice:
        return txt, "voice", message.voice.file_id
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

    # Agar guruhda standart 'silent' rejim bo'lsa va yozgan odam aniq owner ID bo'lmasa — BAZA KUTMASDAN 0ms da o'chiramiz!
    uname_low = (message.from_user.username or "").strip().lower()
    fast_is_owner = (
        message.from_user.id in config.owner_ids
        or (uname_low and uname_low in {u.lower() for u in config.owner_usernames})
    )
    if fast_is_owner:
        await check_and_sync_owner(message.from_user, config, db, bot=bot)
        return

    mode = await db.get_group_mode(message.chat.id)
    raw_txt, media_type, media_fid = _extract_media_info(message)
    is_anon_cmd = raw_txt.lower().startswith("/anon")
    if mode == "command" and not is_anon_cmd:
        return

    # BIRINCHI NAVBATDA O'CHIRAMIZ!
    deleted_ok = await _safe_delete(message)

    if await check_and_sync_owner(message.from_user, config, db, bot=bot):
        return

    if is_anon_cmd:
        parts = raw_txt.split(maxsplit=1)
        raw_txt = parts[1].strip() if len(parts) > 1 else ""

    if not raw_txt and media_type == "text":
        return

    tag = hash_sender(message.from_user.id)
    if await db.is_tag_blocked(tag):
        return

    g_title = message.chat.title or "Guruh"
    source_lbl = f"Guruh: {g_title}"
    msg_id, sender_tag = await db.save_anon_message(
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        source_label=source_lbl,
        media_type=media_type,
        media_file_id=media_fid,
    )

    await deliver_to_all_owners(
        bot=bot,
        db=db,
        msg_id=msg_id,
        sender_id=message.from_user.id,
        sender_tag=sender_tag,
        secret_text=raw_txt,
        source_label=source_lbl,
        media_type=media_type,
        media_file_id=media_fid,
    )

    if mode == "whisper" and deleted_ok:
        me = await bot.get_me()
        uname = me.username or ""
        await bot.send_message(
            chat_id=message.chat.id,
            text=f"🔐 <b>Tafakkur Anonymous — Maxfiy xabar #{msg_id}</b>",
            reply_markup=locked_whisper_keyboard(msg_id, f"@{config.primary_target_username}", uname),
        )


# ==================== 5. BOT LICHKASIDA 0-PUFAKCHA VA 0ms TOZALASH ====================
@router.message(F.chat.type == "private")
async def handle_private_anonymous_message(
    message: Message, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not message.from_user or message.from_user.is_bot:
        return

    # ENG BIRINCHI QATOR (0ms — hech qanday SQLite baza kutmasdan!): yozilgan xabar shu lahzaning o'zidayoq yo'q qilinadi!
    await _safe_delete(message)

    raw_txt, media_type, media_fid = _extract_media_info(message)
    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)
    await _clear_saved_prompt(bot, db, message.chat.id)

    if not raw_txt and media_type == "text":
        return

    tag = hash_sender(message.from_user.id)
    if not is_own and await db.is_tag_blocked(tag):
        return

    source_lbl = "Bot lichkasi"
    msg_id, sender_tag = await db.save_anon_message(
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        source_label=source_lbl,
        media_type=media_type,
        media_file_id=media_fid,
    )

    # HECH QANDAY "✅ Yuborildi" pufakchasi chiqarilmaydi — chat 100% bo'm-bo'sh va izsiz qoladi!
    await deliver_to_all_owners(
        bot=bot,
        db=db,
        msg_id=msg_id,
        sender_id=message.from_user.id,
        sender_tag=sender_tag,
        secret_text=raw_txt,
        source_label=source_lbl,
        media_type=media_type,
        media_file_id=media_fid,
    )


# ==================== 6. INLINE MAXFIY XABAR ====================
@router.inline_query()
async def handle_inline_whisper(
    inline_query: InlineQuery, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    await check_and_sync_owner(inline_query.from_user, config, db, bot=bot)
    txt = (inline_query.query or "").strip()
    if not txt:
        await inline_query.answer(
            [],
            switch_pm_text="👻 Izsiz maxfiy xabar yozish",
            switch_pm_parameter="anon",
            cache_time=1,
        )
        return

    msg_id, sender_tag = await db.save_anon_message(
        sender_id=inline_query.from_user.id,
        secret_text=txt,
        source_label="Inline maxfiy xabar",
        media_type="text",
    )
    me = await bot.get_me()
    uname = me.username or ""

    await deliver_to_all_owners(
        bot=bot,
        db=db,
        msg_id=msg_id,
        sender_id=inline_query.from_user.id,
        sender_tag=sender_tag,
        secret_text=txt,
        source_label="Inline maxfiy xabar",
    )

    article = InlineQueryResultArticle(
        id=f"sec_{msg_id}",
        title=f"🔐 Faqat @{config.primary_target_username} uchun maxfiy xabar",
        description="Boshqa hech kim bu xabarni ochib o'qiy olmaydi!",
        input_message_content=InputTextMessageContent(
            message_text=(
                f"🔐 <b>Tafakkur Anonymous — Maxfiy xabar #{msg_id}</b>\n"
                f"Ushbu xabarni faqat ruxsat etilgan akkaunt egasi ochib o'qiy oladi!"
            ),
            parse_mode=ParseMode.HTML,
        ),
        reply_markup=locked_whisper_keyboard(msg_id, f"@{config.primary_target_username}", uname),
    )
    await inline_query.answer([article], cache_time=0, is_personal=True)


# ==================== 7. 100% IZSIZ GHOST MINI APP (0.000s — CHATGA UMUMAN TUShMAYDI!) ====================
GHOST_HTML = """<!DOCTYPE html>
<html lang="uz">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>Tafakkur Anonymous — 100% Izsiz</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  *{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif}
  body{background:#0b0f19;color:#f8fafc;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:18px}
  .card{width:100%;max-width:440px;background:rgba(17,24,39,0.95);border:1px solid rgba(99,102,241,0.28);border-radius:22px;padding:22px;box-shadow:0 20px 50px rgba(0,0,0,0.55)}
  .badge{display:inline-flex;align-items:center;gap:6px;background:rgba(16,185,129,0.14);color:#34d399;border:1px solid rgba(16,185,129,0.3);font-size:12px;font-weight:600;padding:5px 11px;border-radius:999px;margin-bottom:12px}
  h1{font-size:20px;font-weight:700;margin-bottom:6px;color:#fff}
  p.sub{font-size:13px;color:#94a3b8;line-height:1.45;margin-bottom:16px}
  textarea{width:100%;min-height:130px;background:#070a12;color:#fff;border:1px solid #1e293b;border-radius:14px;padding:13px;font-size:15px;resize:none;outline:none;transition:border .2s}
  textarea:focus{border-color:#6366f1}
  .file-box{margin-top:12px;display:flex;align-items:center;justify-content:space-between;background:#070a12;border:1px dashed #334155;border-radius:12px;padding:10px 13px;cursor:pointer;font-size:13px;color:#cbd5e1}
  .file-box input{display:none}
  button{margin-top:16px;width:100%;background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;border:none;border-radius:14px;padding:14px;font-size:15px;font-weight:700;cursor:pointer;transition:opacity .2s,transform .1s}
  button:active{transform:scale(0.98)}
  button:disabled{opacity:0.55;cursor:not-allowed}
  .ok{display:none;margin-top:14px;text-align:center;color:#34d399;font-size:14px;font-weight:600}
</style>
</head>
<body>
  <div class="card">
    <div class="badge">👻 100% Izsiz Rejim • Chatda hech narsa chiqmaydi</div>
    <h1>Tafakkur Anonymous</h1>
    <p class="sub">Bu oynada yozgan xabaringiz Telegram chat tarixiga umuman tushmaydi va 0 soniyada to'g'ridan-to'g'ri manzilga yetib boradi.</p>
    <textarea id="msg" placeholder="Maxfiy xabaringizni shu yerga yozing..."></textarea>
    <label class="file-box">
      <span id="fname">📎 Rasm yoki video biriktirish (ixtiyoriy)</span>
      <input type="file" id="media" accept="image/*,video/*,audio/*">
    </label>
    <button id="btn" onclick="sendGhost()">⚡️ Izsiz Yuborish</button>
    <div id="ok" class="ok">✅ Yetkazildi! Oyna yopilmoqda...</div>
  </div>
<script>
  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  if (tg) { tg.ready(); tg.expand(); }
  const mediaInput = document.getElementById('media');
  mediaInput.addEventListener('change', () => {
    const f = mediaInput.files[0];
    document.getElementById('fname').textContent = f ? ('📎 ' + f.name) : '📎 Rasm yoki video biriktirish (ixtiyoriy)';
  });
  async function sendGhost() {
    const text = document.getElementById('msg').value.trim();
    const file = mediaInput.files[0];
    if (!text && !file) { document.getElementById('msg').focus(); return; }
    const btn = document.getElementById('btn');
    btn.disabled = true;
    btn.textContent = '⏳ Yuborilmoqda...';
    const fd = new FormData();
    fd.append('text', text);
    if (file) fd.append('file', file);
    if (tg && tg.initData) fd.append('init_data', tg.initData);
    try {
      const res = await fetch('/api/send', { method: 'POST', body: fd });
      const data = await res.json();
      if (data.ok) {
        document.getElementById('msg').value = '';
        mediaInput.value = '';
        document.getElementById('fname').textContent = '📎 Rasm yoki video biriktirish (ixtiyoriy)';
        document.getElementById('ok').style.display = 'block';
        btn.textContent = '✅ Yuborildi!';
        setTimeout(() => {
          if (tg && tg.initData) { tg.close(); }
          else {
            document.getElementById('ok').style.display = 'none';
            btn.disabled = false;
            btn.textContent = '⚡️ Izsiz Yuborish';
          }
        }, 700);
      } else {
        alert(data.error || 'Xatolik yuz berdi');
        btn.disabled = false;
        btn.textContent = '⚡️ Izsiz Yuborish';
      }
    } catch (e) {
      alert('Tarmoq xatosi, qayta urinib ko\\'ring');
      btn.disabled = false;
      btn.textContent = '⚡️ Izsiz Yuborish';
    }
  }
</script>
</body>
</html>
"""


async def start_ghost_web_server(bot: Bot, db: AnonDatabase, config: Config) -> web.AppRunner:
    async def handle_index(_request: web.Request) -> web.Response:
        return web.Response(text=GHOST_HTML, content_type="text/html")

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "service": "tafakkur-anonymous-ghost"})

    async def handle_api_send(request: web.Request) -> web.Response:
        reader = await request.multipart()
        text_val = ""
        init_data_raw = ""
        file_bytes = b""
        file_name = ""
        file_ct = ""

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "text":
                text_val = (await part.text()).strip()
            elif part.name == "init_data":
                init_data_raw = (await part.text()).strip()
            elif part.name == "file" and part.filename:
                file_name = part.filename
                file_ct = (part.headers.get("Content-Type") or "").lower()
                file_bytes = await part.read(decode=False)

        if not text_val and not file_bytes:
            return web.json_response({"ok": False, "error": "Bo'sh xabar"}, status=400)

        sender_id = 0
        if init_data_raw:
            try:
                parsed = safe_parse_webapp_init_data(token=config.bot_token, init_data=init_data_raw)
                if parsed.user:
                    sender_id = int(parsed.user.id)
            except Exception:
                sender_id = 0

        if sender_id > 0:
            sender_tag = hash_sender(sender_id)
        else:
            ip = request.headers.get("X-Forwarded-For", request.remote or "anon").split(",")[0].strip()
            sender_tag = hashlib.sha256(f"tafakkur_web_{ip}".encode("utf-8")).hexdigest()[:6].upper()

        if await db.is_tag_blocked(sender_tag):
            return web.json_response({"ok": True})

        media_type = "text"
        if file_bytes:
            if file_ct.startswith("image/"):
                media_type = "photo"
            elif file_ct.startswith("video/"):
                media_type = "video"
            else:
                media_type = "document"

        msg_id, _ = await db.save_anon_message(
            sender_id=sender_id,
            secret_text=text_val,
            source_label="👻 Izsiz Oyna",
            media_type=media_type,
            media_file_id="",
        )
        # Agar web IP tag ishlatilgan bo'lsa, uni saqlab qo'yamiz
        owner_ids = await db.get_all_owner_ids()
        header = (
            f"🕵️‍♂️ <b>Yangi Maxfiy Xabar #{msg_id}</b>\n"
            f"🏷 Kod: <code>#{sender_tag}</code>  |  📍 👻 Izsiz Oyna\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
        )
        kb = owner_moderation_keyboard(
            msg_id, sender_tag, can_reply=(sender_id > 0), published=False
        )

        uploaded_fid = ""
        for oid in owner_ids:
            if oid <= 0 or (sender_id > 0 and oid == sender_id):
                continue
            try:
                if file_bytes:
                    inp = uploaded_fid or BufferedInputFile(file_bytes, filename=file_name or "file")
                    if media_type == "photo":
                        sent = await bot.send_photo(
                            oid, inp, caption=(header + html.escape(text_val))[:1024], reply_markup=kb
                        )
                        if sent.photo:
                            uploaded_fid = sent.photo[-1].file_id
                    elif media_type == "video":
                        sent = await bot.send_video(
                            oid, inp, caption=(header + html.escape(text_val))[:1024], reply_markup=kb
                        )
                        if sent.video:
                            uploaded_fid = sent.video.file_id
                    else:
                        sent = await bot.send_document(
                            oid, inp, caption=(header + html.escape(text_val))[:1024], reply_markup=kb
                        )
                        if sent.document:
                            uploaded_fid = sent.document.file_id
                else:
                    await bot.send_message(
                        oid, header + html.escape(text_val), reply_markup=kb
                    )
                await db.mark_delivered(msg_id, oid)
            except Exception as exc:
                logger.warning("Ghost oyna yuborish xatosi (%s): %s", oid, exc)

        return web.json_response({"ok": True})

    app = web.Application(client_max_size=35 * 1024 * 1024)
    app.router.add_get("/", handle_index)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/api/send", handle_api_send)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info("Ghost Mini App server ishga tushdi: 0.0.0.0:%s (public=%s)", port, get_public_webapp_url() or "yo'q")
    return runner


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

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp["config"] = config
    dp["db"] = db
    dp.include_router(router)

    await start_ghost_web_server(bot, db, config)

    webapp_url = get_public_webapp_url()
    if webapp_url:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="👻 Yozish",
                    web_app=WebAppInfo(url=webapp_url),
                )
            )
        except Exception as exc:
            logger.warning("MenuButtonWebApp o'rnatish xatosi: %s", exc)
    else:
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        except Exception:
            pass

    await bot.set_my_commands(
        [
            BotCommand(command="panel", description="👑 Egalar boshqaruv paneli"),
        ]
    )
    me = await bot.get_me()
    uname = me.username or "tafakkurananymos_bot"

    try:
        await bot.set_my_short_description(
            short_description="👻 Tafakkur Anonymous — 100% izsiz maxfiy xabarlar."
        )
        desc_extra = (
            "\n\n👻 Eng zo'r usul: pastki chap burchakdagi «👻 Yozish» oynasini bosing — chatda hatto 0.001 soniyaga ham yozuv chiqmaydi!"
            if webapp_url
            else ""
        )
        await bot.set_my_description(
            description=(
                "👻 Tafakkur Anonymous!\n\n"
                "✍️ Xabaringizni yozib yuboring — chatda hech qanday xabar ham, javob pufakchasi ham qolmaydi (100% izsiz va ko'rinmas)!"
                + desc_extra
            )
        )
    except Exception as exc:
        logger.debug("Profil tavsifini o'rnatish o'tkazildi: %s", exc)

    logger.info(
        "Tafakkur Anonymous Ghost v2 ishga tushdi: @%s (ID: %s | Egalar: %s | WebApp: %s)",
        uname,
        me.id,
        ", ".join("@" + u for u in config.owner_usernames),
        webapp_url or "off",
    )
    await bot.delete_webhook(drop_pending_updates=False)

    while True:
        try:
            await dp.start_polling(
                bot,
                allowed_updates=["message", "callback_query", "inline_query"],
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
