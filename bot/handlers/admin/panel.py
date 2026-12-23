from __future__ import annotations

import asyncio
from html import escape as html_escape
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

from aiogram import Bot, F, Router, types
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from loguru import logger
from sqlalchemy import distinct, func, select, update

from bot.config import is_admin_user, settings
from bot.db.crud import (
    get_all_users,
    get_setting,
    get_system_stats,
    set_setting,
)
from bot.db.database import AsyncSessionLocal
from bot.db.models import Subscription, User
from bot.keyboards.user_kb import cancel_kb, main_menu_kb
from bot.services.pasarguard import panel
from bot.services.stats import (
    format_stats_dashboard,
    get_comprehensive_stats,
    scan_blocked_users,
)
from bot.states.fsm import AdminBroadcastStates, AdminCardStates

router = Router(name="admin_panel")


def is_admin(user_id: int) -> bool:
    return is_admin_user(user_id)


@router.message(Command("admin"))
@router.message(F.text.in_({"👑 پنل مدیریت", "پنل مدیریت", "مدیریت", "ادمین", "ادمین پنل", "/admin"}))
@router.callback_query(F.data.in_({"admin:menu", "admin:back_to_menu"}))
async def admin_dashboard(update: types.Message | types.CallbackQuery, state: Optional[FSMContext] = None) -> None:
    user_id = update.from_user.id
    if not is_admin(user_id):
        if isinstance(update, types.CallbackQuery):
            await update.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    if state:
        await state.clear()

    async with AsyncSessionLocal() as session:
        maint = await get_setting(session, "MAINTENANCE_MODE", "false")
        card = await get_setting(session, "BANK_CARD", "5047061679003620")
        bank = await get_setting(session, "BANK_NAME", "شهر")
        card_holder = await get_setting(session, "CARD_HOLDER", "محمد امین خالقی")

    maint_fa = "🔴 فعال (ربات بسته)" if maint == "true" else "🟢 غیرفعال (ربات باز)"

    text = (
        "👑 <b>پنل مدیریت اختصاصی نت ملی³⁶⁹</b>\n\n"
        f"💳 شماره کارت فعال: <code>{card}</code> ({bank})\n"
        f"👤 دارنده حساب: <b>{card_holder}</b>\n"
        f"🛠 حالت تعمیرات: <b>{maint_fa}</b>\n\n"
        "یک بخش را جهت مدیریت انتخاب کنید:"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text="📊 آمار کلی ربات", callback_data="admin:stats"),
                types.InlineKeyboardButton(text="🛠 تغییر وضعیت تعمیرات", callback_data="admin:toggle_maint"),
            ],
            [
                types.InlineKeyboardButton(text="💳 تغییر شماره کارت بانکی", callback_data="admin:change_card"),
                types.InlineKeyboardButton(text="📢 ارسال پیام همگانی", callback_data="admin:broadcast"),
            ],
            [
                types.InlineKeyboardButton(text="🎁 مدیریت کدهای تخفیف", callback_data="admin:discounts"),
            ],
            [
                types.InlineKeyboardButton(text="🔙 بستن منو", callback_data="admin:close"),
            ],
        ]
    )

    if isinstance(update, types.CallbackQuery):
        try:
            await update.answer()
        except Exception:
            pass
        await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


# ══════════════════════════════════════════════════════════════
# Admin Stats & Metrics Engine
# ══════════════════════════════════════════════════════════════

def admin_stats_kb() -> types.InlineKeyboardMarkup:
    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text="🔄 بروزرسانی زنده آمار", callback_data="admin:stats:refresh"),
            ],
            [
                types.InlineKeyboardButton(text="🔍 بررسی کاربران بلاک‌کننده", callback_data="admin:stats:scan_blocked"),
            ],
            [
                types.InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back_to_menu"),
            ],
        ]
    )


@router.callback_query(F.data.in_({"admin:stats", "admin:stats:refresh"}))
async def show_admin_stats(callback: types.CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    is_refresh = callback.data == "admin:stats:refresh"
    if is_refresh:
        await callback.answer("🔄 در حال دریافت آمار زنده و محاسبه دقیق...")
    else:
        await callback.answer("📊 در حال بازخوانی اطلاعات سیستم...")

    async with AsyncSessionLocal() as session:
        stats = await get_comprehensive_stats(session, callback.bot)

    text = format_stats_dashboard(stats)
    markup = admin_stats_kb()

    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        if is_refresh:
            await callback.answer("✅ آمار و وضعیت سیستم با موفقیت بروزرسانی شد.")
    except Exception as exc:
        logger.debug(f"Stats edit notice: {exc}")


@router.callback_query(F.data == "admin:stats:scan_blocked")
async def admin_scan_blocked(callback: types.CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    await callback.answer("🔍 در حال بررسی نامحسوس وضعیت بلاک کاربران... لطفاً چند لحظه صبر کنید.")

    async with AsyncSessionLocal() as session:
        scanned, newly_blocked = await scan_blocked_users(callback.bot, session, limit=150)
        stats = await get_comprehensive_stats(session, callback.bot)

    text = format_stats_dashboard(stats)
    markup = admin_stats_kb()

    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass

    await callback.answer(
        f"✅ اسکن پایان یافت: {scanned} کاربر بررسی شدند و {newly_blocked} مورد بلاک جدید ثبت گردید.",
        show_alert=True,
    )


# ══════════════════════════════════════════════════════════════
# Maintenance Mode Toggle
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "admin:toggle_maint")
async def toggle_maintenance(callback: types.CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        return

    async with AsyncSessionLocal() as session:
        current = await get_setting(session, "MAINTENANCE_MODE", "false")
        new_val = "false" if current == "true" else "true"
        await set_setting(session, "MAINTENANCE_MODE", new_val)

    status_str = "🔴 فعال (دسترسی کاربران قطع شد)" if new_val == "true" else "🟢 غیرفعال (ربات برای همه در دسترس است)"
    await callback.answer(f"حالت تعمیرات: {status_str}", show_alert=True)
    await admin_dashboard(callback, None)


# ══════════════════════════════════════════════════════════════
# Change Bank Card
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "admin:change_card")
async def ask_new_card(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return

    await state.set_state(AdminCardStates.waiting_card_number)
    await callback.message.edit_text(
        "💳 <b>تغییر شماره کارت بانکی:</b>\n\n"
        "لطفاً شماره کارت ۱۶ رقمی جدید را ارسال فرمایید (ارقام انگلیسی یا بدون خط فاصله):",
        parse_mode="HTML",
        reply_markup=cancel_kb(),
    )


@router.message(AdminCardStates.waiting_card_number, F.text)
async def process_card_number(message: types.Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return

    card = "".join(c for c in message.text if c.isdigit())
    if len(card) != 16:
        await message.answer("❌ شماره کارت باید دقیقاً ۱۶ رقم باشد. دوباره ارسال کنید:")
        return

    await state.update_data(new_card=card)
    await state.set_state(AdminCardStates.waiting_bank_name)
    await message.answer("🏦 اکنون نام بانک را وارد فرمایید (مثال: شهر یا ملت):")


@router.message(AdminCardStates.waiting_bank_name, F.text)
async def process_bank_name(message: types.Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return

    bank = message.text.strip()
    await state.update_data(new_bank=bank)
    await state.set_state(AdminCardStates.waiting_card_holder)
    await message.answer("👤 اکنون نام دارنده حساب را وارد فرمایید (مثال: محمد امین خالقی):")


@router.message(AdminCardStates.waiting_card_holder, F.text)
async def process_card_holder(message: types.Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return

    card_holder = message.text.strip()
    data = await state.get_data()
    card = data.get("new_card")
    bank = data.get("new_bank")

    async with AsyncSessionLocal() as session:
        await set_setting(session, "BANK_CARD", card)
        await set_setting(session, "BANK_NAME", bank)
        await set_setting(session, "CARD_HOLDER", card_holder)

    await state.clear()
    await message.answer(
        f"✅ <b>مشخصات بانکی با موفقیت بروزرسانی گردید!</b>\n\n"
        f"💳 شماره کارت: <code>{card}</code>\n"
        f"🏦 بانک: <b>{bank}</b>\n"
        f"👤 به نام: <b>{card_holder}</b>",
        parse_mode="HTML",
    )


# ══════════════════════════════════════════════════════════════
# AAA Professional Broadcast Engine
# ══════════════════════════════════════════════════════════════

def clean_btn_url(raw_url: str) -> str:
    url = raw_url.strip(" \t\r\n\u200c\u200d\u200e\u200f\ufeff")
    if url.startswith("@"):
        return f"https://t.me/{url[1:]}"
    if url.startswith("t.me/"):
        return f"https://{url}"
    if not url.startswith(("http://", "https://", "tg://")):
        return f"https://{url}"
    return url


def is_valid_btn_url(url: str) -> bool:
    try:
        if not url or any(ch.isspace() for ch in url):
            return False
        p = urlparse(url)
        if p.scheme in ("http", "https"):
            return bool(p.netloc and "." in p.netloc)
        if p.scheme == "tg":
            return bool(p.netloc)
        return False
    except Exception:
        return False


def parse_single_btn(part: str) -> Optional[types.InlineKeyboardButton]:
    part = part.strip(" \t\r\n\u200c\u200d\u200e\u200f\ufeff")
    if not part:
        return None

    # 1. Markdown syntax: [Label](URL)
    m = re.match(r"^\[(.*?)\]\((.*?)\)$", part)
    if m:
        lbl = m.group(1).strip()
        u = clean_btn_url(m.group(2).strip())
        if lbl and is_valid_btn_url(u):
            return types.InlineKeyboardButton(text=lbl, url=u)

    # 2. Delimiter split with regex so that '+' inside URLs (e.g. t.me/+hash) is NEVER matched
    delim_patterns = [
        r"\s*[\+\-\:\=]\s*(?=(?:https?:\/\/|tg:\/\/|t\.me\/|@|[a-zA-Z0-9\-_]+\.[a-zA-Z]{2,}))",
        r"\s+[\+\-\:\=]\s+",
        r"\s*[\+\-\:\=]\s*",
    ]
    for dp in delim_patterns:
        splits = re.split(dp, part, maxsplit=1)
        if len(splits) == 2:
            lbl = splits[0].strip()
            u = clean_btn_url(splits[1].strip())
            if lbl and is_valid_btn_url(u):
                return types.InlineKeyboardButton(text=lbl, url=u)

    # 3. Fallback: find URL anywhere inside part
    url_m = re.search(r"(https?://\S+|tg://\S+|t\.me/\S+|@[\w\d_]+)", part)
    if url_m:
        lbl = part[:url_m.start()].strip(" \t\n-+:=|")
        u = clean_btn_url(url_m.group(0))
        if lbl and is_valid_btn_url(u):
            return types.InlineKeyboardButton(text=lbl, url=u)

    return None


def parse_inline_buttons(text: str) -> Optional[types.InlineKeyboardMarkup]:
    """
    Parses admin input into an InlineKeyboardMarkup.
    Supports single or multiple buttons per row using '|'.
    Handles @channels, markdown [title](url), and '+' inside private invite links cleanly.
    """
    if not text:
        return None
    rows = []
    lines = [l.strip() for l in text.strip().split("\n") if l.strip()]
    for line in lines:
        row = []
        btn_parts = [p.strip() for p in line.split("|") if p.strip()]
        for part in btn_parts:
            btn = parse_single_btn(part)
            if btn:
                row.append(btn)

        if row:
            rows.append(row)

    return types.InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


PRESET_BROADCAST_BUTTONS = [
    {
        "id": "buy",
        "btn_text": "🚀 خرید سرویس جدید",
        "param": "buy",
        "direct_url": None,
    },
    {
        "id": "services",
        "btn_text": "📱 سرویس‌های من",
        "param": "services",
        "direct_url": None,
    },
    {
        "id": "guide",
        "btn_text": "💡 آموزش استفاده",
        "param": "guide",
        "direct_url": None,
    },
    {
        "id": "start",
        "btn_text": "🔄 راه‌اندازی و شروع ربات",
        "param": "start",
        "direct_url": None,
    },
    {
        "id": "support",
        "btn_text": "👨‍💻 پشتیبانی آنلاین",
        "param": None,
        "direct_url": "https://t.me/AMIN_4918",
    },
    {
        "id": "channel",
        "btn_text": "📢 کانال تلگرام",
        "param": None,
        "direct_url": "https://t.me/Netmeli_369",
    },
]


def get_preset_url(preset: dict, bot_username: str = "Netmeli369bot") -> str:
    if preset.get("direct_url"):
        return preset["direct_url"]
    param = preset.get("param", "start")
    return f"https://t.me/{bot_username}?start={param}"


def build_preset_selection_markup(selected_ids: set[str]) -> types.InlineKeyboardMarkup:
    keyboard: list[list[types.InlineKeyboardButton]] = []

    for item in PRESET_BROADCAST_BUTTONS:
        pid = item["id"]
        is_sel = pid in selected_ids
        icon = "✅" if is_sel else "➕"
        btn_label = f"{icon} {item['btn_text']}"
        keyboard.append([
            types.InlineKeyboardButton(
                text=btn_label,
                callback_data=f"bcast:preset:toggle:{pid}",
            )
        ])

    keyboard.append([
        types.InlineKeyboardButton(text="✨ انتخاب همه", callback_data="bcast:preset:all"),
        types.InlineKeyboardButton(text="🗑 حذف همه دکمه‌ها", callback_data="bcast:preset:clear"),
    ])

    count_sel = len(selected_ids)
    done_label = f"👁 مشاهده پیش‌نمایش و تایید ({count_sel} دکمه) ⬅️" if count_sel > 0 else "👁 مشاهده پیش‌نمایش (بدون دکمه) ⬅️"
    keyboard.append([
        types.InlineKeyboardButton(text=done_label, callback_data="bcast:preset:done")
    ])

    keyboard.append([
        types.InlineKeyboardButton(text="✍️ دکمه دستی", callback_data="bcast:preset:manual"),
        types.InlineKeyboardButton(text="❌ انصراف", callback_data="bcast:cancel"),
    ])

    return types.InlineKeyboardMarkup(inline_keyboard=keyboard)


def compile_broadcast_keyboard(
    selected_preset_ids: list[str],
    bot_username: str = "Netmeli369bot",
    custom_raw: Optional[str] = None,
) -> Optional[types.InlineKeyboardMarkup]:
    rows: list[list[types.InlineKeyboardButton]] = []
    presets_map = {p["id"]: p for p in PRESET_BROADCAST_BUTTONS}

    # 1. Row 1: buy (Primary CTA)
    if "buy" in selected_preset_ids:
        rows.append([types.InlineKeyboardButton(
            text=presets_map["buy"]["btn_text"],
            url=get_preset_url(presets_map["buy"], bot_username),
        )])

    # 2. Row 2: services & guide (paired together)
    row_sg = []
    if "services" in selected_preset_ids:
        row_sg.append(types.InlineKeyboardButton(
            text=presets_map["services"]["btn_text"],
            url=get_preset_url(presets_map["services"], bot_username),
        ))
    if "guide" in selected_preset_ids:
        row_sg.append(types.InlineKeyboardButton(
            text=presets_map["guide"]["btn_text"],
            url=get_preset_url(presets_map["guide"], bot_username),
        ))
    if row_sg:
        rows.append(row_sg)

    # 3. Row 3: start
    if "start" in selected_preset_ids:
        rows.append([types.InlineKeyboardButton(
            text=presets_map["start"]["btn_text"],
            url=get_preset_url(presets_map["start"], bot_username),
        )])

    # 4. Row 4: support (and optional channel if configured)
    row_sc = []
    if "support" in selected_preset_ids and "support" in presets_map:
        row_sc.append(types.InlineKeyboardButton(
            text=presets_map["support"]["btn_text"],
            url=get_preset_url(presets_map["support"], bot_username),
        ))
    if "channel" in selected_preset_ids and "channel" in presets_map:
        row_sc.append(types.InlineKeyboardButton(
            text=presets_map["channel"]["btn_text"],
            url=get_preset_url(presets_map["channel"], bot_username),
        ))
    if row_sc:
        rows.append(row_sc)

    # 5. Append any custom manual buttons
    if custom_raw:
        custom_kb = parse_inline_buttons(custom_raw)
        if custom_kb and custom_kb.inline_keyboard:
            rows.extend(custom_kb.inline_keyboard)

    return types.InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def send_broadcast_message(
    bot: Bot,
    chat_id: int,
    content_chat_id: Optional[int],
    content_msg_id: Optional[int],
    reply_markup: Optional[types.InlineKeyboardMarkup],
    msg_type: str = "text",
    text_content: str = "",
    file_id: Optional[str] = None,
    entities: Optional[list[types.MessageEntity]] = None,
) -> Any:
    """Delivers broadcast via copy_message and falls back to direct send with parse_mode=None."""
    # 1. Primary engine: copy_message (preserves original format, forward info, etc.)
    if isinstance(content_chat_id, int) and isinstance(content_msg_id, int):
        try:
            return await bot.copy_message(
                chat_id=chat_id,
                from_chat_id=content_chat_id,
                message_id=content_msg_id,
                reply_markup=reply_markup,
            )
        except (TelegramRetryAfter, TelegramForbiddenError):
            raise
        except Exception as exc:
            logger.debug(f"copy_message failed: {exc}, falling back to direct send")

    # 2. Fallback to direct sending using saved file_id / text
    cap = text_content or None
    cap_ents = entities if cap else None
    if msg_type == "text" or (not file_id and text_content):
        return await bot.send_message(
            chat_id=chat_id,
            text=text_content or "📢 پیام همگانی",
            parse_mode=None,
            entities=entities,
            reply_markup=reply_markup,
        )
    if msg_type == "photo" and file_id:
        return await bot.send_photo(
            chat_id=chat_id,
            photo=file_id,
            caption=cap,
            parse_mode=None,
            caption_entities=cap_ents,
            reply_markup=reply_markup,
        )
    if msg_type == "video" and file_id:
        return await bot.send_video(
            chat_id=chat_id,
            video=file_id,
            caption=cap,
            parse_mode=None,
            caption_entities=cap_ents,
            reply_markup=reply_markup,
        )
    if msg_type == "video_note" and file_id:
        return await bot.send_video_note(
            chat_id=chat_id,
            video_note=file_id,
            reply_markup=reply_markup,
        )
    if msg_type == "animation" and file_id:
        return await bot.send_animation(
            chat_id=chat_id,
            animation=file_id,
            caption=cap,
            parse_mode=None,
            caption_entities=cap_ents,
            reply_markup=reply_markup,
        )
    if msg_type == "document" and file_id:
        return await bot.send_document(
            chat_id=chat_id,
            document=file_id,
            caption=cap,
            parse_mode=None,
            caption_entities=cap_ents,
            reply_markup=reply_markup,
        )
    if msg_type == "voice" and file_id:
        return await bot.send_voice(
            chat_id=chat_id,
            voice=file_id,
            caption=cap,
            parse_mode=None,
            caption_entities=cap_ents,
            reply_markup=reply_markup,
        )
    if msg_type == "audio" and file_id:
        return await bot.send_audio(
            chat_id=chat_id,
            audio=file_id,
            caption=cap,
            parse_mode=None,
            caption_entities=cap_ents,
            reply_markup=reply_markup,
        )
    if msg_type == "sticker" and file_id:
        return await bot.send_sticker(
            chat_id=chat_id,
            sticker=file_id,
            reply_markup=reply_markup,
        )
    raise RuntimeError("محتوای پیام جهت ارسال یافت نشد.")


@router.callback_query(F.data == "admin:broadcast")
async def start_broadcast(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return

    try:
        await callback.answer()
    except Exception:
        pass
    await state.clear()
    await state.set_state(AdminBroadcastStates.choosing_target)

    async with AsyncSessionLocal() as session:
        count_all = await session.scalar(
            select(func.count(User.telegram_id)).where(
                User.is_banned == False,
                User.is_blocked == False,
            )
        ) or 0
        count_buyers = await session.scalar(
            select(func.count(distinct(Subscription.user_id)))
            .join(User, User.telegram_id == Subscription.user_id)
            .where(
                Subscription.status != "deleted",
                User.is_banned == False,
                User.is_blocked == False,
            )
        ) or 0
        count_free = max(0, count_all - count_buyers)

    text = (
        "📢 <b>سامانه هوشمند ارسال پیام همگانی نت ملی³⁶⁹ (AAA)</b>\n\n"
        "لطفاً دسته <b>مخاطبان هدف</b> خود را انتخاب فرمایید:\n\n"
        f"▫️ 👥 <b>همه کاربران فعال:</b> {count_all:,} نفر\n"
        f"▫️ 💎 <b>فقط مشترکین و خریداران:</b> {count_buyers:,} نفر\n"
        f"▫️ 🎁 <b>فقط کاربران عادی (بدون سرویس):</b> {count_free:,} نفر\n\n"
        "یک گروه را جهت ارسال پیام انتخاب نمایید:"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=f"👥 همه کاربران فعال ({count_all:,} نفر)",
                    callback_data="bcast:tgt:all",
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=f"💎 فقط خریداران ({count_buyers:,} نفر)",
                    callback_data="bcast:tgt:buyers",
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=f"🎁 کاربران بدون سرویس ({count_free:,} نفر)",
                    callback_data="bcast:tgt:free",
                )
            ],
            [
                types.InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back_to_menu")
            ],
        ]
    )

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(AdminBroadcastStates.choosing_target, F.data.startswith("bcast:tgt:"))
async def on_broadcast_target_chosen(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return

    target = callback.data.split(":")[2]
    target_names = {
        "all": "👥 همه کاربران فعال",
        "buyers": "💎 فقط خریداران و مشترکین",
        "free": "🎁 فقط کاربران عادی و بدون سرویس",
    }
    target_title = target_names.get(target, "همه کاربران")

    await state.update_data(target=target, target_title=target_title)
    await state.set_state(AdminBroadcastStates.waiting_message)

    text = (
        f"🎯 <b>مخاطب انتخاب‌شده: {target_title}</b>\n\n"
        "اکنون پیام خود را در هر قالبی که مایلید ارسال یا فوروارد فرمایید:\n\n"
        "• 💬 <b>متن ساده یا فرمت‌دار (HTML / لینک دار / اموجی)</b>\n"
        "• 🖼 <b>عکس، ویدیو، گیف، ویس، استیکر یا آهنگ</b> (همراه با کپشن)\n"
        "• 📁 <b>فایل یا داکیومنت</b>\n"
        "• 🔄 <b>فوروارد مستقیم از کانال یا گروه دیگر</b>\n\n"
        "<i>(پیام تا قبل از تایید نهایی شما به هیچ کاربری ارسال نخواهد شد)</i>"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text="❌ انصراف و بازگشت", callback_data="bcast:cancel")]
        ]
    )

    try:
        await callback.answer()
    except Exception:
        pass
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


@router.message(AdminBroadcastStates.waiting_message)
async def on_broadcast_message_received(message: types.Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return

    msg_type = "text"
    text_content = message.text or message.caption or ""
    raw_entities = message.entities or message.caption_entities or []
    entities_data = [e.model_dump() for e in raw_entities]
    file_id = None

    if message.photo:
        msg_type = "photo"
        file_id = message.photo[-1].file_id
    elif message.video:
        msg_type = "video"
        file_id = message.video.file_id
    elif message.video_note:
        msg_type = "video_note"
        file_id = message.video_note.file_id
    elif message.animation:
        msg_type = "animation"
        file_id = message.animation.file_id
    elif message.document:
        msg_type = "document"
        file_id = message.document.file_id
    elif message.voice:
        msg_type = "voice"
        file_id = message.voice.file_id
    elif message.audio:
        msg_type = "audio"
        file_id = message.audio.file_id
    elif message.sticker:
        msg_type = "sticker"
        file_id = message.sticker.file_id

    default_selected = ["buy", "services", "guide", "start"]
    await state.update_data(
        content_chat_id=message.chat.id,
        content_msg_id=message.message_id,
        msg_type=msg_type,
        text_content=text_content,
        entities_data=entities_data,
        file_id=file_id,
        selected_presets=default_selected,
        custom_buttons_raw=None,
        buttons_raw=None,
        is_pin=False,
    )
    await show_preset_buttons_menu(message, state)


async def show_preset_buttons_menu(event: types.Message | types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    selected = set(data.get("selected_presets") or ["buy", "services", "guide", "start"])
    await state.update_data(selected_presets=list(selected))
    await state.set_state(AdminBroadcastStates.choosing_button_option)

    count_sel = len(selected)
    text = (
        "🔘 <b>تنظیم دکمه‌های شیشه‌ای زیر پیام همگانی:</b>\n\n"
        "روی هر دکمه بزنید تا فعال (✅) یا غیرفعال (➕) شود.\n"
        f"📊 <b>دکمه‌های انتخاب‌شده:</b> {count_sel} عدد\n\n"
        "▫️ <b>خرید اشتراک:</b> لینک مستقیم به مرحله خرید و انتخاب پلن\n"
        "▫️ <b>سرویس‌های من:</b> دسترسی سریع به کانفیگ‌ها و سرویس‌های کاربر\n"
        "▫️ <b>آموزش استفاده:</b> نمایش آموزش اتصال و نرم‌افزارها\n"
        "▫️ <b>راه‌اندازی ربات:</b> استارت مجدد ربات برای کاربر\n\n"
        "پس از انتخاب دکمه‌ها، روی <b>«مشاهده پیش‌نمایش و تایید»</b> کلیک کنید:"
    )
    markup = build_preset_selection_markup(selected)

    if isinstance(event, types.CallbackQuery):
        try:
            await event.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            await event.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        await event.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(AdminBroadcastStates.choosing_button_option, F.data.startswith("bcast:preset:toggle:"))
@router.callback_query(F.data.startswith("bcast:preset:toggle:"))
async def on_toggle_preset_button(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    preset_id = callback.data.split(":")[3]
    data = await state.get_data()
    selected = set(data.get("selected_presets") or [])
    if preset_id in selected:
        selected.remove(preset_id)
        toast = "❌ دکمه حذف شد"
    else:
        selected.add(preset_id)
        toast = "✅ دکمه اضافه شد"
    await state.update_data(selected_presets=list(selected))

    count_sel = len(selected)
    text = (
        "🔘 <b>تنظیم دکمه‌های شیشه‌ای زیر پیام همگانی:</b>\n\n"
        "روی هر دکمه بزنید تا فعال (✅) یا غیرفعال (➕) شود.\n"
        f"📊 <b>دکمه‌های انتخاب‌شده:</b> {count_sel} عدد\n\n"
        "▫️ <b>خرید اشتراک:</b> لینک مستقیم به مرحله خرید و انتخاب پلن\n"
        "▫️ <b>سرویس‌های من:</b> دسترسی سریع به کانفیگ‌ها و سرویس‌های کاربر\n"
        "▫️ <b>آموزش استفاده:</b> نمایش آموزش اتصال و نرم‌افزارها\n"
        "▫️ <b>راه‌اندازی ربات:</b> استارت مجدد ربات برای کاربر\n\n"
        "پس از انتخاب دکمه‌ها، روی <b>«مشاهده پیش‌نمایش و تایید»</b> کلیک کنید:"
    )
    markup = build_preset_selection_markup(selected)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass
    try:
        await callback.answer(toast)
    except Exception:
        pass


@router.callback_query(F.data == "bcast:preset:all")
async def on_select_all_preset_buttons(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    all_ids = [p["id"] for p in PRESET_BROADCAST_BUTTONS]
    await state.update_data(selected_presets=all_ids)
    count_sel = len(all_ids)
    text = (
        "🔘 <b>تنظیم دکمه‌های شیشه‌ای زیر پیام همگانی:</b>\n\n"
        "روی هر دکمه بزنید تا فعال (✅) یا غیرفعال (➕) شود.\n"
        f"📊 <b>دکمه‌های انتخاب‌شده:</b> {count_sel} عدد\n\n"
        "▫️ <b>خرید اشتراک:</b> لینک مستقیم به مرحله خرید و انتخاب پلن\n"
        "▫️ <b>سرویس‌های من:</b> دسترسی سریع به کانفیگ‌ها و سرویس‌های کاربر\n"
        "▫️ <b>آموزش استفاده:</b> نمایش آموزش اتصال و نرم‌افزارها\n"
        "▫️ <b>راه‌اندازی ربات:</b> استارت مجدد ربات برای کاربر\n\n"
        "پس از انتخاب دکمه‌ها، روی <b>«مشاهده پیش‌نمایش و تایید»</b> کلیک کنید:"
    )
    markup = build_preset_selection_markup(set(all_ids))
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass
    try:
        await callback.answer("همه دکمه‌ها فعال شدند ✅")
    except Exception:
        pass


@router.callback_query(F.data == "bcast:preset:clear")
async def on_clear_all_preset_buttons(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.update_data(selected_presets=[])
    text = (
        "🔘 <b>تنظیم دکمه‌های شیشه‌ای زیر پیام همگانی:</b>\n\n"
        "روی هر دکمه بزنید تا فعال (✅) یا غیرفعال (➕) شود.\n"
        "📊 <b>دکمه‌های انتخاب‌شده:</b> ۰ عدد (بدون دکمه)\n\n"
        "▫️ <b>خرید اشتراک:</b> لینک مستقیم به مرحله خرید و انتخاب پلن\n"
        "▫️ <b>سرویس‌های من:</b> دسترسی سریع به کانفیگ‌ها و سرویس‌های کاربر\n"
        "▫️ <b>آموزش استفاده:</b> نمایش آموزش اتصال و نرم‌افزارها\n"
        "▫️ <b>راه‌اندازی ربات:</b> استارت مجدد ربات برای کاربر\n\n"
        "پس از انتخاب دکمه‌ها، روی <b>«مشاهده پیش‌نمایش و تایید»</b> کلیک کنید:"
    )
    markup = build_preset_selection_markup(set())
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        pass
    try:
        await callback.answer("همه دکمه‌ها حذف شدند 🗑")
    except Exception:
        pass


@router.callback_query(F.data == "bcast:preset:done")
async def on_preset_buttons_done(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    try:
        await callback.answer()
    except Exception:
        pass
    await render_broadcast_preview(callback.bot, callback.message.chat.id, state)


@router.callback_query(F.data == "bcast:preset:manual")
async def on_preset_manual_button_request(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminBroadcastStates.entering_buttons)
    try:
        await callback.answer()
    except Exception:
        pass
    text = (
        "⌨️ <b>ورود دستی دکمه شیشه‌ای دلخواه:</b>\n\n"
        "لطفاً متن و لینک دکمه خود را با فرمت <code>عنوان + لینک</code> ارسال فرمایید:\n\n"
        "▫️ <b>نمونه یک دکمه:</b>\n"
        "<code>کانال اطلاع‌رسانی + https://t.me/Netmeli_369</code>\n\n"
        "▫️ <b>نمونه دو دکمه در یک ردیف (با علامت |):</b>\n"
        "<code>کانال ما + https://t.me/Netmeli_369 | پشتیبانی + https://t.me/AMIN_4918</code>"
    )
    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text="🔙 بازگشت به دکمه‌های آماده", callback_data="bcast:btn:add")],
            [types.InlineKeyboardButton(text="❌ انصراف", callback_data="bcast:cancel")],
        ]
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(AdminBroadcastStates.choosing_button_option, F.data == "bcast:btn:add")
@router.callback_query(AdminBroadcastStates.entering_buttons, F.data == "bcast:btn:add")
@router.callback_query(AdminBroadcastStates.confirming_broadcast, F.data == "bcast:btn:add")
@router.callback_query(F.data == "bcast:btn:add")
async def ask_broadcast_buttons(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    try:
        await callback.answer()
    except Exception:
        pass
    await show_preset_buttons_menu(callback, state)


@router.callback_query(AdminBroadcastStates.choosing_button_option, F.data == "bcast:btn:skip")
@router.callback_query(AdminBroadcastStates.entering_buttons, F.data == "bcast:btn:skip")
@router.callback_query(AdminBroadcastStates.confirming_broadcast, F.data == "bcast:btn:skip")
@router.callback_query(F.data == "bcast:btn:skip")
async def skip_broadcast_buttons(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    try:
        await callback.answer()
    except Exception:
        pass
    await state.update_data(selected_presets=[], custom_buttons_raw=None, buttons_raw=None)
    await render_broadcast_preview(callback.bot, callback.message.chat.id, state)


@router.message(AdminBroadcastStates.entering_buttons, F.text)
async def process_broadcast_buttons_input(message: types.Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id):
        return

    raw_text = message.text.strip()
    kb = parse_inline_buttons(raw_text)

    if not kb:
        await message.answer(
            "❌ <b>فرمت دکمه نامعتبر بود!</b>\n\n"
            "لطفاً مطمئن شوید بین عنوان و لینک علامت <code>+</code> یا <code>-</code> قرار دارد و لینک‌ها با <code>https://</code> یا <code>@</code> یا <code>t.me</code> آغاز می‌شوند.\n"
            "مجدداً تلاش نمایید:",
            parse_mode="HTML",
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[
                    [types.InlineKeyboardButton(text="🔙 بازگشت به دکمه‌های آماده", callback_data="bcast:btn:add")],
                    [types.InlineKeyboardButton(text="⏩ مشاهده پیش‌نمایش", callback_data="bcast:preset:done")],
                    [types.InlineKeyboardButton(text="❌ انصراف", callback_data="bcast:cancel")],
                ]
            ),
        )
        return

    await state.update_data(custom_buttons_raw=raw_text)
    await render_broadcast_preview(message.bot, message.chat.id, state)


async def render_broadcast_preview(bot: Bot, admin_chat_id: int, state: FSMContext) -> None:
    data = await state.get_data()
    content_chat_id = data.get("content_chat_id")
    content_msg_id = data.get("content_msg_id")
    msg_type = data.get("msg_type", "text")
    text_content = data.get("text_content", "")
    entities_data = data.get("entities_data", [])
    entities = [types.MessageEntity(**e) for e in entities_data] if entities_data else None
    file_id = data.get("file_id")
    selected_presets = data.get("selected_presets") or []
    custom_raw = data.get("custom_buttons_raw")
    buttons_raw = data.get("buttons_raw")
    target_title = data.get("target_title", "همه کاربران")
    is_pin = data.get("is_pin", False)

    bot_user = None
    try:
        bot_user = await bot.get_me()
    except Exception:
        pass
    bot_username = bot_user.username if bot_user and bot_user.username else "Netmeli369bot"

    if selected_presets or custom_raw:
        reply_markup = compile_broadcast_keyboard(selected_presets, bot_username, custom_raw)
    elif buttons_raw:
        reply_markup = parse_inline_buttons(buttons_raw)
    else:
        reply_markup = None

    await bot.send_message(
        chat_id=admin_chat_id,
        text="👇 <b>پیش‌نمایش زنده پیام همگانی (دقیقاً همانند دید مخاطب):</b>",
        parse_mode="HTML",
    )

    preview_ok = True
    error_msg = ""
    try:
        await send_broadcast_message(
            bot=bot,
            chat_id=admin_chat_id,
            content_chat_id=content_chat_id,
            content_msg_id=content_msg_id,
            reply_markup=reply_markup,
            msg_type=msg_type,
            text_content=text_content,
            file_id=file_id,
            entities=entities,
        )
    except Exception as exc:
        preview_ok = False
        error_msg = str(exc)
        logger.warning(f"Could not render broadcast preview: {exc}")
        await bot.send_message(
            chat_id=admin_chat_id,
            text=(
                f"⚠️ <b>خطا در نمایش پیش‌نمایش:</b>\n<code>{html_escape(error_msg)}</code>\n\n"
                "علت معمولاً نامعتبر بودن لینک دکمه‌ها یا عدم دسترسی به پیام مبدأ است."
            ),
            parse_mode="HTML",
        )

    pin_badge = "🟢 فعال (سنجاق می‌شود)" if is_pin else "🔴 غیرفعال"
    btn_count = len(selected_presets)
    if reply_markup:
        btn_badge = f"🟢 متصل شد ({btn_count} دکمه)" if btn_count else "🟢 متصل شد"
    else:
        btn_badge = "⚪️ ندارد"

    if preview_ok:
        control_text = (
            "⚙️ <b>کنترل پنل تایید و ارسال همگانی:</b>\n\n"
            f"▫️ 🎯 <b>مخاطبان هدف:</b> <b>{target_title}</b>\n"
            f"▫️ 🔘 <b>دکمه شیشه‌ای:</b> {btn_badge}\n"
            f"▫️ 📌 <b>سنجاق (Pin) کردن پیام:</b> {pin_badge}\n\n"
            "⚠️ <i>برای جلوگیری از هرگونه ارسال اشتباهی، پیام تنها با زدن دکمه تایید زیر ارسال می‌شود:</i>"
        )
        pin_btn_text = "📌 پین کردن: 🔴 خاموش" if not is_pin else "📌 پین کردن: 🟢 روشن"
        control_kb = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text="🚀 تایید و شروع ارسال همگانی",
                        callback_data="bcast:send:confirm",
                    )
                ],
                [
                    types.InlineKeyboardButton(
                        text=pin_btn_text,
                        callback_data="bcast:toggle:pin",
                    ),
                    types.InlineKeyboardButton(
                        text="✏️ تنظیم دکمه‌ها",
                        callback_data="bcast:btn:add",
                    ),
                ],
                [
                    types.InlineKeyboardButton(
                        text="❌ انصراف و لغو",
                        callback_data="bcast:cancel",
                    )
                ],
            ]
        )
        await state.set_state(AdminBroadcastStates.confirming_broadcast)
    else:
        # Pre-flight safety lock: prevent launching a broken broadcast!
        control_text = (
            "❌ <b>امکان ارسال این پیام وجود ندارد!</b>\n\n"
            f"▫️ علت خطا: <code>{html_escape(error_msg)}</code>\n\n"
            "لطفاً دکمه‌های شیشه‌ای را مجدداً تنظیم کرده یا پیام را دوباره ارسال فرمایید."
        )
        control_kb = types.InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    types.InlineKeyboardButton(
                        text="✏️ اصلاح دکمه‌ها",
                        callback_data="bcast:btn:add",
                    ),
                    types.InlineKeyboardButton(
                        text="⏩ حذف دکمه‌ها (بدون دکمه)",
                        callback_data="bcast:btn:skip",
                    ),
                ],
                [
                    types.InlineKeyboardButton(
                        text="❌ انصراف و لغو",
                        callback_data="bcast:cancel",
                    )
                ],
            ]
        )

    await bot.send_message(
        chat_id=admin_chat_id,
        text=control_text,
        parse_mode="HTML",
        reply_markup=control_kb,
    )


@router.callback_query(AdminBroadcastStates.confirming_broadcast, F.data == "bcast:toggle:pin")
async def toggle_broadcast_pin(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return

    data = await state.get_data()
    is_pin = not data.get("is_pin", False)
    await state.update_data(is_pin=is_pin)

    target_title = data.get("target_title", "همه کاربران")
    selected_presets = data.get("selected_presets") or []
    custom_raw = data.get("custom_buttons_raw")
    buttons_raw = data.get("buttons_raw")

    bot_user = None
    try:
        bot_user = await callback.bot.get_me()
    except Exception:
        pass
    bot_username = bot_user.username if bot_user and bot_user.username else "Netmeli369bot"

    if selected_presets or custom_raw:
        reply_markup = compile_broadcast_keyboard(selected_presets, bot_username, custom_raw)
    elif buttons_raw:
        reply_markup = parse_inline_buttons(buttons_raw)
    else:
        reply_markup = None

    pin_badge = "🟢 فعال (سنجاق می‌شود)" if is_pin else "🔴 غیرفعال"
    btn_count = len(selected_presets)
    if reply_markup:
        btn_badge = f"🟢 متصل شد ({btn_count} دکمه)" if btn_count else "🟢 متصل شد"
    else:
        btn_badge = "⚪️ ندارد"
    pin_btn_text = "📌 پین کردن: 🔴 خاموش" if not is_pin else "📌 پین کردن: 🟢 روشن"

    control_text = (
        "⚙️ <b>کنترل پنل تایید و ارسال همگانی:</b>\n\n"
        f"▫️ 🎯 <b>مخاطبان هدف:</b> <b>{target_title}</b>\n"
        f"▫️ 🔘 <b>دکمه شیشه‌ای:</b> {btn_badge}\n"
        f"▫️ 📌 <b>سنجاق (Pin) کردن پیام:</b> {pin_badge}\n\n"
        "⚠️ <i>برای جلوگیری از هرگونه ارسال اشتباهی، پیام تنها با زدن دکمه تایید زیر ارسال می‌شود:</i>"
    )

    control_kb = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text="🚀 تایید و شروع ارسال همگانی",
                    callback_data="bcast:send:confirm",
                )
            ],
            [
                types.InlineKeyboardButton(
                    text=pin_btn_text,
                    callback_data="bcast:toggle:pin",
                ),
                types.InlineKeyboardButton(
                    text="✏️ تنظیم دکمه‌ها",
                    callback_data="bcast:btn:add",
                ),
            ],
            [
                types.InlineKeyboardButton(
                    text="❌ انصراف و لغو",
                    callback_data="bcast:cancel",
                )
            ],
        ]
    )

    try:
        await callback.message.edit_text(control_text, parse_mode="HTML", reply_markup=control_kb)
    except Exception:
        pass
    await callback.answer(f"سنجاق کردن {'فعال' if is_pin else 'غیرفعال'} شد.")


@router.callback_query(AdminBroadcastStates.confirming_broadcast, F.data == "bcast:send:confirm")
async def execute_broadcast(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return

    try:
        await callback.answer("🚀 عملیات ارسال همگانی آغاز شد!")
    except Exception:
        pass

    data = await state.get_data()
    await state.clear()

    target = data.get("target", "all")
    target_title = data.get("target_title", "همه کاربران فعال")
    content_chat_id = data.get("content_chat_id")
    content_msg_id = data.get("content_msg_id")
    msg_type = data.get("msg_type", "text")
    text_content = data.get("text_content", "")
    entities_data = data.get("entities_data", [])
    entities = [types.MessageEntity(**e) for e in entities_data] if entities_data else None
    file_id = data.get("file_id")
    selected_presets = data.get("selected_presets") or []
    custom_raw = data.get("custom_buttons_raw")
    buttons_raw = data.get("buttons_raw")
    is_pin = data.get("is_pin", False)

    bot_user = None
    try:
        bot_user = await callback.bot.get_me()
    except Exception:
        pass
    bot_username = bot_user.username if bot_user and bot_user.username else "Netmeli369bot"

    if selected_presets or custom_raw:
        reply_markup = compile_broadcast_keyboard(selected_presets, bot_username, custom_raw)
    elif buttons_raw:
        reply_markup = parse_inline_buttons(buttons_raw)
    else:
        reply_markup = None

    async with AsyncSessionLocal() as session:
        if target == "buyers":
            res = await session.execute(
                select(distinct(Subscription.user_id))
                .join(User, User.telegram_id == Subscription.user_id)
                .where(
                    Subscription.status != "deleted",
                    User.is_banned == False,
                    User.is_blocked == False,
                )
            )
            target_user_ids = [r[0] for r in res.fetchall() if r[0]]
        elif target == "free":
            buyers_sub = select(distinct(Subscription.user_id)).where(Subscription.status != "deleted")
            res = await session.execute(
                select(User.telegram_id).where(
                    User.is_banned == False,
                    User.is_blocked == False,
                    User.telegram_id.not_in(buyers_sub),
                )
            )
            target_user_ids = [r[0] for r in res.fetchall() if r[0]]
        else:
            res = await session.execute(
                select(User.telegram_id).where(
                    User.is_banned == False,
                    User.is_blocked == False,
                )
            )
            target_user_ids = [r[0] for r in res.fetchall() if r[0]]

    total_target = len(target_user_ids)
    if total_target == 0:
        await callback.message.edit_text(
            "⚠️ <b>هیچ کاربری در دسته انتخابی یافت نشد!</b>",
            parse_mode="HTML",
            reply_markup=types.InlineKeyboardMarkup(
                inline_keyboard=[[types.InlineKeyboardButton(text="🔙 بازگشت", callback_data="admin:back_to_menu")]]
            ),
        )
        return

    init_status_text = (
        f"🚀 <b>ارسال پیام همگانی آغاز شد...</b>\n\n"
        f"▫️ مخاطبان: <b>{target_title}</b> ({total_target:,} نفر)\n"
        f"▫️ وضعیت: در حال ارسال..."
    )
    try:
        status_msg = await callback.message.edit_text(init_status_text, parse_mode="HTML")
    except Exception:
        status_msg = await callback.message.answer(init_status_text, parse_mode="HTML")

    start_ts = time.time()
    sent = 0
    failed = 0
    blocked_count = 0
    error_reasons: set[str] = set()
    last_update_ts = time.time()

    async def _mark_blocked(user_id: int) -> None:
        nonlocal blocked_count
        blocked_count += 1
        try:
            async with AsyncSessionLocal() as s:
                await s.execute(update(User).where(User.telegram_id == user_id).values(is_blocked=True))
                await s.commit()
        except Exception:
            pass

    for idx, uid in enumerate(target_user_ids, 1):
        try:
            sent_msg = await send_broadcast_message(
                bot=callback.bot,
                chat_id=uid,
                content_chat_id=content_chat_id,
                content_msg_id=content_msg_id,
                reply_markup=reply_markup,
                msg_type=msg_type,
                text_content=text_content,
                file_id=file_id,
                entities=entities,
            )
            sent += 1
            if is_pin and sent_msg:
                try:
                    await callback.bot.pin_chat_message(
                        chat_id=uid,
                        message_id=sent_msg.message_id,
                        disable_notification=False,
                    )
                except Exception:
                    pass
        except TelegramRetryAfter as exc:
            logger.warning(f"Broadcast rate limited: waiting {exc.retry_after}s")
            await asyncio.sleep(exc.retry_after + 1)
            try:
                sent_msg = await send_broadcast_message(
                    bot=callback.bot,
                    chat_id=uid,
                    content_chat_id=content_chat_id,
                    content_msg_id=content_msg_id,
                    reply_markup=reply_markup,
                    msg_type=msg_type,
                    text_content=text_content,
                    file_id=file_id,
                    entities=entities,
                )
                sent += 1
                if is_pin and sent_msg:
                    try:
                        await callback.bot.pin_chat_message(
                            chat_id=uid,
                            message_id=sent_msg.message_id,
                            disable_notification=False,
                        )
                    except Exception:
                        pass
            except TelegramForbiddenError:
                failed += 1
                await _mark_blocked(uid)
            except Exception as exc_after:
                failed += 1
                error_reasons.add(str(exc_after))
        except TelegramForbiddenError:
            failed += 1
            await _mark_blocked(uid)
        except TelegramBadRequest as exc:
            failed += 1
            err_l = str(exc).lower()
            if "chat not found" in err_l or "user is deactivated" in err_l or "blocked by the user" in err_l:
                await _mark_blocked(uid)
            else:
                error_reasons.add(str(exc))
                logger.warning(f"Broadcast bad request for user {uid}: {exc}")
        except Exception as exc:
            failed += 1
            error_reasons.add(str(exc))
            logger.warning(f"Broadcast failed for user {uid}: {exc}")

        await asyncio.sleep(0.04)

        now_ts = time.time()
        if (idx % 25 == 0 or idx == total_target) and (now_ts - last_update_ts >= 2.5 or idx == total_target):
            last_update_ts = now_ts
            pct = int((idx / total_target) * 100)
            bar_len = 10
            filled = int(bar_len * (idx / total_target))
            bar = "█" * filled + "░" * (bar_len - filled)
            try:
                await status_msg.edit_text(
                    f"⏳ <b>در حال ارسال پیام همگانی...</b>\n\n"
                    f"▫️ مخاطب: <b>{target_title}</b>\n"
                    f"▫️ پیشرفت: <code>[{bar}]</code> <b>{pct}%</b> ({idx:,}/{total_target:,})\n"
                    f"▫️ 🟢 موفق: <b>{sent:,}</b> | 🔴 ناموفق: <b>{failed:,}</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass

    elapsed = max(1.0, round(time.time() - start_ts, 1))
    speed = round(sent / elapsed, 1)

    pin_str = "🟢 انجام شد" if is_pin else "⚪️ بدون پین"
    btn_str = "🟢 متصل شد" if reply_markup else "⚪️ بدون دکمه"

    error_summary = ""
    if error_reasons:
        reasons_list = [f"• <code>{html_escape(r)}</code>" for r in list(error_reasons)[:3]]
        error_summary = "\n\n⚠️ <b>دلایل عمده خطاهای رخ‌داده:</b>\n" + "\n".join(reasons_list)

    warning_box = ""
    if sent == 0 and total_target > 0:
        warning_box = (
            "\n\n🚨 <b>هشدار: هیچ پیامی تحویل داده نشد!</b>\n"
            "احتمالاً دسترسی ربات به پیام مبدأ مسدود شده یا لینک دکمه‌ها معتبر نبوده است."
        )

    report_text = (
        "✅ <b>ارسال پیام همگانی با موفقیت تکمیل گردید!</b>\n\n"
        "📊 <b>گزارش تفصیلی تحویل:</b>\n"
        f"▫️ 🎯 دسته هدف: <b>{target_title}</b>\n"
        f"▫️ 👥 کل مخاطبان: <b>{total_target:,} نفر</b>\n"
        f"▫️ 🟢 تحویل موفق: <b>{sent:,} کاربر</b>\n"
        f"▫️ 🔴 ناموفق / مسدود: <b>{failed:,} کاربر</b>"
        + (f" <i>({blocked_count} نفر بلاک جدید شناسایی شد)</i>" if blocked_count > 0 else "")
        + f"\n▫️ 🔘 دکمه شیشه‌ای: <b>{btn_str}</b>\n"
        f"▫️ 📌 سنجاق (Pin): <b>{pin_str}</b>\n"
        f"▫️ ⏱ مدت زمان ارسال: <b>{elapsed} ثانیه</b>\n"
        f"▫️ ⚡️ سرعت ارسال: <b>{speed} پیام در ثانیه</b>"
        f"{error_summary}"
        f"{warning_box}"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [types.InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back_to_menu")]
        ]
    )

    try:
        await status_msg.edit_text(report_text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        await callback.message.answer(report_text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data == "bcast:cancel")
async def cancel_broadcast(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.answer("عملیات ارسال پیام همگانی لغو گردید.")
    await admin_dashboard(callback, state)


@router.callback_query(F.data == "admin:back_to_menu")
async def back_to_admin_menu(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await admin_dashboard(callback, state)


@router.callback_query(F.data == "admin:close")
async def close_admin_menu(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("منوی مدیریت بسته شد.")
    try:
        await callback.message.delete()
    except Exception:
        pass
    user_id = callback.from_user.id
    is_adm = is_admin(user_id)
    await callback.bot.send_message(
        chat_id=user_id,
        text="به منوی اصلی بازگشتید! 🚀",
        reply_markup=main_menu_kb(is_admin=is_adm, user_id=user_id),
    )
