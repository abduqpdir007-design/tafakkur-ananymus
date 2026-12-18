import asyncio
import html
import logging
import sys
from typing import Any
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
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    MessageOriginChannel,
    User,
)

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


def owner_moderation_keyboard(msg_id: int, sender_tag: str, published: bool = False) -> InlineKeyboardMarkup:
    pub_label = "✅ Kanalga chiqarilgan" if published else "📢 Kanal/Guruhga anonim chiqarish"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💬 Anonim javob yozish", callback_data=f"rep:{msg_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=pub_label, callback_data=f"pub:{msg_id}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🚫 Bloklash (#{sender_tag})",
                    callback_data=f"blk:{sender_tag}",
                ),
                InlineKeyboardButton(
                    text="🗑 O'chirish",
                    callback_data="own:del_msg",
                ),
            ],
        ]
    )


def locked_whisper_keyboard(msg_id: int, target_label: str, bot_username: str = "") -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=f"👁 Xabarni o'qish (Faqat {target_label})",
                callback_data=f"read_sec:{msg_id}",
            )
        ]
    ]
    if bot_username:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🕵️‍♂️ Ko'rinmas anonim yozish",
                    url=f"https://t.me/{bot_username}?start=anon",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def owner_panel_keyboard(channel_id: str) -> InlineKeyboardMarkup:
    ch_txt = "🔄 E'lon kanalini almashtirish" if channel_id else "📢 Anonim e'lon kanali/guruhini ulash"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="👥 Ulangan egalar / Akkaunt qo'shish", callback_data="own:owners")],
            [InlineKeyboardButton(text=ch_txt, callback_data="own:set_ch")],
            [
                InlineKeyboardButton(text="📊 Statistika", callback_data="own:stats"),
                InlineKeyboardButton(text="🗑 Panelni yashirish", callback_data="own:del_msg"),
            ],
        ]
    )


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
) -> bool:
    header = (
        f"🕵️‍♂️ <b>Yangi Maxfiy Xabar #{msg_id}</b>\n"
        f"🏷 Kod: <code>#{sender_tag}</code>  |  📍 {html.escape(source_label)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
    )
    kb = owner_moderation_keyboard(msg_id, sender_tag, published=published)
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
    """
    Xabarni barcha ulangan egalarga (@Muso_Mirhamidov va @Abduqodir12345678 / 8316676735)
    darhol (srazu) yetkazadi! Yuboruvchining o'z chatida xabar ko'rinib qolmasligi uchun
    sender_id != owner_id tekshiriladi.
    """
    owner_ids = await db.get_all_owner_ids()
    delivered_count = 0
    for oid in owner_ids:
        if oid <= 0 or oid == sender_id:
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

    owner_lines: list[str] = []
    for o in owners:
        u_disp = f"@{html.escape(o['username'])}" if o["username"] else f"ID: <code>{o['user_id']}</code>"
        if o["user_id"] > 0:
            owner_lines.append(f"  ✅ {u_disp} — <b>ulangan (srazu tushadi)</b>")
        else:
            owner_lines.append(f"  ⏳ {u_disp} — <i>botga 1 marta START bosishi kutilmoqda</i>")

    owners_block = "\n".join(owner_lines) if owner_lines else "  ⏳ Hali hech kim ulanmagan"
    return (
        "👑 <b>Tafakkur Anonymous — Maxfiy Boshqaruv Paneli</b>\n\n"
        "⚡️ <b>Ko'rinmas rejim YOQILGAN:</b>\n"
        "• Botga yoki guruhga kimdir xabar yozishi bilan, yozilgan xabar <b>0.05 soniyada bot chatidan o'chib ketadi</b> (chatda hech narsa ko'rinmaydi)!\n"
        "• Xabar shu zahoti (<b>srazu</b>) quyidagi ulangan akkauntlarga tushadi:\n"
        f"{owners_block}\n\n"
        f"🔗 <b>Tarqatish uchun anonim havola:</b>\n"
        f"<code>https://t.me/{uname}?start=anon</code>\n\n"
        f"🔑 <b>Yangi egaga ulash (1-bosishli maxfiy silka):</b>\n"
        f"<code>https://t.me/{uname}?start={config.owner_claim_key}</code>\n\n"
        f"📢 <b>E'lon kanali/guruhi:</b> <b>{html.escape(ch_title)}</b>\n"
        f"📨 Jami xabarlar: <b>{stats['total']} ta</b> ({stats['senders']} kishidan)\n\n"
        "💡 <i>Izoh: Agar o'zingiz ham bot ichida oddiy xabar yozib yuborsangiz, xabaringiz shu zahoti botdan o'chib, narigi ulangan akkauntga (@Muso_Mirhamidov) srazu tushadi! Panelni ochish uchun /panel bosing.</i>"
    )


# ==================== 1. /START, /PANEL VA OWNER ULASH ====================
@router.message(CommandStart(), F.chat.type == "private")
async def cmd_start_private(
    message: Message,
    command: CommandObject,
    bot: Bot,
    db: AnonDatabase,
    config: Config,
    state: FSMContext,
) -> None:
    await state.clear()
    await _safe_delete(message)
    await _clear_saved_prompt(bot, db, message.chat.id)

    arg = (command.args or "").strip()
    if arg and arg == config.owner_claim_key and message.from_user:
        await db.register_owner(
            message.from_user.id,
            message.from_user.username or "",
            message.from_user.full_name or "",
        )

    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)
    if is_own:
        ch_id = await db.get_setting("publish_chat_id", "")
        txt = await _render_owner_panel_text(bot, db, config)
        await bot.send_message(
            chat_id=message.chat.id,
            text=txt,
            reply_markup=owner_panel_keyboard(ch_id),
        )
        return

    # Oddiy foydalanuvchi uchun qisqa ko'rsatma chiqadi va xabar yozishi bilan (yoki 15s da) o'zi o'chib ketadi!
    prompt = await bot.send_message(
        chat_id=message.chat.id,
        text=(
            "🕵️‍♂️ <b>Tafakkur Anonymous</b>\n\n"
            "✍️ Xabaringizni hoziroq yozib yuboring (<i>matn, rasm, video yoki ovoz</i>).\n"
            "🔒 Yuborgan zahotingiz xabar <b>bu chatdan darhol o'chib ketadi</b> (ekraningizda hech narsa qolmaydi) va to'g'ri manzilga maxfiy tushadi!"
        ),
    )
    await db.save_last_prompt(message.chat.id, prompt.message_id)
    asyncio.create_task(_delete_later(prompt, delay=20.0))


@router.message(Command("panel", "admin"), F.chat.type == "private")
async def cmd_owner_panel(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    await state.clear()
    await _safe_delete(message)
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
    await callback.answer("Yashirildi ✅")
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
            "Qo'shmoqchi bo'lgan akkauntning <code>@username</code> ini yoki Telegram ID raqamini yozing "
            "(masalan: <code>@Muso_Mirhamidov</code>):\n"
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
        text=f"✅ {label} qabul qiluvchilar ro'yxatiga qo'shildi! O'sha akkaunt botga 1 marta <b>START</b> bosishi bilan xabarlar srazu unga ham tushadi.",
    )
    asyncio.create_task(_delete_later(ack, delay=5.0))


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
            "📢 <b>TDPUanonymous uslubida anonim e'lonlar chiqadigan Kanal yoki Guruhni ulash:</b>\n\n"
            "1️⃣ Avval botni o'sha kanal yoki guruhga <b>Admin</b> qiling.\n"
            "2️⃣ Kanaldan bitta xabarni shu yerga <b>Forward</b> qiling yoki kanalning <code>@username</code> / ID raqamini yozing:\n"
            "<i>(Bekor qilish uchun /panel bosing)</i>"
        )
        await db.save_last_prompt(callback.message.chat.id, p.message_id)


@router.message(LinkChannelSG.waiting_channel, F.chat.type == "private")
async def step_save_publish_channel(
    message: Message, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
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
            await _safe_delete(message)
            err = await bot.send_message(
                chat_id=message.chat.id,
                text=f"❌ Kanal/guruh topilmadi (bot Admin ekanini tekshiring): {html.escape(str(exc))}",
            )
            asyncio.create_task(_delete_later(err, delay=5.0))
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
        text=f"✅ <b>{html.escape(chat_title)}</b> (<code>{chat_id}</code>) ulandi!",
    )
    asyncio.create_task(_delete_later(ok_msg, delay=4.0))


# ==================== 2. OWNER JAVOB QAYTARISHI, BLOKLASH VA E'LON QILISHI ====================
@router.callback_query(F.data.startswith("rep:"))
async def cb_start_owner_reply(
    callback: CallbackQuery, bot: Bot, db: AnonDatabase, config: Config, state: FSMContext
) -> None:
    if not await check_and_sync_owner(callback.from_user, config, db, bot=bot):
        await callback.answer("⛔️ Faqat bot egalari javob yoza oladi!", show_alert=True)
        return
    msg_id = int(callback.data.split(":", 1)[1])
    row = await db.get_anon_message(msg_id)
    if not row:
        await callback.answer("Xabar topilmadi.", show_alert=True)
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
    if not await check_and_sync_owner(message.from_user, config, db, bot=bot):
        return
    data = await state.get_data()
    await state.clear()
    await _clear_saved_prompt(bot, db, message.chat.id)
    msg_id = int(data.get("reply_msg_id") or 0)
    row = await db.get_anon_message(msg_id)
    if not row:
        await _safe_delete(message)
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
        await _safe_delete(message)
        ack = await bot.send_message(
            chat_id=message.chat.id,
            text=f"✅ Javobingiz <code>#{row['sender_tag']}</code> yuboruvchiga yetkazildi!",
        )
        asyncio.create_task(_delete_later(ack, delay=2.5))
    except Exception as exc:
        await _safe_delete(message)
        err = await bot.send_message(
            chat_id=message.chat.id,
            text=f"❌ Yuboruvchiga javob yetib bormadi: {html.escape(str(exc))}",
        )
        asyncio.create_task(_delete_later(err, delay=4.0))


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
    post_text = (
        f"🕵️‍♂️ <b>Tafakkur Anonymous #{msg_id}</b>\n\n"
        f"{html.escape(row['secret_text'])}\n\n"
        f"✉️ <a href='https://t.me/{uname}?start=anon'>Anonim xabar yuborish</a>"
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
                    reply_markup=owner_moderation_keyboard(msg_id, row["sender_tag"], published=True)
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


# ==================== 3. INLINE / GURUH QULFLANGAN TUGMASI (FAQAT EGALAR UCHUN) ====================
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

    body = (row["secret_text"] or f"[{row['media_type']} xabar — bot lichkasiga yuborildi]").strip()
    popup = f"🔐 Xabar #{msg_id} (#{row['sender_tag']}):\n\n{body}"
    if len(popup) > 195:
        popup = popup[:170] + "...\n(To'liq matn bot lichkasida!)"
    await callback.answer(popup, show_alert=True)


# ==================== 4. GURUH CHATIDA YOZILGANDA DARHOL O'CHIRIB SRAZU EGALARGA TASHLASH ====================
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
    labels = {
        "silent": "👻 <b>100% Ko'rinmas rejim:</b> Guruhga yozilgan xabarlar darhol o'chadi, guruhda hech narsa ko'rinmaydi va srazu egalar lichkasiga tushadi!",
        "whisper": "🔐 <b>Qulflangan tugma rejimi:</b> Guruhga yozilgan xabarlar o'chib, faqat egalar ocha oladigan tugma chiqadi.",
        "command": "🔓 <b>Oddiy rejim:</b> Faqat <code>/anon xabar</code> deb yozilgan xabarlar yashiriladi.",
    }
    info = await bot.send_message(chat_id=message.chat.id, text=labels[nxt])
    asyncio.create_task(_delete_later(info, delay=4.0))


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

    # Agar @Muso_Mirhamidov yoki @Abduqodir12345678 guruhda ko'rinsa, ularning user_id sini darhol bazaga bog'lab olamiz
    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)
    if is_own:
        return

    mode = await db.get_group_mode(message.chat.id)
    raw_txt, media_type, media_fid = _extract_media_info(message)

    is_anon_cmd = raw_txt.lower().startswith("/anon")
    if mode == "command" and not is_anon_cmd:
        return

    if is_anon_cmd:
        parts = raw_txt.split(maxsplit=1)
        raw_txt = parts[1].strip() if len(parts) > 1 else ""

    if not raw_txt and media_type == "text":
        return

    tag = hash_sender(message.from_user.id)
    if await db.is_tag_blocked(tag):
        await _safe_delete(message)
        return

    # 1) Guruhdan asl xabarni darhol (0.05s) o'chiramiz — guruhda HECH KIM ko'rmaydi!
    deleted_ok = await _safe_delete(message)

    g_title = message.chat.title or "Guruh"
    source_lbl = f"Guruh: {g_title}"
    msg_id, sender_tag = await db.save_anon_message(
        sender_id=message.from_user.id,
        secret_text=raw_txt,
        source_label=source_lbl,
        media_type=media_type,
        media_file_id=media_fid,
    )

    # 2) SRAZU barcha ulangan egalar (@Muso_Mirhamidov va @Abduqodir12345678) lichkasiga tashlaymiz!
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

    # 3) Standart 'silent' rejimda guruhda umuman iz qolmaydi! Faqat 'whisper' tanlansa tugma qoladi.
    if mode == "whisper":
        me = await bot.get_me()
        uname = me.username or ""
        warn = "" if deleted_ok else "\n⚠️ <i>(Yashirish uchun botga Admin 'Delete messages' huquqini bering!)</i>"
        await bot.send_message(
            chat_id=message.chat.id,
            text=(
                f"🔐 <b>Tafakkur Anonymous — Maxfiy xabar #{msg_id}</b>\n"
                f"Ushbu xabar yashirildi.{warn}"
            ),
            reply_markup=locked_whisper_keyboard(msg_id, f"@{config.primary_target_username}", uname),
        )


# ==================== 5. BOT LICHKASIGA YOZILGAN XABARLAR (DARHOL O'CHIRIB SRAZU YETKAZISH!) ====================
@router.message(F.chat.type == "private")
async def handle_private_anonymous_message(
    message: Message, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    if not message.from_user or message.from_user.is_bot:
        return

    is_own = await check_and_sync_owner(message.from_user, config, db, bot=bot)

    raw_txt, media_type, media_fid = _extract_media_info(message)

    # 1) Yozilgan xabarni SHU ZAHOTI bot chatidan o'chiramiz — telegram botda umuman ko'rinib qolmaydi!
    await _safe_delete(message)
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

    # 2) SRAZU ulangan egalar (@Muso_Mirhamidov va @Abduqodir12345678 / 8316676735) akkauntiga tushiramiz!
    delivered_count = await deliver_to_all_owners(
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

    # 3) Qisqa 1.8 soniyalik bildirishnoma ko'rsatib, uni ham o'chirib tashlaymiz — bot chat bo'm-bo'sh va toza qoladi!
    if is_own:
        if delivered_count > 0:
            toast = await bot.send_message(
                chat_id=message.chat.id,
                text=f"⚡️ Botdan yashirildi va srazu <b>@{html.escape(config.primary_target_username)}</b> ga yetkazildi!",
            )
        else:
            toast = await bot.send_message(
                chat_id=message.chat.id,
                text=(
                    f"⚡️ Botdan yashirildi va navbatga tushdi!\n"
                    f"<i>(@{html.escape(config.primary_target_username)} botga 1 marta START bosishi bilan srazu tushadi)</i>"
                ),
            )
        asyncio.create_task(_delete_later(toast, delay=2.5))
    else:
        toast = await bot.send_message(
            chat_id=message.chat.id,
            text="✅ Maxfiy yetkazildi!",
        )
        asyncio.create_task(_delete_later(toast, delay=1.6))


# ==================== 6. INLINE MAXFIY XABAR (@tafakkurananymos_bot maxfiy gap...) ====================
@router.inline_query()
async def handle_inline_whisper(
    inline_query: InlineQuery, bot: Bot, db: AnonDatabase, config: Config
) -> None:
    await check_and_sync_owner(inline_query.from_user, config, db, bot=bot)
    txt = (inline_query.query or "").strip()
    if not txt:
        await inline_query.answer(
            [],
            switch_pm_text="🕵️‍♂️ Ko'rinmas maxfiy xabar yozish",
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
        title=f"🔐 Faqat @{config.primary_target_username} uchun maxfiy xabar yuborish",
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

    await bot.set_my_commands(
        [
            BotCommand(command="start", description="🕵️‍♂️ Maxfiy xabar yuborish"),
            BotCommand(command="panel", description="👑 Egalar boshqaruv paneli"),
        ]
    )
    me = await bot.get_me()
    uname = me.username or "tafakkurananymos_bot"

    try:
        await bot.set_my_short_description(
            short_description="🕵️‍♂️ Tafakkur Anonymous — Yozilgan xabar chatda ko'rinmaydi va srazu maxfiy manzilga tushadi."
        )
        await bot.set_my_description(
            description=(
                "🕵️‍♂️ Tafakkur Anonymous rasmiy boti!\n\n"
                "⚡️ Bu yerga yozilgan barcha matn, rasm, video va ovozli xabarlar shu zahoti chatdan o'chib ketadi "
                "(ekraningizda ko'rinib qolmaydi) va srazu maxfiy qabul qiluvchiga yetkaziladi.\n\n"
                "👇 Boshlash uchun «START / BOSHLASH» tugmasini bosing!"
            )
        )
    except Exception as exc:
        logger.debug("Profil tavsifini o'rnatish o'tkazildi: %s", exc)

    logger.info(
        "Tafakkur Anonymous ishga tushdi: @%s (ID: %s | Egalar: %s | Pre-seeded IDs: %s)",
        uname,
        me.id,
        ", ".join("@" + u for u in config.owner_usernames),
        config.owner_ids,
    )
    # drop_pending_updates=False — bot yopiqligida yozilgan /start va xabarlarni ham yo'qotmasdan srazu qayta ishlaydi!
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
