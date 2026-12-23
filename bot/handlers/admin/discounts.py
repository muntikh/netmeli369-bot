from __future__ import annotations

from datetime import datetime, timedelta
from html import escape as html_escape
from typing import Any, Optional

from aiogram import Bot, F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from loguru import logger
from sqlalchemy import delete, desc, select

from bot.config import is_admin_user
from bot.db.database import AsyncSessionLocal
from bot.db.models import Discount, DiscountUsage
from bot.services.discounts import (
    format_discount_value,
    format_discount_value_short,
    format_iran_dt,
    format_os_fa,
    format_remaining_time,
    format_scope_fa,
    format_scope_short_fa,
    generate_promo_code,
    get_discount_detailed_stats,
    get_discount_status_badge,
    get_global_discount_stats,
    is_valid_promo_code_format,
    normalize_promo_code,
    parse_digits_int,
    parse_expiry_input,
    to_ascii_digits,
)
from bot.states.fsm import AdminDiscountStates

router = Router(name="admin_discounts")

ITEMS_PER_PAGE = 8

_SCOPE_CYCLE = ("ALL", "BUY", "RENEW", "EXTRA")
_OS_CYCLE = ("ALL", "android", "ios")


def _is_admin(user_id: int) -> bool:
    return is_admin_user(user_id)


async def _get_bot_username(bot: Bot) -> str:
    try:
        me = await bot.get_me()
        if me and me.username:
            return me.username
    except Exception:
        pass
    return "Netmeli369bot"


async def _safe_edit(
    callback: types.CallbackQuery,
    text: str,
    markup: InlineKeyboardMarkup,
) -> None:
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=markup)


# ══════════════════════════════════════════════════════════════
# Dashboard
# ══════════════════════════════════════════════════════════════

@router.message(Command("promos", "discounts"))
@router.callback_query(F.data.in_({"admin:discounts", "disc_adm:home"}))
async def show_discounts_dashboard(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
) -> None:
    if not _is_admin(update.from_user.id):
        if isinstance(update, types.CallbackQuery):
            await update.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    await state.clear()
    async with AsyncSessionLocal() as session:
        stats = await get_global_discount_stats(session)

    text = (
        "🎁 <b>مدیریت حرفه‌ای کدهای تخفیف نت ملی³⁶⁹</b>\n\n"
        f"▫️ کل کدهای ثبت‌شده: <b>{stats['total_codes']:,}</b>\n"
        f"▫️ کدهای فعال هم‌اکنون: <b>{stats['active_codes']:,}</b>\n"
        f"▫️ غیرفعال / منقضی / تکمیل‌شده: <b>{stats['inactive_or_expired']:,}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"▫️ ✅ مجموع مصرف قطعی: <b>{stats['total_used']:,} سفارش</b>\n"
        f"▫️ ⏳ رزروشده در انتظار تایید: <b>{stats['total_reserved']:,} سفارش</b>\n"
        f"▫️ 💸 کل تخفیف داده‌شده: <b>{stats['total_discount_given']:,} تومان</b>\n"
        f"▫️ 💰 درآمد سفارش‌های با تخفیف: <b>{stats['total_revenue']:,} تومان</b>\n\n"
        "عملیات مورد نظر را انتخاب کنید:"
    )

    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ ساخت کد تخفیف جدید", callback_data="disc_adm:new"),
            ],
            [
                InlineKeyboardButton(text="📋 لیست و مدیریت کدها", callback_data="disc_adm:list:all:0"),
                InlineKeyboardButton(text="🔍 جستجوی کد", callback_data="disc_adm:search"),
            ],
            [
                InlineKeyboardButton(text="⚡ ساخت دسته‌ای (Batch)", callback_data="disc_adm:batch"),
            ],
            [
                InlineKeyboardButton(text="🔙 بازگشت به پنل مدیریت", callback_data="admin:back_to_menu"),
            ],
        ]
    )

    if isinstance(update, types.CallbackQuery):
        try:
            await update.answer()
        except Exception:
            pass
        await _safe_edit(update, text, markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


# ══════════════════════════════════════════════════════════════
# Create Wizard — Step 1: Code -> Step 2: Type -> Step 3: Value -> Step 4: Live Builder
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "disc_adm:new")
async def start_new_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    await state.clear()
    await state.set_state(AdminDiscountStates.entering_code)
    await callback.answer()

    text = (
        "➕ <b>ساخت کد تخفیف جدید — مرحله ۱ از ۳</b>\n\n"
        "لطفاً <b>نام کد تخفیف</b> را ارسال فرمایید (فقط حروف انگلیسی، اعداد، <code>-</code> و <code>_</code>، بین ۳ تا ۳۲ کاراکتر):\n\n"
        "▫️ نمونه: <code>NOWRUZ20</code> یا <code>WELCOME_50</code> یا <code>VIP-100</code>\n\n"
        "یا برای تولید یک کد تصادفی و خوانا، روی دکمه زیر بزنید:"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎲 تولید کد تصادفی", callback_data="disc_adm:gen_code")],
            [InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")],
        ]
    )
    await _safe_edit(callback, text, markup)


@router.callback_query(AdminDiscountStates.entering_code, F.data == "disc_adm:gen_code")
async def generate_random_code(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return

    async with AsyncSessionLocal() as session:
        code = generate_promo_code("NM", 6)
        while await session.get(Discount, code):
            code = generate_promo_code("NM", 6)

    await state.update_data(code=code)
    await callback.answer(f"🎲 کد {code} تولید شد")
    await _ask_discount_type(callback, state, code)


@router.message(AdminDiscountStates.entering_code, F.text)
async def process_new_code(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id):
        return

    code = normalize_promo_code(message.text)
    if not is_valid_promo_code_format(code):
        await message.answer(
            "❌ <b>فرمت کد تخفیف نامعتبر است!</b>\n\n"
            "• طول مجاز: ۳ تا ۳۲ کاراکتر\n"
            "• کاراکترهای مجاز: حروف انگلیسی (<code>A-Z</code>)، اعداد (<code>0-9</code>)، <code>-</code> و <code>_</code>\n"
            "• بدون فاصله و بدون حروف فارسی\n\n"
            "لطفاً مجدداً ارسال کنید یا دکمه تولید تصادفی را بزنید:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🎲 تولید کد تصادفی", callback_data="disc_adm:gen_code")],
                    [InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")],
                ]
            ),
        )
        return

    async with AsyncSessionLocal() as session:
        exists = await session.get(Discount, code)
    if exists:
        await message.answer(
            f"⚠️ کد <code>{html_escape(code)}</code> قبلاً ثبت شده است!\n"
            "می‌توانید کد دیگری ارسال کنید یا آن را از منوی زیر مدیریت نمایید:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"👁 مشاهده کد {code}", callback_data=f"disc_adm:view:{code}")],
                    [InlineKeyboardButton(text="🎲 تولید کد تصادفی", callback_data="disc_adm:gen_code")],
                    [InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")],
                ]
            ),
        )
        return

    await state.update_data(code=code)
    await _ask_discount_type(message, state, code)


async def _ask_discount_type(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
    code: str,
) -> None:
    await state.set_state(AdminDiscountStates.choosing_type)
    text = (
        "➕ <b>ساخت کد تخفیف جدید — مرحله ۲ از ۳</b>\n\n"
        f"🏷 کد انتخاب‌شده: <code>{html_escape(code)}</code>\n\n"
        "نوع تخفیف را انتخاب نمایید:"
    )
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 درصدی (مثلاً ۲۰٪)", callback_data="disc_adm:type:PERCENT"),
                InlineKeyboardButton(text="💵 مبلغ ثابت (مثلاً ۵۰,۰۰۰ ت)", callback_data="disc_adm:type:FIXED"),
            ],
            [InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")],
        ]
    )
    if isinstance(update, types.CallbackQuery):
        await _safe_edit(update, text, markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(AdminDiscountStates.choosing_type, F.data.startswith("disc_adm:type:"))
async def process_discount_type(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    dtype = callback.data.split(":")[2]
    data = await state.get_data()
    code = data.get("code", "")
    await state.update_data(discount_type=dtype)
    await state.set_state(AdminDiscountStates.entering_value)
    await callback.answer()

    if dtype == "PERCENT":
        text = (
            "➕ <b>ساخت کد تخفیف جدید — مرحله ۳ از ۳</b>\n\n"
            f"🏷 کد: <code>{html_escape(code)}</code> | نوع: <b>درصدی (%)</b>\n\n"
            "درصد تخفیف را از دکمه‌های زیر انتخاب کنید یا یک عدد بین <b>۱ تا ۱۰۰</b> ارسال نمایید:"
        )
        rows = [
            [
                InlineKeyboardButton(text="10٪", callback_data="disc_adm:val:10"),
                InlineKeyboardButton(text="15٪", callback_data="disc_adm:val:15"),
                InlineKeyboardButton(text="20٪", callback_data="disc_adm:val:20"),
                InlineKeyboardButton(text="25٪", callback_data="disc_adm:val:25"),
            ],
            [
                InlineKeyboardButton(text="30٪", callback_data="disc_adm:val:30"),
                InlineKeyboardButton(text="50٪", callback_data="disc_adm:val:50"),
                InlineKeyboardButton(text="75٪", callback_data="disc_adm:val:75"),
                InlineKeyboardButton(text="100٪ (رایگان)", callback_data="disc_adm:val:100"),
            ],
            [InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")],
        ]
    else:
        text = (
            "➕ <b>ساخت کد تخفیف جدید — مرحله ۳ از ۳</b>\n\n"
            f"🏷 کد: <code>{html_escape(code)}</code> | نوع: <b>مبلغ ثابت (تومان)</b>\n\n"
            "مبلغ تخفیف را از دکمه‌های زیر انتخاب کنید یا مبلغ دلخواه را به <b>تومان</b> ارسال نمایید:"
        )
        rows = [
            [
                InlineKeyboardButton(text="20,000 ت", callback_data="disc_adm:val:20000"),
                InlineKeyboardButton(text="50,000 ت", callback_data="disc_adm:val:50000"),
                InlineKeyboardButton(text="100,000 ت", callback_data="disc_adm:val:100000"),
            ],
            [
                InlineKeyboardButton(text="150,000 ت", callback_data="disc_adm:val:150000"),
                InlineKeyboardButton(text="200,000 ت", callback_data="disc_adm:val:200000"),
                InlineKeyboardButton(text="300,000 ت", callback_data="disc_adm:val:300000"),
            ],
            [InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")],
        ]

    await _safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=rows))


async def _init_builder_defaults(state: FSMContext, value: int) -> None:
    data = await state.get_data()
    dtype = data.get("discount_type", "PERCENT")
    await state.update_data(
        percent=value if dtype == "PERCENT" else 0,
        fixed_amount_toman=value if dtype == "FIXED" else 0,
        max_discount_toman=data.get("max_discount_toman", 0) if dtype == "PERCENT" else 0,
        min_order_toman=data.get("min_order_toman", 0),
        max_usage=data.get("max_usage", 0),
        per_user_limit=data.get("per_user_limit", 1),
        applies_to=data.get("applies_to", "ALL"),
        target_os=data.get("target_os", "ALL"),
        first_purchase_only=data.get("first_purchase_only", False),
        target_user_id=data.get("target_user_id"),
        starts_at_iso=data.get("starts_at_iso"),
        expire_at_iso=data.get("expire_at_iso"),
        description=data.get("description", ""),
    )


@router.callback_query(AdminDiscountStates.entering_value, F.data.startswith("disc_adm:val:"))
async def process_preset_value(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    val = int(callback.data.split(":")[2])
    await _init_builder_defaults(state, val)
    await callback.answer()
    await _render_builder(callback, state)


@router.message(AdminDiscountStates.entering_value, F.text)
async def process_custom_value(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id):
        return
    data = await state.get_data()
    dtype = data.get("discount_type", "PERCENT")
    val = parse_digits_int(message.text)

    if dtype == "PERCENT":
        if val is None or val < 1 or val > 100:
            await message.answer("❌ درصد تخفیف باید یک عدد صحیح بین <b>۱ تا ۱۰۰</b> باشد:", parse_mode="HTML")
            return
    else:
        if val is None or val < 1000 or val > 50_000_000:
            await message.answer("❌ مبلغ ثابت باید بین <b>۱,۰۰۰ تا ۵۰,۰۰۰,۰۰۰ تومان</b> باشد:", parse_mode="HTML")
            return

    await _init_builder_defaults(state, val)
    await _render_builder(message, state)


async def _render_builder(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
) -> None:
    await state.set_state(AdminDiscountStates.builder)
    d = await state.get_data()
    code = d.get("code", "")
    dtype = d.get("discount_type", "PERCENT")
    percent = int(d.get("percent", 0))
    fixed = int(d.get("fixed_amount_toman", 0))
    max_disc = int(d.get("max_discount_toman", 0))
    min_order = int(d.get("min_order_toman", 0))
    max_usage = int(d.get("max_usage", 0))
    per_user = int(d.get("per_user_limit", 1))
    scope = d.get("applies_to", "ALL")
    target_os = d.get("target_os", "ALL")
    first_only = bool(d.get("first_purchase_only", False))
    target_uid = d.get("target_user_id")
    starts_at = datetime.fromisoformat(d["starts_at_iso"]) if d.get("starts_at_iso") else None
    expire_at = datetime.fromisoformat(d["expire_at_iso"]) if d.get("expire_at_iso") else None
    desc_txt = d.get("description", "")

    val_str = f"{percent}٪" if dtype == "PERCENT" else f"{fixed:,} تومان"
    max_disc_str = f"{max_disc:,} ت" if max_disc > 0 else "بدون سقف"
    min_order_str = f"{min_order:,} ت" if min_order > 0 else "بدون حداقل"
    max_usage_str = f"{max_usage:,} بار" if max_usage > 0 else "نامحدود"
    per_user_str = f"{per_user:,} بار" if per_user > 0 else "نامحدود"
    first_str = "🟢 بله" if first_only else "🔴 خیر"
    target_uid_str = f"<code>{target_uid}</code>" if target_uid else "همه کاربران"
    starts_str = format_iran_dt(starts_at) if starts_at else "همین الان"
    expire_str = format_iran_dt(expire_at) if expire_at else "بدون انقضا"
    desc_str = html_escape(desc_txt) if desc_txt else "—"

    text = (
        "⚙️ <b>تنظیمات پیشرفته کد تخفیف (پیش از ثبت نهایی):</b>\n\n"
        f"🏷 کد: <code>{html_escape(code)}</code>\n"
        f"💰 مقدار تخفیف: <b>{val_str}</b>"
        + (f" (سقف: {max_disc_str})" if dtype == "PERCENT" else "")
        + "\n"
        f"▫️ حداقل مبلغ سفارش: <b>{min_order_str}</b>\n"
        f"▫️ محدوده کاربرد: <b>{format_scope_fa(scope)}</b>\n"
        f"▫️ سیستم‌عامل مجاز: <b>{format_os_fa(target_os)}</b>\n"
        f"▫️ سقف کل استفاده: <b>{max_usage_str}</b>\n"
        f"▫️ سقف هر کاربر: <b>{per_user_str}</b>\n"
        f"▫️ فقط خرید اول: <b>{first_str}</b>\n"
        f"▫️ کاربر اختصاصی: <b>{target_uid_str}</b>\n"
        f"▫️ زمان شروع: <b>{starts_str}</b>\n"
        f"▫️ زمان انقضا: <b>{expire_str}</b>\n"
        f"▫️ توضیحات کمپین: <i>{desc_str}</i>\n\n"
        "هر گزینه را با یک لمس تغییر دهید یا مستقیم ثبت کنید:"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text="✅ تایید و ساخت کد تخفیف", callback_data="disc_adm:save")],
    ]
    row_val = [InlineKeyboardButton(text=f"✏️ مقدار: {val_str}", callback_data="disc_adm:bld:value")]
    if dtype == "PERCENT":
        row_val.append(InlineKeyboardButton(text=f"🛡 سقف: {max_disc_str}", callback_data="disc_adm:bld:max_d"))
    rows.append(row_val)
    rows.append([
        InlineKeyboardButton(text=f"📉 حداقل: {min_order_str}", callback_data="disc_adm:bld:min_o"),
        InlineKeyboardButton(text=f"🎯 {format_scope_short_fa(scope)}", callback_data="disc_adm:bld:scope"),
    ])
    rows.append([
        InlineKeyboardButton(text=f"📱 {format_os_fa(target_os)}", callback_data="disc_adm:bld:os"),
        InlineKeyboardButton(text=f"🥇 خرید اول: {'روشن' if first_only else 'خاموش'}", callback_data="disc_adm:bld:first"),
    ])
    rows.append([
        InlineKeyboardButton(text=f"👥 سقف کل: {max_usage_str}", callback_data="disc_adm:bld:max_u"),
        InlineKeyboardButton(text=f"👤 هر کاربر: {per_user_str}", callback_data="disc_adm:bld:per_u"),
    ])
    rows.append([
        InlineKeyboardButton(text=f"▶️ شروع: {'الان' if not starts_at else 'تنظیم‌شده'}", callback_data="disc_adm:bld:start"),
        InlineKeyboardButton(text=f"⏰ انقضا: {'ندارد' if not expire_at else 'تنظیم‌شده'}", callback_data="disc_adm:bld:exp"),
    ])
    rows.append([
        InlineKeyboardButton(text=f"🔒 کاربر خاص: {target_uid or 'همه'}", callback_data="disc_adm:bld:tuid"),
        InlineKeyboardButton(text="📝 توضیحات", callback_data="disc_adm:bld:desc"),
    ])
    rows.append([
        InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home"),
    ])

    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(update, types.CallbackQuery):
        await _safe_edit(update, text, markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(AdminDiscountStates.builder, F.data == "disc_adm:bld:scope")
async def cycle_builder_scope(callback: types.CallbackQuery, state: FSMContext) -> None:
    d = await state.get_data()
    cur = d.get("applies_to", "ALL")
    nxt = _SCOPE_CYCLE[(_SCOPE_CYCLE.index(cur) + 1) % len(_SCOPE_CYCLE)] if cur in _SCOPE_CYCLE else "ALL"
    await state.update_data(applies_to=nxt)
    await callback.answer(f"محدوده: {format_scope_short_fa(nxt)}")
    await _render_builder(callback, state)


@router.callback_query(AdminDiscountStates.builder, F.data == "disc_adm:bld:os")
async def cycle_builder_os(callback: types.CallbackQuery, state: FSMContext) -> None:
    d = await state.get_data()
    cur = d.get("target_os", "ALL")
    nxt = _OS_CYCLE[(_OS_CYCLE.index(cur) + 1) % len(_OS_CYCLE)] if cur in _OS_CYCLE else "ALL"
    await state.update_data(target_os=nxt)
    await callback.answer(f"سیستم‌عامل: {format_os_fa(nxt)}")
    await _render_builder(callback, state)


@router.callback_query(AdminDiscountStates.builder, F.data == "disc_adm:bld:first")
async def toggle_builder_first(callback: types.CallbackQuery, state: FSMContext) -> None:
    d = await state.get_data()
    nxt = not bool(d.get("first_purchase_only", False))
    await state.update_data(first_purchase_only=nxt)
    await callback.answer(f"فقط خرید اول: {'روشن ✅' if nxt else 'خاموش 🔴'}")
    await _render_builder(callback, state)


@router.callback_query(AdminDiscountStates.builder, F.data == "disc_adm:bld:value")
async def edit_builder_value(callback: types.CallbackQuery, state: FSMContext) -> None:
    d = await state.get_data()
    await state.set_state(AdminDiscountStates.editing_field)
    await state.update_data(edit_mode="builder", edit_field="value")
    dtype = d.get("discount_type", "PERCENT")
    prompt = "درصد جدید (۱ تا ۱۰۰) را ارسال کنید:" if dtype == "PERCENT" else "مبلغ ثابت جدید (تومان) را ارسال کنید:"
    await callback.answer()
    await _safe_edit(
        callback,
        f"✏️ <b>ویرایش مقدار تخفیف</b>\n\n{prompt}",
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="disc_adm:bld_back")]]),
    )


def _field_prompt_and_kb(field: str, back_cb: str, prefix: str) -> tuple[str, InlineKeyboardMarkup]:
    rows: list[list[InlineKeyboardButton]] = []
    if field == "max_d":
        text = "🛡 <b>سقف تخفیف (فقط برای تخفیف درصدی):</b>\nمبلغ سقف را به تومان ارسال کنید یا انتخاب نمایید:"
        rows = [
            [
                InlineKeyboardButton(text="بدون سقف", callback_data=f"{prefix}:0"),
                InlineKeyboardButton(text="50,000 ت", callback_data=f"{prefix}:50000"),
                InlineKeyboardButton(text="100,000 ت", callback_data=f"{prefix}:100000"),
            ],
            [
                InlineKeyboardButton(text="150,000 ت", callback_data=f"{prefix}:150000"),
                InlineKeyboardButton(text="200,000 ت", callback_data=f"{prefix}:200000"),
                InlineKeyboardButton(text="300,000 ت", callback_data=f"{prefix}:300000"),
            ],
        ]
    elif field == "min_o":
        text = "📉 <b>حداقل مبلغ سفارش:</b>\nحداقل مبلغ را به تومان ارسال کنید یا انتخاب نمایید:"
        rows = [
            [
                InlineKeyboardButton(text="بدون حداقل", callback_data=f"{prefix}:0"),
                InlineKeyboardButton(text="100,000 ت", callback_data=f"{prefix}:100000"),
                InlineKeyboardButton(text="200,000 ت", callback_data=f"{prefix}:200000"),
            ],
            [
                InlineKeyboardButton(text="300,000 ت", callback_data=f"{prefix}:300000"),
                InlineKeyboardButton(text="400,000 ت", callback_data=f"{prefix}:400000"),
                InlineKeyboardButton(text="500,000 ت", callback_data=f"{prefix}:500000"),
            ],
        ]
    elif field == "max_u":
        text = "👥 <b>سقف کل تعداد استفاده:</b>\nعدد دلخواه را ارسال کنید (<code>0</code> = نامحدود):"
        rows = [
            [
                InlineKeyboardButton(text="نامحدود", callback_data=f"{prefix}:0"),
                InlineKeyboardButton(text="1 بار", callback_data=f"{prefix}:1"),
                InlineKeyboardButton(text="5 بار", callback_data=f"{prefix}:5"),
                InlineKeyboardButton(text="10 بار", callback_data=f"{prefix}:10"),
            ],
            [
                InlineKeyboardButton(text="25 بار", callback_data=f"{prefix}:25"),
                InlineKeyboardButton(text="50 بار", callback_data=f"{prefix}:50"),
                InlineKeyboardButton(text="100 بار", callback_data=f"{prefix}:100"),
                InlineKeyboardButton(text="500 بار", callback_data=f"{prefix}:500"),
            ],
        ]
    elif field == "per_u":
        text = "👤 <b>سقف استفاده به ازای هر کاربر:</b>\nعدد دلخواه را ارسال کنید (<code>0</code> = نامحدود):"
        rows = [
            [
                InlineKeyboardButton(text="1 بار (پیشنهادی)", callback_data=f"{prefix}:1"),
                InlineKeyboardButton(text="2 بار", callback_data=f"{prefix}:2"),
            ],
            [
                InlineKeyboardButton(text="3 بار", callback_data=f"{prefix}:3"),
                InlineKeyboardButton(text="5 بار", callback_data=f"{prefix}:5"),
                InlineKeyboardButton(text="نامحدود", callback_data=f"{prefix}:0"),
            ],
        ]
    elif field == "exp":
        text = (
            "⏰ <b>زمان انقضای کد تخفیف (ساعت ایران):</b>\n"
            "از دکمه‌ها انتخاب کنید یا دستی ارسال کنید:\n"
            "▫️ <code>24h</code> (۲۴ ساعت) | <code>7d</code> یا <code>7</code> (۷ روز)\n"
            "▫️ <code>2026-12-31 23:59</code> | <code>0</code> (بدون انقضا)"
        )
        rows = [
            [
                InlineKeyboardButton(text="بدون انقضا", callback_data=f"{prefix}:0"),
                InlineKeyboardButton(text="۲۴ ساعت", callback_data=f"{prefix}:24h"),
                InlineKeyboardButton(text="۳ روز", callback_data=f"{prefix}:3d"),
            ],
            [
                InlineKeyboardButton(text="۷ روز", callback_data=f"{prefix}:7d"),
                InlineKeyboardButton(text="۱۴ روز", callback_data=f"{prefix}:14d"),
                InlineKeyboardButton(text="۳۰ روز", callback_data=f"{prefix}:30d"),
            ],
            [
                InlineKeyboardButton(text="۹۰ روز", callback_data=f"{prefix}:90d"),
            ],
        ]
    elif field == "start":
        text = (
            "▶️ <b>زمان شروع اعتبار (ساعت ایران):</b>\n"
            "برای فعال‌سازی فوری <code>0</code> بزنید یا زمان دلخواه ارسال کنید:\n"
            "▫️ <code>12h</code> | <code>2d</code> | <code>2026-12-25 00:00</code>"
        )
        rows = [
            [
                InlineKeyboardButton(text="همین الان", callback_data=f"{prefix}:0"),
                InlineKeyboardButton(text="۱۲ ساعت دیگر", callback_data=f"{prefix}:12h"),
                InlineKeyboardButton(text="فردا (۲۴ ساعت)", callback_data=f"{prefix}:24h"),
            ],
        ]
    elif field == "tuid":
        text = (
            "🔒 <b>محدودکردن کد به یک کاربر خاص:</b>\n"
            "آیدی عددی تلگرام کاربر را ارسال کنید (مثلاً <code>6465999269</code>) یا <code>0</code> بزنید تا برای همه مجاز باشد:"
        )
        rows = [
            [InlineKeyboardButton(text="همه کاربران (حذف محدودیت)", callback_data=f"{prefix}:0")],
        ]
    else:
        text = "📝 <b>توضیحات / عنوان کمپین:</b>\nیک یادداشت کوتاه ارسال کنید (مثلاً: کمپین یلدا ۱۴۰۵) یا <code>-</code> بفرستید تا خالی شود:"
        rows = [
            [InlineKeyboardButton(text="پاک کردن توضیحات", callback_data=f"{prefix}:-")],
        ]

    rows.append([InlineKeyboardButton(text="🔙 بازگشت", callback_data=back_cb)])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(
    AdminDiscountStates.builder,
    F.data.in_({
        "disc_adm:bld:max_d",
        "disc_adm:bld:min_o",
        "disc_adm:bld:max_u",
        "disc_adm:bld:per_u",
        "disc_adm:bld:exp",
        "disc_adm:bld:start",
        "disc_adm:bld:tuid",
        "disc_adm:bld:desc",
    }),
)
async def ask_builder_field(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    field = callback.data.split(":")[2]
    await state.set_state(AdminDiscountStates.editing_field)
    await state.update_data(edit_mode="builder", edit_field=field)
    text, markup = _field_prompt_and_kb(field, "disc_adm:bld_back", "disc_adm:fval")
    await callback.answer()
    await _safe_edit(callback, text, markup)


@router.callback_query(F.data == "disc_adm:bld_back")
async def back_to_builder(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    await callback.answer()
    await _render_builder(callback, state)


async def _apply_field_value(
    field: str,
    raw: str,
    state: FSMContext,
) -> tuple[bool, str, Any]:
    """Validates and parses a field value for builder or existing discount edit."""
    if field == "value":
        d = await state.get_data()
        dtype = d.get("discount_type", "PERCENT")
        val = parse_digits_int(raw)
        if dtype == "PERCENT":
            if val is None or val < 1 or val > 100:
                return False, "درصد تخفیف باید عددی بین ۱ تا ۱۰۰ باشد.", None
            return True, "", ("percent", val)
        if val is None or val < 1000 or val > 50_000_000:
            return False, "مبلغ ثابت باید بین ۱,۰۰۰ تا ۵۰,۰۰۰,۰۰۰ تومان باشد.", None
        return True, "", ("fixed_amount_toman", val)
    if field == "max_d":
        val = parse_digits_int(raw)
        if val is None or val < 0:
            return False, "لطفاً یک مبلغ معتبر به تومان (یا 0 برای بدون سقف) وارد کنید.", None
        return True, "", ("max_discount_toman", val)
    if field == "min_o":
        val = parse_digits_int(raw)
        if val is None or val < 0:
            return False, "لطفاً یک مبلغ معتبر به تومان (یا 0 برای بدون حداقل) وارد کنید.", None
        return True, "", ("min_order_toman", val)
    if field == "max_u":
        val = parse_digits_int(raw)
        if val is None or val < 0:
            return False, "لطفاً یک عدد صحیح غیرمنفی (یا 0 برای نامحدود) وارد کنید.", None
        return True, "", ("max_usage", val)
    if field == "per_u":
        val = parse_digits_int(raw)
        if val is None or val < 0:
            return False, "لطفاً یک عدد صحیح غیرمنفی (یا 0 برای نامحدود) وارد کنید.", None
        return True, "", ("per_user_limit", val)
    if field in ("exp", "start"):
        ok, dt_utc, info = parse_expiry_input(raw)
        if not ok:
            return False, info, None
        col = "expire_at" if field == "exp" else "starts_at"
        return True, "", (col, dt_utc)
    if field == "tuid":
        val = parse_digits_int(raw)
        if val is None or val < 0:
            return False, "آیدی عددی تلگرام نامعتبر است (یا 0 برای همه کاربران).", None
        return True, "", ("target_user_id", val if val > 0 else None)
    if field == "desc":
        clean = "" if raw.strip() in ("-", "0", "ندارد") else raw.strip()[:250]
        return True, "", ("description", clean)
    return False, "فیلد نامعتبر است.", None


async def _commit_field_update(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
    raw_value: str,
) -> None:
    d = await state.get_data()
    mode = d.get("edit_mode", "builder")
    field = d.get("edit_field", "")
    ok, err, parsed = await _apply_field_value(field, raw_value, state)
    if not ok:
        if isinstance(update, types.CallbackQuery):
            await update.answer(err[:180], show_alert=True)
        else:
            await update.answer(f"❌ {err}", parse_mode="HTML")
        return

    col, val = parsed
    if mode == "builder":
        if col in ("expire_at", "starts_at"):
            iso_key = f"{col}_iso"
            await state.update_data(**{iso_key: val.isoformat() if val else None})
        else:
            await state.update_data(**{col: val})
        if isinstance(update, types.CallbackQuery):
            await update.answer("✅ اعمال شد")
        await _render_builder(update, state)
    else:
        code = d.get("edit_code", "")
        async with AsyncSessionLocal() as session:
            disc = await session.get(Discount, code)
            if not disc:
                if isinstance(update, types.CallbackQuery):
                    await update.answer("کد یافت نشد.", show_alert=True)
                else:
                    await update.answer("❌ کد یافت نشد.")
                return
            setattr(disc, col, val)
            disc.updated_at = datetime.utcnow()
            await session.commit()
        await state.clear()
        if isinstance(update, types.CallbackQuery):
            await update.answer("✅ ذخیره شد")
        await _show_discount_detail(update, code)


@router.callback_query(AdminDiscountStates.editing_field, F.data.startswith("disc_adm:fval:"))
async def process_field_preset(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    raw_val = callback.data.split(":", 2)[2]
    await _commit_field_update(callback, state, raw_val)


@router.message(AdminDiscountStates.editing_field, F.text)
async def process_field_text(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id):
        return
    await _commit_field_update(message, state, message.text)


@router.callback_query(AdminDiscountStates.builder, F.data == "disc_adm:save")
async def save_new_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    d = await state.get_data()
    code = normalize_promo_code(d.get("code", ""))
    if not is_valid_promo_code_format(code):
        await callback.answer("کد نامعتبر است.", show_alert=True)
        return

    starts_at = datetime.fromisoformat(d["starts_at_iso"]) if d.get("starts_at_iso") else None
    expire_at = datetime.fromisoformat(d["expire_at_iso"]) if d.get("expire_at_iso") else None
    if starts_at and expire_at and expire_at <= starts_at:
        await callback.answer("⚠️ زمان انقضا باید بعد از زمان شروع باشد!", show_alert=True)
        return

    now = datetime.utcnow()
    async with AsyncSessionLocal() as session:
        if await session.get(Discount, code):
            await callback.answer("⚠️ این کد قبلاً ثبت شده است!", show_alert=True)
            return
        disc = Discount(
            code=code,
            discount_type=d.get("discount_type", "PERCENT"),
            percent=int(d.get("percent", 0)),
            fixed_amount_toman=int(d.get("fixed_amount_toman", 0)),
            max_discount_toman=int(d.get("max_discount_toman", 0)),
            min_order_toman=int(d.get("min_order_toman", 0)),
            max_usage=int(d.get("max_usage", 0)),
            used_count=0,
            per_user_limit=int(d.get("per_user_limit", 1)),
            applies_to=d.get("applies_to", "ALL"),
            target_os=d.get("target_os", "ALL"),
            first_purchase_only=bool(d.get("first_purchase_only", False)),
            target_user_id=d.get("target_user_id"),
            description=d.get("description", ""),
            created_by=callback.from_user.id,
            starts_at=starts_at,
            expire_at=expire_at,
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        session.add(disc)
        await session.commit()

    await state.clear()
    await callback.answer("✅ کد تخفیف با موفقیت ساخته شد!")
    await _show_discount_detail(callback, code, banner="🎉 <b>کد تخفیف با موفقیت ایجاد و فعال گردید!</b>\n\n")


# ══════════════════════════════════════════════════════════════
# List & Search & Detail Card
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("disc_adm:list:"))
async def list_discounts(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        return
    parts = callback.data.split(":")
    flt = parts[2] if len(parts) > 2 else "all"
    page = max(0, int(parts[3])) if len(parts) > 3 and parts[3].isdigit() else 0

    now = datetime.utcnow()
    async with AsyncSessionLocal() as session:
        stmt = select(Discount)
        if flt == "active":
            stmt = stmt.where(
                Discount.is_active.is_(True),
                ((Discount.starts_at.is_(None)) | (Discount.starts_at <= now)),
                ((Discount.expire_at.is_(None)) | (Discount.expire_at > now)),
                ((Discount.max_usage == 0) | (Discount.used_count < Discount.max_usage)),
            )
        elif flt == "inactive":
            stmt = stmt.where(
                (Discount.is_active.is_(False))
                | ((Discount.starts_at.is_not(None)) & (Discount.starts_at > now))
                | ((Discount.expire_at.is_not(None)) & (Discount.expire_at <= now))
                | ((Discount.max_usage > 0) & (Discount.used_count >= Discount.max_usage))
            )
        all_rows = (await session.execute(stmt)).scalars().all()

    # Sort: newest first (fallback to code)
    all_rows.sort(key=lambda x: (x.created_at or datetime.min, x.code), reverse=True)
    total = len(all_rows)
    total_pages = max(1, (total + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = min(page, total_pages - 1)
    chunk = all_rows[page * ITEMS_PER_PAGE : (page + 1) * ITEMS_PER_PAGE]

    flt_label = {"all": "همه", "active": "فعال", "inactive": "غیرفعال/منقضی"}.get(flt, "همه")
    text = (
        f"📋 <b>لیست کدهای تخفیف ({flt_label})</b>\n"
        f"تعداد: <b>{total:,}</b> کد | صفحه <b>{page + 1}/{total_pages}</b>\n\n"
        "روی هر کد بزنید تا آمار و مدیریت کامل آن باز شود:"
    )

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=("• همه •" if flt == "all" else "همه"),
                callback_data="disc_adm:list:all:0",
            ),
            InlineKeyboardButton(
                text=("• فعال •" if flt == "active" else "فعال"),
                callback_data="disc_adm:list:active:0",
            ),
            InlineKeyboardButton(
                text=("• غیرفعال •" if flt == "inactive" else "غیرفعال"),
                callback_data="disc_adm:list:inactive:0",
            ),
        ]
    ]

    for disc in chunk:
        emoji, _ = get_discount_status_badge(disc)
        val_short = format_discount_value_short(disc)
        quota_str = f"{disc.used_count}/{disc.max_usage}" if disc.max_usage > 0 else f"{disc.used_count}/∞"
        rows.append([
            InlineKeyboardButton(
                text=f"{emoji} {disc.code}  |  {val_short}  |  {quota_str}",
                callback_data=f"disc_adm:view:{disc.code}",
            )
        ])

    if not chunk:
        text += "\n\n<i>هیچ کدی در این دسته یافت نشد.</i>"

    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="⬅️ قبلی", callback_data=f"disc_adm:list:{flt}:{page - 1}"))
    if page + 1 < total_pages:
        nav_row.append(InlineKeyboardButton(text="بعدی ➡️", callback_data=f"disc_adm:list:{flt}:{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(text="➕ کد جدید", callback_data="disc_adm:new"),
        InlineKeyboardButton(text="🔙 بازگشت", callback_data="disc_adm:home"),
    ])

    await callback.answer()
    await _safe_edit(callback, text, InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "disc_adm:search")
async def ask_search_code(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    await state.set_state(AdminDiscountStates.searching_code)
    await callback.answer()
    await _safe_edit(
        callback,
        "🔍 <b>جستجوی کد تخفیف</b>\n\nنام کد تخفیف مورد نظر را ارسال فرمایید:",
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="disc_adm:home")]]),
    )


@router.message(AdminDiscountStates.searching_code, F.text)
async def process_search_code(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id):
        return
    code = normalize_promo_code(message.text)
    async with AsyncSessionLocal() as session:
        disc = await session.get(Discount, code)
    if not disc:
        await message.answer(
            f"❌ کد <code>{html_escape(code)}</code> یافت نشد. کد دیگری ارسال کنید:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="disc_adm:home")]]),
        )
        return
    await state.clear()
    await _show_discount_detail(message, code)


@router.callback_query(F.data.startswith("disc_adm:view:"))
async def view_discount_cb(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    await state.clear()
    code = callback.data.split(":", 2)[2]
    await callback.answer()
    await _show_discount_detail(callback, code)


async def _show_discount_detail(
    update: types.Message | types.CallbackQuery,
    code: str,
    banner: str = "",
) -> None:
    bot = update.bot
    bot_username = await _get_bot_username(bot)

    async with AsyncSessionLocal() as session:
        disc = await session.get(Discount, code)
        if not disc:
            msg = "❌ این کد تخفیف یافت نشد یا حذف شده است."
            if isinstance(update, types.CallbackQuery):
                await _safe_edit(
                    update,
                    msg,
                    InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت", callback_data="disc_adm:home")]]),
                )
            else:
                await update.answer(msg)
            return
        st = await get_discount_detailed_stats(session, code)

    emoji, status_lbl = get_discount_status_badge(disc)
    quota_str = f"{disc.used_count:,} / {disc.max_usage:,}" if disc.max_usage > 0 else f"{disc.used_count:,} / نامحدود"
    per_user_str = f"{disc.per_user_limit:,} بار" if disc.per_user_limit > 0 else "نامحدود"
    min_str = f"{disc.min_order_toman:,} تومان" if disc.min_order_toman > 0 else "ندارد"
    uid_str = f"<code>{disc.target_user_id}</code>" if disc.target_user_id else "همه کاربران"
    rem_str = format_remaining_time(disc.expire_at)
    deep_link = f"https://t.me/{bot_username}?start=promo_{disc.code}"

    text = (
        f"{banner}"
        f"🏷 <b>کد تخفیف:</b> <code>{html_escape(disc.code)}</code>  ({emoji} <b>{status_lbl}</b>)\n\n"
        f"💰 <b>مقدار:</b> {format_discount_value(disc)}\n"
        f"🎯 <b>محدوده:</b> {format_scope_fa(disc.applies_to)}\n"
        f"📱 <b>سیستم‌عامل:</b> {format_os_fa(disc.target_os)}\n"
        f"📉 <b>حداقل سفارش:</b> {min_str}\n"
        f"👥 <b>سقف کل (مصرف+رزرو):</b> {quota_str}\n"
        f"👤 <b>سقف هر کاربر:</b> {per_user_str}\n"
        f"🥇 <b>فقط خرید اول:</b> {'بله' if disc.first_purchase_only else 'خیر'}\n"
        f"🔒 <b>کاربر اختصاصی:</b> {uid_str}\n"
        f"▶️ <b>شروع:</b> {format_iran_dt(disc.starts_at)}\n"
        f"⏰ <b>انقضا:</b> {format_iran_dt(disc.expire_at)} <i>({rem_str})</i>\n"
        + (f"📝 <b>توضیحات:</b> <i>{html_escape(disc.description)}</i>\n" if disc.description else "")
        + "\n📊 <b>آمار زنده:</b>\n"
        f"▫️ مصرف قطعی: <b>{st['used_count']:,}</b> | رزرو فعلی: <b>{st['reserved_count']:,}</b> | آزادشده: <b>{st['released_count']:,}</b>\n"
        f"▫️ کاربران یکتا: <b>{st['unique_users']:,} نفر</b>\n"
        f"▫️ کل تخفیف داده‌شده: <b>{st['total_discount_given']:,} تومان</b>\n"
        f"▫️ درآمد ایجادشده: <b>{st['total_revenue']:,} تومان</b>\n\n"
        f"🔗 <b>لینک فعال‌سازی مستقیم:</b>\n<code>{deep_link}</code>"
    )

    toggle_btn = (
        InlineKeyboardButton(text="🔴 غیرفعال کردن", callback_data=f"disc_adm:toggle:{disc.code}")
        if disc.is_active
        else InlineKeyboardButton(text="🟢 فعال کردن", callback_data=f"disc_adm:toggle:{disc.code}")
    )

    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [toggle_btn, InlineKeyboardButton(text="📣 متن تبلیغاتی", callback_data=f"disc_adm:share:{disc.code}")],
            [
                InlineKeyboardButton(text="✏️ سقف کل", callback_data=f"disc_adm:edit:{disc.code}:max_u"),
                InlineKeyboardButton(text="✏️ هر کاربر", callback_data=f"disc_adm:edit:{disc.code}:per_u"),
                InlineKeyboardButton(text="✏️ انقضا", callback_data=f"disc_adm:edit:{disc.code}:exp"),
            ],
            [
                InlineKeyboardButton(text="✏️ حداقل سفارش", callback_data=f"disc_adm:edit:{disc.code}:min_o"),
                InlineKeyboardButton(text="✏️ توضیحات", callback_data=f"disc_adm:edit:{disc.code}:desc"),
            ],
            [
                InlineKeyboardButton(text="📜 تاریخچه مصرف", callback_data=f"disc_adm:hist:{disc.code}"),
                InlineKeyboardButton(text="🗑 حذف کد", callback_data=f"disc_adm:del_ask:{disc.code}"),
            ],
            [
                InlineKeyboardButton(text="📋 لیست کدها", callback_data="disc_adm:list:all:0"),
                InlineKeyboardButton(text="🔙 منوی تخفیف‌ها", callback_data="disc_adm:home"),
            ],
        ]
    )

    if isinstance(update, types.CallbackQuery):
        await _safe_edit(update, text, markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data.startswith("disc_adm:toggle:"))
async def toggle_discount_active(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    async with AsyncSessionLocal() as session:
        disc = await session.get(Discount, code)
        if not disc:
            await callback.answer("کد یافت نشد.", show_alert=True)
            return
        disc.is_active = not disc.is_active
        disc.updated_at = datetime.utcnow()
        new_state = disc.is_active
        await session.commit()
    await callback.answer(f"وضعیت کد: {'فعال 🟢' if new_state else 'غیرفعال 🔴'}")
    await _show_discount_detail(callback, code)


@router.callback_query(F.data.startswith("disc_adm:edit:"))
async def ask_edit_existing_field(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    _, _, code, field = callback.data.split(":", 3)
    await state.set_state(AdminDiscountStates.editing_field)
    await state.update_data(edit_mode="existing", edit_code=code, edit_field=field)
    text, markup = _field_prompt_and_kb(field, f"disc_adm:view:{code}", "disc_adm:fval")
    await callback.answer()
    await _safe_edit(callback, f"🏷 کد: <code>{html_escape(code)}</code>\n\n{text}", markup)


@router.callback_query(F.data.startswith("disc_adm:share:"))
async def share_promo_template(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    bot_username = await _get_bot_username(callback.bot)
    async with AsyncSessionLocal() as session:
        disc = await session.get(Discount, code)
    if not disc:
        await callback.answer("کد یافت نشد.", show_alert=True)
        return
    deep_link = f"https://t.me/{bot_username}?start=promo_{disc.code}"
    exp_line = f"\n⏰ اعتبار تا: {format_iran_dt(disc.expire_at)}" if disc.expire_at else ""
    min_line = f"\n📉 حداقل خرید: {disc.min_order_toman:,} تومان" if disc.min_order_toman > 0 else ""
    quota_line = f"\n⚡️ ظرفیت محدود: {disc.max_usage} نفر" if disc.max_usage > 0 else ""
    promo_text = (
        f"🎁 <b>هدیه ویژه نت ملی³⁶⁹ — {format_discount_value(disc)}!</b>\n\n"
        f"🎯 قابل استفاده در: {format_scope_short_fa(disc.applies_to)}"
        f"{min_line}{quota_line}{exp_line}\n\n"
        f"🔑 کد تخفیف: <code>{html_escape(disc.code)}</code>\n"
        f"🚀 لینک فعال‌سازی مستقیم:\n{deep_link}"
    )
    await callback.answer("متن تبلیغاتی آماده شد ✅")
    await callback.message.answer(
        promo_text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت به کد", callback_data=f"disc_adm:view:{code}")]]
        ),
    )


@router.callback_query(F.data.startswith("disc_adm:hist:"))
async def view_discount_history(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    async with AsyncSessionLocal() as session:
        usages = (
            await session.execute(
                select(DiscountUsage)
                .where(DiscountUsage.discount_code == code)
                .order_by(desc(DiscountUsage.id))
                .limit(15)
            )
        ).scalars().all()

    status_map = {"USED": "✅ مصرف‌شده", "RESERVED": "⏳ رزروشده", "RELEASED": "↩️ آزادشده"}
    lines = [f"📜 <b>تاریخچه مصرف کد <code>{html_escape(code)}</code> (۱۵ مورد آخر):</b>\n"]
    if not usages:
        lines.append("<i>هنوز هیچ استفاده‌ای برای این کد ثبت نشده است.</i>")
    else:
        for u in usages:
            s_lbl = status_map.get(u.status, u.status)
            dt_str = format_iran_dt(u.used_at or u.created_at)
            lines.append(
                f"• {s_lbl} | <code>{u.order_id or '-'}</code> ({u.order_type})\n"
                f"  👤 <code>{u.user_id}</code> | تخفیف: <b>{u.discount_amount_toman:,} ت</b> | "
                f"نهایی: <b>{u.final_amount_toman:,} ت</b>\n"
                f"  🕒 {dt_str}"
            )

    await callback.answer()
    await _safe_edit(
        callback,
        "\n".join(lines)[:4000],
        InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت به کد", callback_data=f"disc_adm:view:{code}")]]
        ),
    )


@router.callback_query(F.data.startswith("disc_adm:del_ask:"))
async def ask_delete_discount(callback: types.CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    async with AsyncSessionLocal() as session:
        st = await get_discount_detailed_stats(session, code)

    if st["total_history"] > 0:
        msg = (
            f"⚠️ کد <code>{html_escape(code)}</code> دارای <b>{st['total_history']} سابقه مصرف</b> است.\n\n"
            "برای حفظ دقیق سوابق مالی، این کد <b>حذف فیزیکی نمی‌شود</b> و به‌صورت امن <b>غیرفعال (آرشیو)</b> می‌گردد.\n\n"
            "آیا مطمئن هستید؟"
        )
        btn_txt = "🗄 تایید و غیرفعال‌سازی"
    else:
        msg = f"🗑 آیا از حذف کامل کد تخفیف <code>{html_escape(code)}</code> مطمئن هستید؟"
        btn_txt = "🗑 بله، حذف شود"

    await callback.answer()
    await _safe_edit(
        callback,
        msg,
        InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=btn_txt, callback_data=f"disc_adm:del_yes:{code}")],
                [InlineKeyboardButton(text="❌ انصراف", callback_data=f"disc_adm:view:{code}")],
            ]
        ),
    )


@router.callback_query(F.data.startswith("disc_adm:del_yes:"))
async def confirm_delete_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    code = callback.data.split(":", 2)[2]
    async with AsyncSessionLocal() as session:
        disc = await session.get(Discount, code)
        if not disc:
            await callback.answer("کد یافت نشد.", show_alert=True)
            return
        st = await get_discount_detailed_stats(session, code)
        if st["total_history"] > 0:
            disc.is_active = False
            disc.updated_at = datetime.utcnow()
            await session.commit()
            toast = "🗄 کد آرشیو و غیرفعال شد (سوابق مالی محفوظ ماند)."
        else:
            await session.execute(delete(Discount).where(Discount.code == code))
            await session.commit()
            toast = "🗑 کد تخفیف به‌طور کامل حذف شد."

    await callback.answer(toast, show_alert=True)
    await show_discounts_dashboard(callback, state)


# ══════════════════════════════════════════════════════════════
# Batch Generator (Generate 1..100 unique promo codes in one shot)
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "disc_adm:batch")
async def start_batch_discounts(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        return
    await state.set_state(AdminDiscountStates.batch_config)
    await callback.answer()
    text = (
        "⚡ <b>ساخت دسته‌ای کدهای تخفیف (Batch Generator)</b>\n\n"
        "اطلاعات را در یک خط با علامت <code>|</code> ارسال فرمایید:\n"
        "<code>تعداد | پیشوند | مقدار | سقف_هر_کد | اعتبار_به_روز</code>\n\n"
        "▫️ <b>مثال درصدی (۱۰ کد ۲۰٪ یک‌بارمصرف، ۷ روز اعتبار):</b>\n"
        "<code>10 | GIFT | 20% | 1 | 7</code>\n\n"
        "▫️ <b>مثال مبلغ ثابت (۵ کد ۵۰ هزار تومانی، ۳۰ روز اعتبار):</b>\n"
        "<code>5 | VIP | 50000 | 1 | 30</code>\n\n"
        "▫️ <b>مثال نامحدود زمانی (بدون انقضا = 0):</b>\n"
        "<code>20 | PROMO | 15% | 1 | 0</code>"
    )
    await _safe_edit(
        callback,
        text,
        InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ انصراف", callback_data="disc_adm:home")]]),
    )


@router.message(AdminDiscountStates.batch_config, F.text)
async def process_batch_discounts(message: types.Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id):
        return

    raw = to_ascii_digits(message.text or "").strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) != 5:
        await message.answer(
            "❌ فرمت نامعتبر است. دقیقاً ۵ بخش با علامت <code>|</code> ارسال کنید:\n"
            "<code>10 | GIFT | 20% | 1 | 7</code>",
            parse_mode="HTML",
        )
        return

    count = parse_digits_int(parts[0])
    prefix = normalize_promo_code(parts[1]) or "NM"
    val_raw = parts[2].replace(",", "").replace("،", "").replace(" ", "")
    max_usage = parse_digits_int(parts[3])
    exp_days = parse_digits_int(parts[4])

    if not count or count < 1 or count > 100:
        await message.answer("❌ تعداد کدها باید بین ۱ تا ۱۰۰ باشد.")
        return
    if max_usage is None or max_usage < 0:
        await message.answer("❌ سقف استفاده هر کد نامعتبر است (0 = نامحدود).")
        return
    if exp_days is None or exp_days < 0 or exp_days > 3650:
        await message.answer("❌ مدت اعتبار (روز) نامعتبر است (0 = بدون انقضا).")
        return

    if val_raw.endswith("%") or val_raw.endswith("٪"):
        pct = parse_digits_int(val_raw[:-1])
        if pct is None or pct < 1 or pct > 100:
            await message.answer("❌ درصد تخفیف باید بین ۱ تا ۱۰۰ باشد.")
            return
        dtype, percent_val, fixed_val = "PERCENT", pct, 0
    else:
        amt = parse_digits_int(val_raw)
        if amt is None or amt < 1000 or amt > 50_000_000:
            await message.answer("❌ مبلغ ثابت باید بین ۱,۰۰۰ تا ۵۰,۰۰۰,۰۰۰ تومان (یا درصد با <code>%</code>) باشد.", parse_mode="HTML")
            return
        dtype, percent_val, fixed_val = "FIXED", 0, amt

    now = datetime.utcnow()
    expire_at = (now + timedelta(days=exp_days)) if exp_days > 0 else None
    bot_username = await _get_bot_username(message.bot)
    created_codes: list[str] = []

    async with AsyncSessionLocal() as session:
        for _ in range(count):
            code = generate_promo_code(prefix, 6)
            while code in created_codes or await session.get(Discount, code):
                code = generate_promo_code(prefix, 6)
            disc = Discount(
                code=code,
                discount_type=dtype,
                percent=percent_val,
                fixed_amount_toman=fixed_val,
                max_discount_toman=0,
                min_order_toman=0,
                max_usage=max_usage,
                used_count=0,
                per_user_limit=1,
                applies_to="ALL",
                target_os="ALL",
                first_purchase_only=False,
                description=f"Batch {prefix}",
                created_by=message.from_user.id,
                expire_at=expire_at,
                is_active=True,
                created_at=now,
                updated_at=now,
            )
            session.add(disc)
            created_codes.append(code)
        await session.commit()

    await state.clear()
    val_label = f"{percent_val}٪" if dtype == "PERCENT" else f"{fixed_val:,} تومان"
    exp_label = format_iran_dt(expire_at) if expire_at else "بدون انقضا"

    preview_codes = "\n".join(f"<code>{c}</code>" for c in created_codes[:30])
    extra_note = f"\n<i>... و {len(created_codes) - 30} کد دیگر داخل فایل پیوست</i>" if len(created_codes) > 30 else ""

    await message.answer(
        f"✅ <b>{len(created_codes)} کد تخفیف با موفقیت ساخته شد!</b>\n\n"
        f"▫️ مقدار: <b>{val_label}</b>\n"
        f"▫️ سقف هر کد: <b>{'نامحدود' if max_usage == 0 else max_usage}</b>\n"
        f"▫️ اعتبار تا: <b>{exp_label}</b>\n\n"
        f"{preview_codes}{extra_note}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔙 بازگشت به مدیریت تخفیف‌ها", callback_data="disc_adm:home")]]
        ),
    )

    file_content = "\n".join(
        f"{c} | https://t.me/{bot_username}?start=promo_{c}" for c in created_codes
    ).encode("utf-8")
    await message.answer_document(
        document=BufferedInputFile(file_content, filename=f"promos_{prefix}_{len(created_codes)}.txt"),
        caption=f"📄 لیست کامل {len(created_codes)} کد تخفیف همراه با لینک فعال‌سازی مستقیم",
    )
