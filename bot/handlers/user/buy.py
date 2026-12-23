from __future__ import annotations

import random
import string
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from typing import Any, Optional

from aiogram import F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from loguru import logger

from bot.config import is_admin_user, settings
from bot.db.crud import (
    _gen_order_id,
    atomic_confirm_order,
    atomic_transition_order_status,
    create_order,
    create_subscription,
    deduct_wallet_balance,
    get_order,
    get_or_create_user,
    get_pending_order_for_user,
    get_plan,
    get_setting,
    get_user,
    set_order_receipt,
    set_order_status,
)
from sqlalchemy import select
from bot.db.database import AsyncSessionLocal
from bot.db.models import Order, OrderStatus, PaymentMethod, Plan
from bot.keyboards.user_kb import (
    admin_order_kb,
    after_delivery_kb,
    cancel_kb,
    config_name_kb,
    delivery_choice_kb,
    discount_cancel_kb,
    os_plans_kb,
    os_selection_kb,
    payment_kb,
    pending_order_kb,
    single_mode_kb,
)
from bot.services.admin_sync import (
    save_admin_receipt_messages,
    update_all_admin_receipt_messages,
)
from bot.services.discounts import (
    evaluate_discount_readonly,
    format_discount_breakdown_lines,
    mark_discount_receipt_submitted,
    normalize_promo_code,
    release_discount_for_order,
    reserve_discount_in_tx,
)
from bot.services.pasarguard import panel
from bot.services.qr import make_qr_bytes
from bot.states.fsm import BuyStates

router = Router(name="buy")

# ─────────────────────────────────────────────────────────────
# OS-Specific Plan Catalog (Android & iOS)
# ─────────────────────────────────────────────────────────────

OS_PLANS_CATALOG: dict[str, list[dict[str, Any]]] = {
    "android": [
        {
            "key": "android_50gb_1m",
            "btn_text": "1 ماه | 50 گیگ | 259ت",
            "duration": 30,
            "data_gb": 50,
            "price": 259000,
            "template_id": 5,
            "title": "۱ ماهه ۵۰ گیگ (اندروید)",
            "tier_title": "تک‌کاربره",
        },
        {
            "key": "android_90gb_2m",
            "btn_text": "2 ماه | 90 گیگ | 385ت",
            "duration": 60,
            "data_gb": 90,
            "price": 385000,
            "template_id": 15,
            "title": "۲ ماهه ۹۰ گیگ (اندروید)",
            "tier_title": "تک‌کاربره",
        },
        {
            "key": "android_150gb_3m",
            "btn_text": "3 ماه | 150 گیگ | 420ت",
            "duration": 90,
            "data_gb": 150,
            "price": 420000,
            "template_id": 16,
            "title": "۳ ماهه ۱۵۰ گیگ (اندروید)",
            "tier_title": "تک‌کاربره",
        },
    ],
    "ios": [
        {
            "key": "ios_50gb_1m",
            "btn_text": "1 ماه | 50 گیگ | 319ت",
            "duration": 30,
            "data_gb": 50,
            "price": 319000,
            "template_id": 5,
            "title": "۱ ماهه ۵۰ گیگ (آیفون)",
            "tier_title": "تک‌کاربره",
        },
        {
            "key": "ios_90gb_2m",
            "btn_text": "2 ماه | 90 گیگ | 435ت",
            "duration": 60,
            "data_gb": 90,
            "price": 435000,
            "template_id": 15,
            "title": "۲ ماهه ۹۰ گیگ (آیفون)",
            "tier_title": "تک‌کاربره",
        },
        {
            "key": "ios_150gb_3m",
            "btn_text": "3 ماه | 150 گیگ | 500ت",
            "duration": 90,
            "data_gb": 150,
            "price": 500000,
            "template_id": 16,
            "title": "۳ ماهه ۱۵۰ گیگ (آیفون)",
            "tier_title": "تک‌کاربره",
        },
        {
            "key": "ios_unlimited_6m_3u",
            "btn_text": "نامحدود | 6 ماه | 3 کاربر",
            "duration": 180,
            "data_gb": 0,
            "price": 1500000,
            "template_id": 26,
            "title": "۶ ماهه نامحدود ۳ کاربر (آیفون)",
            "tier_title": "۳ کاربره",
        },
    ],
}

ALL_OS_PLANS: dict[str, dict[str, Any]] = {
    p["key"]: p
    for plist in OS_PLANS_CATALOG.values()
    for p in plist
}


async def get_or_create_db_plan(session: Any, plan_meta: dict[str, Any]) -> int:
    name = plan_meta["title"]
    res = await session.execute(select(Plan).where(Plan.name == name))
    p = res.scalar_one_or_none()
    if p:
        p.price_toman = plan_meta["price"]
        p.data_gb = float(plan_meta["data_gb"])
        p.duration_days = plan_meta["duration"]
        p.pasarguard_template_id = plan_meta["template_id"]
        p.is_active = True
        p.show_in_menu = True
        await session.commit()
        return p.id

    p = Plan(
        name=name,
        pasarguard_template_id=plan_meta["template_id"],
        data_gb=float(plan_meta["data_gb"]),
        duration_days=plan_meta["duration"],
        price_toman=plan_meta["price"],
        is_active=True,
        show_in_menu=True,
    )
    session.add(p)
    await session.commit()
    await session.refresh(p)
    return p.id


def parse_expire_ts(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(val)
    if isinstance(val, str):
        val = val.strip()
        if val.isdigit():
            return datetime.fromtimestamp(int(val))
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def build_delivery_caption(
    amount_toman: int,
    service_code: str,
    duration_days: int,
    data_gb: float,
    sub_url: str,
    location: str = "نت ملی",
    tier_name: str = "تک‌کاربره",
    original_amount: Optional[int] = None,
    discount_code: Optional[str] = None,
    discount_amount: int = 0,
) -> str:
    gb_text = "نامحدود" if data_gb == 0 else f"{data_gb:.0f} گیگ"
    day_text = "نامحدود" if duration_days == 0 else f"{duration_days} روزه"

    if discount_code and discount_amount > 0 and original_amount is not None:
        safe_code = html_escape(discount_code)
        cost_block = (
            f"▫️ 💵 قیمت اصلی : <s>{original_amount:,} تومان</s>\n"
            f"▫️ 🎁 کد تخفیف (<code>{safe_code}</code>) : <b>-{discount_amount:,} تومان</b>\n"
            f"▫️ 💰 مبلغ پرداختی : <b>{amount_toman:,} تومان</b>"
            + (" <i>(رایگان 🎉)</i>" if amount_toman == 0 else "")
            + "\n"
        )
    else:
        cost_block = f"▫️ 💰 هزینه سرویس : <b>{amount_toman:,} تومان</b>\n"

    return (
        "✅ <b>فاکتور با موفقیت پرداخت گردید و سرویس شما فعال گردید</b>\n\n"
        "🔑 <b>اطلاعات سرویس شما :</b>\n\n"
        f"▫️ 📊 مشخصات / کاربر : <b>{tier_name}</b>\n"
        f"{cost_block}"
        f"▫️ 🔑 کد سرویس : <code>{html_escape(service_code)}</code>\n"
        f"▫️ 🗓 دوره پرداخت : <b>{day_text}</b>\n"
        f"▫️ 🚗 ترافیک : <b>{gb_text}</b>\n"
        "▫️ ⏳ زمان ساخت : <b>در عرض ۲ ثانیه</b>\n"
        f"▫️ 💎 لوکیشن : <b>{location}</b>\n\n"
        "🔗 <b>لینک سرویس شما :</b>\n"
        f"<code>{sub_url}</code>"
    )


# ══════════════════════════════════════════════════════════════
# Step 1 — Location Selection (Matches Image 1)
# ══════════════════════════════════════════════════════════════

@router.message(F.text.in_({"🚀 خرید سرویس جدید", "🛍️ خرید سرویس"}))
@router.callback_query(F.data == "buy:start")
@router.callback_query(F.data == "buy:back_to_loc")
@router.callback_query(F.data.startswith("buy:promo:"))
async def buy_start(update: types.Message | types.CallbackQuery, state: FSMContext) -> None:
    pre_promo_code: Optional[str] = None
    if isinstance(update, types.CallbackQuery) and update.data and update.data.startswith("buy:promo:"):
        pre_promo_code = normalize_promo_code(update.data.split(":", 2)[2])
    await state.clear()
    user_id = update.from_user.id

    async with AsyncSessionLocal() as session:
        user = await get_or_create_user(
            session,
            telegram_id=user_id,
            username=update.from_user.username,
            full_name=update.from_user.full_name,
        )
        if user and user.is_blocked:
            msg = "⛔️ حساب شما مسدود شده است. برای اطلاعات بیشتر با پشتیبانی تماس بگیرید."
            if isinstance(update, types.CallbackQuery):
                await update.answer(msg, show_alert=True)
            else:
                await update.answer(msg)
            return

        existing = await get_pending_order_for_user(session, user_id)
        if existing:
            warn = (
                f"⚠️ شما یک سفارش معلق با کد <code>{existing.id}</code> دارید.\n"
                "آیا می‌خواهید آن را لغو کنید و سفارش جدید ثبت کنید؟"
            )
            markup = pending_order_kb(existing.id)
            if isinstance(update, types.CallbackQuery):
                await update.answer()
                await update.message.edit_text(warn, parse_mode="HTML", reply_markup=markup)
            else:
                await update.answer(warn, parse_mode="HTML", reply_markup=markup)
            return

    if pre_promo_code:
        await state.update_data(pre_promo_code=pre_promo_code)

    await state.set_state(BuyStates.choosing_mode)
    text = "💎 لوکیشن سرویست رو انتخاب کن :"
    if pre_promo_code:
        text = (
            f"🎁 کد تخفیف <code>{html_escape(pre_promo_code)}</code> برای این خرید آماده است و در مرحله پیش‌فاکتور اعمال می‌شود.\n\n"
            + text
        )
    markup = single_mode_kb()

    if isinstance(update, types.CallbackQuery):
        await update.answer()
        await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data.startswith("cancel_order:"))
async def cancel_existing_order(callback: types.CallbackQuery, state: FSMContext) -> None:
    order_id = callback.data.split(":")[1]
    async with AsyncSessionLocal() as session:
        order = await get_order(session, order_id)
        if not order or order.user_id != callback.from_user.id:
            await callback.answer("سفارش یافت نشد.", show_alert=True)
            return
        if order.status == OrderStatus.RECEIPT_SENT:
            await callback.answer(
                "⏳ فیش این سفارش ارسال شده و در حال بررسی مدیریت است. امکان لغو خودکار وجود ندارد.",
                show_alert=True,
            )
            return
        moved = await atomic_transition_order_status(
            session,
            order_id,
            [OrderStatus.PENDING, OrderStatus.AWAITING_RECEIPT],
            OrderStatus.EXPIRED,
            commit=False,
        )
        if moved:
            await release_discount_for_order(session, order_id, commit=False)
            await session.commit()
        else:
            await session.rollback()
    await callback.answer("سفارش قبلی لغو شد ✅")
    await buy_start(callback, state)


# ══════════════════════════════════════════════════════════════
# Step 2 — OS Selection (Matches Image 2)
# ══════════════════════════════════════════════════════════════

@router.callback_query(BuyStates.choosing_mode, F.data.in_({"buy:loc:national", "mode:national"}))
@router.callback_query(F.data == "buy:back_to_os")
async def choose_os_step(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.update_data(location_title="نت ملی")
    await state.set_state(BuyStates.choosing_os)

    text = "🕰 خب حالا سرویس رو برای چه مدت لازم داری؟"
    markup = os_selection_kb()

    await callback.answer()
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


# ══════════════════════════════════════════════════════════════
# Step 3 — OS Plans Selection (Matches Image 3 for iOS & Image 4 for Android)
# ══════════════════════════════════════════════════════════════

@router.callback_query(BuyStates.choosing_os, F.data.in_({"buy:os:android", "buy:os:ios"}))
@router.callback_query(F.data == "buy:back_to_plans")
async def choose_plan_step(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if callback.data in ("buy:os:android", "buy:os:ios"):
        os_name = "android" if callback.data == "buy:os:android" else "ios"
        await state.update_data(os_name=os_name)
    else:
        os_name = data.get("os_name", "android")

    await state.set_state(BuyStates.choosing_plan)
    text = "💎 خب حالا سرویس رو برای چند کاربر لازم داری؟"
    markup = os_plans_kb(os_name)

    await callback.answer()
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


# ══════════════════════════════════════════════════════════════
# Step 4 — Plan Chosen -> Config Name Prompt
# ══════════════════════════════════════════════════════════════

@router.callback_query(BuyStates.choosing_plan, F.data.startswith("buy:plan:"))
async def choose_plan_selected(callback: types.CallbackQuery, state: FSMContext) -> None:
    plan_key = callback.data.split(":")[2]
    plan_meta = ALL_OS_PLANS.get(plan_key)

    if not plan_meta:
        await callback.answer("پلن یافت نشد.", show_alert=True)
        return

    data = await state.get_data()
    os_name = data.get("os_name", "android")

    await state.update_data(
        plan_key=plan_key,
        os_name=os_name,
        plan_title=plan_meta["title"],
        btn_text=plan_meta["btn_text"],
        duration=plan_meta["duration"],
        data_gb=plan_meta["data_gb"],
        base_price=plan_meta["price"],
        final_price=plan_meta["price"],
        template_id=plan_meta["template_id"],
        tier_title=plan_meta["tier_title"],
        discount_code=None,
        discount_amount=0,
        discount_percent=0,
    )
    await state.set_state(BuyStates.entering_config_name)

    text = (
        f"📦 پلن: <b>{plan_meta['btn_text']}</b>\n"
        f"💰 مبلغ: <b>{plan_meta['price']:,} تومان</b>\n\n"
        "✏️ <b>انتخاب نام دلخواه برای کانفیگ:</b>\n\n"
        "📌 پیشوند شناسه همواره با <code>Netmeli-</code> آغاز می‌شود (مثال: <code>Netmeli-pro</code>).\n\n"
        "می‌توانید یک نام دلخواه انگلیسی ارسال کنید، یا روی <b>«🎲 تولید نام تصادفی»</b> بزنید:"
    )
    markup = config_name_kb()
    await callback.answer()
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


async def show_pre_invoice(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
    notice: Optional[str] = None,
) -> None:
    data = await state.get_data()
    plan_key = data.get("plan_key", "")
    plan_meta = ALL_OS_PLANS.get(plan_key)
    orig_price = plan_meta["price"] if plan_meta else int(data.get("base_price", 0))
    config_name = data.get("config_name", "Netmeli-user")
    location_title = data.get("location_title", "نت ملی")
    os_name = data.get("os_name", "android")
    os_title = "اندروید (Android)" if os_name == "android" else "آیفون (iOS)"
    btn_text = data.get("btn_text", "سرویس اختصاصی")
    tier_title = data.get("tier_title", "تک‌کاربره")

    user_id = update.from_user.id
    discount_code = data.get("discount_code")
    discount_amount = int(data.get("discount_amount", 0))
    final_price = orig_price
    pre_promo_code = data.get("pre_promo_code")
    promo_note = notice

    async with AsyncSessionLocal() as session:
        user = await get_user(session, user_id)

        # Auto-evaluate promo code coming from deep-link OR re-verify currently applied code (read-only)
        candidate_code = discount_code or pre_promo_code
        if candidate_code:
            ev = await evaluate_discount_readonly(
                session,
                raw_code=candidate_code,
                user_id=user_id,
                original_amount=orig_price,
                scope="BUY",
                target_os=os_name,
            )
            if ev.ok:
                discount_code = ev.code
                discount_amount = ev.discount_amount
                final_price = ev.final_amount
                await state.update_data(
                    base_price=orig_price,
                    discount_code=ev.code,
                    discount_amount=ev.discount_amount,
                    discount_percent=ev.effective_percent,
                    final_price=ev.final_amount,
                    pre_promo_code=None,
                )
                if pre_promo_code and not promo_note:
                    promo_note = f"🎁 کد تخفیف <code>{html_escape(ev.code)}</code> به‌صورت خودکار اعمال شد!"
            else:
                discount_code = None
                discount_amount = 0
                final_price = orig_price
                await state.update_data(
                    base_price=orig_price,
                    discount_code=None,
                    discount_amount=0,
                    discount_percent=0,
                    final_price=orig_price,
                    pre_promo_code=None,
                )
                if not promo_note:
                    promo_note = f"⚠️ کد تخفیف <code>{html_escape(candidate_code)}</code> اعمال نشد: {ev.error_message}"
        else:
            await state.update_data(base_price=orig_price, final_price=orig_price)

    price_block = format_discount_breakdown_lines(
        original_amount=orig_price,
        discount_code=discount_code,
        discount_amount=discount_amount,
        final_amount=final_price,
    )
    note_header = f"{promo_note}\n\n" if promo_note else ""
    action_prompt = (
        "روی دکمه زیر بزنید تا سرویس شما به‌صورت رایگان فعال شود:"
        if final_price == 0
        else "روش پرداخت مورد نظر را انتخاب نمایید:"
    )

    text = (
        f"{note_header}"
        "📋 <b>پیش‌فاکتور نهایی سفارش نت ملی³⁶⁹:</b>\n\n"
        f"▫️ 💎 وضعیت لوکیشن: <b>{location_title}</b>\n"
        f"▫️ 📱 سیستم‌عامل: <b>{os_title}</b>\n"
        f"▫️ 📦 پلن انتخابی: <b>{btn_text}</b>\n"
        f"▫️ 👥 مشخصات: <b>{tier_title}</b>\n"
        f"▫️ 🔑 شناسه کانفیگ: <code>{html_escape(config_name)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{price_block}\n\n"
        f"{action_prompt}"
    )

    markup = payment_kb(
        wallet_balance=user.balance_toman if user else 0,
        final_price=final_price,
        discount_code=discount_code,
    )
    await state.set_state(BuyStates.choosing_payment)

    if isinstance(update, types.CallbackQuery):
        try:
            await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            await update.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(BuyStates.entering_config_name, F.data == "cfg_name:random")
async def random_config_name(callback: types.CallbackQuery, state: FSMContext) -> None:
    sfx = "".join(random.choices(string.ascii_lowercase + string.digits, k=5))
    config_name = f"Netmeli-{sfx}"
    await state.update_data(config_name=config_name)
    await callback.answer("🎲 نام تصادفی تولید شد!")
    await show_pre_invoice(callback, state)


@router.message(BuyStates.entering_config_name, F.text)
async def custom_config_name_message(message: types.Message, state: FSMContext) -> None:
    digit_map = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    raw = message.text.translate(digit_map).strip()
    allowed_ascii = set(string.ascii_letters + string.digits + "-_")
    clean = "".join(c for c in raw if c in allowed_ascii).strip("-_")
    if not clean:
        await message.answer(
            "❌ نام کانفیگ فقط باید با <b>حروف و اعداد انگلیسی</b> باشد (مثلاً <code>amin</code> یا <code>pro123</code>).\n"
            "لطفاً دوباره ارسال کنید یا روی <b>«🎲 تولید نام تصادفی»</b> بزنید:",
            parse_mode="HTML",
        )
        return

    lower = clean.lower()
    if lower == "netmeli" or lower.startswith("netmeli-") or lower.startswith("netmeli_"):
        suffix = clean[8:].strip("-_") if len(clean) > 7 else ""
        if not suffix:
            await message.answer(
                "❌ لطفاً بعد از <code>Netmeli-</code> یک نام انگلیسی کوتاه هم اضافه کنید (مثلاً <code>Netmeli-amin</code>):",
                parse_mode="HTML",
            )
            return
        config_name = f"Netmeli-{suffix[:40]}"
    else:
        config_name = f"Netmeli-{clean[:40]}"

    await state.update_data(config_name=config_name)
    await show_pre_invoice(message, state)


# ══════════════════════════════════════════════════════════════
# Discount Code (Read-Only Preview -> Atomic Reserve/Consume at Pay)
# ══════════════════════════════════════════════════════════════

@router.callback_query(BuyStates.choosing_payment, F.data == "pay:discount")
async def ask_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(BuyStates.entering_discount)
    await callback.message.edit_text(
        "🎁 <b>ثبت کد تخفیف</b>\n\n"
        "لطفاً کد تخفیف خود را ارسال فرمایید:\n"
        "<i>(کد تخفیف تا لحظه نهایی‌سازی پرداخت از سهمیه شما کسر نمی‌شود)</i>",
        parse_mode="HTML",
        reply_markup=discount_cancel_kb("discount:cancel"),
    )


@router.callback_query(F.data == "discount:cancel")
async def cancel_discount_entry(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("plan_key"):
        await callback.answer("نشست خرید منقضی شده است.", show_alert=True)
        await buy_start(callback, state)
        return
    await callback.answer("به پیش‌فاکتور بازگشتید.")
    await show_pre_invoice(callback, state)


@router.callback_query(BuyStates.choosing_payment, F.data == "discount:remove")
async def remove_discount_entry(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    plan_meta = ALL_OS_PLANS.get(data.get("plan_key", ""))
    orig_price = plan_meta["price"] if plan_meta else int(data.get("base_price", 0))
    await state.update_data(
        discount_code=None,
        discount_amount=0,
        discount_percent=0,
        final_price=orig_price,
        pre_promo_code=None,
    )
    await callback.answer("کد تخفیف حذف شد.")
    await show_pre_invoice(callback, state, notice="🗑 کد تخفیف از پیش‌فاکتور حذف گردید.")


@router.message(BuyStates.entering_discount, F.text)
async def process_discount(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    plan_key = data.get("plan_key", "")
    plan_meta = ALL_OS_PLANS.get(plan_key)
    if not plan_meta:
        await state.clear()
        await message.answer("⚠️ نشست خرید منقضی شده است. لطفاً مجدداً از منوی اصلی خرید کنید.")
        return

    orig_price = plan_meta["price"]
    os_name = data.get("os_name", "android")

    async with AsyncSessionLocal() as session:
        ev = await evaluate_discount_readonly(
            session,
            raw_code=message.text,
            user_id=message.from_user.id,
            original_amount=orig_price,
            scope="BUY",
            target_os=os_name,
        )

    if not ev.ok:
        await message.answer(
            f"❌ <b>کد تخفیف اعمال نشد!</b>\n\n▫️ {ev.error_message}\n\n"
            "لطفاً کد دیگری ارسال کنید یا به پیش‌فاکتور بازگردید:",
            parse_mode="HTML",
            reply_markup=discount_cancel_kb("discount:cancel"),
        )
        return

    await state.update_data(
        base_price=orig_price,
        discount_code=ev.code,
        discount_amount=ev.discount_amount,
        discount_percent=ev.effective_percent,
        final_price=ev.final_amount,
        pre_promo_code=None,
    )
    await show_pre_invoice(
        message,
        state,
        notice=(
            f"✅ کد تخفیف <code>{html_escape(ev.code)}</code> "
            f"(<b>{ev.discount_label}</b>) با موفقیت روی پیش‌فاکتور اعمال شد!"
        ),
    )


# ══════════════════════════════════════════════════════════════
# Payment: Card-to-Card (Atomic Coupon Reservation inside TX)
# ══════════════════════════════════════════════════════════════

@router.callback_query(BuyStates.choosing_payment, F.data == "pay:card")
async def pay_card(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    plan_key = data.get("plan_key", "")
    plan_meta = ALL_OS_PLANS.get(plan_key)
    if not plan_meta:
        await callback.answer("نشست خرید منقضی شده است.", show_alert=True)
        await buy_start(callback, state)
        return

    orig_price = plan_meta["price"]
    os_name = data.get("os_name", "android")
    discount_code = data.get("discount_code")
    config_name = data.get("config_name", "Netmeli-user")
    expiry = datetime.utcnow() + timedelta(minutes=settings.order_expiry_minutes)

    final_price = orig_price
    discount_amount = 0
    discount_percent = 0
    applied_code: Optional[str] = None

    async with AsyncSessionLocal() as session:
        existing_pending = await get_pending_order_for_user(session, callback.from_user.id)
        if existing_pending:
            await callback.answer(
                f"شما یک سفارش معلق ({existing_pending.id}) دارید.", show_alert=True
            )
            return

        order_id = _gen_order_id()
        while await session.get(Order, order_id):
            order_id = _gen_order_id()

        if discount_code:
            ev, usage = await reserve_discount_in_tx(
                session,
                raw_code=discount_code,
                user_id=callback.from_user.id,
                original_amount=orig_price,
                order_id=order_id,
                order_type="BUY",
                target_os=os_name,
                usage_status="RESERVED",
            )
            if not ev.ok or not usage:
                await state.update_data(
                    discount_code=None,
                    discount_amount=0,
                    discount_percent=0,
                    final_price=orig_price,
                )
                await callback.answer(f"⚠️ {ev.error_message[:180]}", show_alert=True)
                await show_pre_invoice(
                    callback,
                    state,
                    notice=f"⚠️ کد تخفیف <code>{html_escape(discount_code)}</code> دیگر معتبر نیست: {ev.error_message}",
                )
                return

            if ev.final_amount <= 0:
                await session.rollback()
                await state.update_data(
                    discount_code=ev.code,
                    discount_amount=ev.discount_amount,
                    discount_percent=ev.effective_percent,
                    final_price=0,
                )
                await callback.answer("🎉 این سفارش رایگان است! از دکمه دریافت رایگان استفاده کنید.", show_alert=True)
                await show_pre_invoice(callback, state)
                return

            applied_code = ev.code
            discount_amount = ev.discount_amount
            discount_percent = ev.effective_percent
            final_price = ev.final_amount

        card_number = await get_setting(session, "BANK_CARD", "5047061679003620")
        bank_name = await get_setting(session, "BANK_NAME", "شهر")
        card_holder = await get_setting(session, "CARD_HOLDER", "محمد امین خالقی")

        # Lookup/create plan inside same transaction without premature commit
        res_p = await session.execute(select(Plan).where(Plan.name == plan_meta["title"]))
        db_plan = res_p.scalar_one_or_none()
        if db_plan:
            db_plan.price_toman = plan_meta["price"]
            db_plan.data_gb = float(plan_meta["data_gb"])
            db_plan.duration_days = plan_meta["duration"]
            db_plan.pasarguard_template_id = plan_meta["template_id"]
            db_plan.is_active = True
            db_plan.show_in_menu = True
            await session.flush()
            db_plan_id = db_plan.id
        else:
            db_plan = Plan(
                name=plan_meta["title"],
                pasarguard_template_id=plan_meta["template_id"],
                data_gb=float(plan_meta["data_gb"]),
                duration_days=plan_meta["duration"],
                price_toman=plan_meta["price"],
                is_active=True,
                show_in_menu=True,
            )
            session.add(db_plan)
            await session.flush()
            db_plan_id = db_plan.id

        order = await create_order(
            session,
            user_id=callback.from_user.id,
            plan_id=db_plan_id,
            amount_toman=final_price,
            original_amount_toman=orig_price,
            discount_code=applied_code,
            discount_amount_toman=discount_amount,
            discount_applied=discount_percent,
            expires_at=expiry,
            custom_config_name=config_name,
            status=OrderStatus.AWAITING_RECEIPT,
            payment_method=PaymentMethod.CARD,
            order_id=order_id,
            commit=False,
        )
        await session.commit()

    await state.update_data(order_id=order.id)
    await state.set_state(BuyStates.awaiting_receipt)

    discount_info = ""
    if applied_code and discount_amount > 0:
        discount_info = (
            f"💵 قیمت اصلی: <s>{orig_price:,} تومان</s>\n"
            f"🎁 کد تخفیف (<code>{html_escape(applied_code)}</code>): <b>-{discount_amount:,} تومان</b>\n"
        )

    await callback.answer()
    await callback.message.edit_text(
        f"💳 <b>پرداخت کارت به کارت</b>\n\n"
        f"لطفاً مبلغ را به شماره کارت زیر واریز فرمایید:\n\n"
        f"{discount_info}"
        f"💰 مبلغ قابل پرداخت (تومان):\n<code>{final_price}</code>\n"
        f"<i>(معادل {final_price:,} تومان)</i>\n\n"
        f"💳 شماره کارت بانکی:\n<code>{card_number}</code>\n"
        f"🏦 بانک: <b>{bank_name}</b>\n"
        f"👤 به نام: <b>{card_holder}</b>\n\n"
        f"👆 <i>(برای کپی کردن کافیست روی مبلغ یا شماره کارت لمس کنید)</i>\n\n"
        f"⏳ مهلت پرداخت: <b>{settings.order_expiry_minutes} دقیقه</b>\n"
        f"📌 کد سفارش شما: <code>{order.id}</code>\n"
        f"🔑 نام کانفیگ درخواستی: <code>{html_escape(config_name)}</code>\n\n"
        f"پس از واریز، لطفاً <b>عکس فیش پرداختی</b> را همینجا ارسال نمایید:",
        parse_mode="HTML",
        reply_markup=cancel_kb(),
    )


# ══════════════════════════════════════════════════════════════
# Payment: Wallet Balance or 100%-Discount Free Order (Atomic TX)
# ══════════════════════════════════════════════════════════════

@router.callback_query(BuyStates.choosing_payment, F.data == "pay:wallet")
async def pay_wallet(callback: types.CallbackQuery, state: FSMContext) -> None:
    await _pay_buy_instant(callback, state, is_free_expected=False)


@router.callback_query(BuyStates.choosing_payment, F.data == "pay:free")
async def pay_free(callback: types.CallbackQuery, state: FSMContext) -> None:
    await _pay_buy_instant(callback, state, is_free_expected=True)


async def _pay_buy_instant(
    callback: types.CallbackQuery,
    state: FSMContext,
    is_free_expected: bool,
) -> None:
    data = await state.get_data()
    plan_key = data.get("plan_key", "")
    plan_meta = ALL_OS_PLANS.get(plan_key)
    if not plan_meta:
        await callback.answer("نشست خرید منقضی شده است.", show_alert=True)
        await buy_start(callback, state)
        return

    config_name = data.get("config_name", "Netmeli-user")
    os_name = data.get("os_name", "android")
    discount_code = data.get("discount_code")
    orig_price = plan_meta["price"]
    template_id = plan_meta["template_id"]
    duration = plan_meta["duration"]
    data_gb = plan_meta["data_gb"]
    tier_title = plan_meta["tier_title"]
    location_title = data.get("location_title", "نت ملی")
    user_id = callback.from_user.id

    final_price = orig_price
    discount_amount = 0
    discount_percent = 0
    applied_code: Optional[str] = None

    async with AsyncSessionLocal() as session:
        order_id = _gen_order_id()
        while await session.get(Order, order_id):
            order_id = _gen_order_id()

        if discount_code:
            ev, usage = await reserve_discount_in_tx(
                session,
                raw_code=discount_code,
                user_id=user_id,
                original_amount=orig_price,
                order_id=order_id,
                order_type="BUY",
                target_os=os_name,
                usage_status="USED",
            )
            if not ev.ok or not usage:
                await state.update_data(
                    discount_code=None,
                    discount_amount=0,
                    discount_percent=0,
                    final_price=orig_price,
                )
                await callback.answer(f"⚠️ {ev.error_message[:180]}", show_alert=True)
                await show_pre_invoice(
                    callback,
                    state,
                    notice=f"⚠️ کد تخفیف <code>{html_escape(discount_code)}</code> دیگر معتبر نیست: {ev.error_message}",
                )
                return

            applied_code = ev.code
            discount_amount = ev.discount_amount
            discount_percent = ev.effective_percent
            final_price = ev.final_amount

        if is_free_expected and final_price > 0:
            await session.rollback()
            await state.update_data(final_price=final_price)
            await callback.answer("⚠️ مبلغ این سفارش صفر نیست. لطفاً روش پرداخت را انتخاب کنید.", show_alert=True)
            await show_pre_invoice(callback, state)
            return

        if final_price > 0:
            desc = f"خرید سرویس {plan_meta['title']} ({config_name})"
            if applied_code:
                desc = f"{desc} [تخفیف: {applied_code}]"
            new_bal = await deduct_wallet_balance(
                session,
                user_id=user_id,
                amount_toman=final_price,
                description=desc,
                commit=False,
            )
            if new_bal is None:
                await session.rollback()
                await callback.answer("⚠️ موجودی کیف پول شما برای این خرید کافی نیست.", show_alert=True)
                return

        res_p = await session.execute(select(Plan).where(Plan.name == plan_meta["title"]))
        db_plan = res_p.scalar_one_or_none()
        if db_plan:
            db_plan.price_toman = plan_meta["price"]
            db_plan.data_gb = float(plan_meta["data_gb"])
            db_plan.duration_days = plan_meta["duration"]
            db_plan.pasarguard_template_id = plan_meta["template_id"]
            db_plan.is_active = True
            db_plan.show_in_menu = True
            await session.flush()
            db_plan_id = db_plan.id
        else:
            db_plan = Plan(
                name=plan_meta["title"],
                pasarguard_template_id=plan_meta["template_id"],
                data_gb=float(plan_meta["data_gb"]),
                duration_days=plan_meta["duration"],
                price_toman=plan_meta["price"],
                is_active=True,
                show_in_menu=True,
            )
            session.add(db_plan)
            await session.flush()
            db_plan_id = db_plan.id

        order = await create_order(
            session,
            user_id=user_id,
            plan_id=db_plan_id,
            amount_toman=final_price,
            original_amount_toman=orig_price,
            discount_code=applied_code,
            discount_amount_toman=discount_amount,
            discount_applied=discount_percent,
            custom_config_name=config_name,
            status=OrderStatus.PROVISIONING,
            payment_method=PaymentMethod.FREE if final_price == 0 else PaymentMethod.WALLET,
            order_id=order_id,
            commit=False,
        )
        await session.commit()

    await state.clear()
    await callback.answer(
        "🎉 کد تخفیف تایید شد. در حال صدور کانفیگ رایگان..."
        if final_price == 0
        else "✅ مبلغ کسر شد. در حال صدور کانفیگ..."
    )

    try:
        user_data = await panel.create_user_from_template(
            template_id=template_id,
            telegram_id=order.user_id,
            note=f"order:{order.id}|user:{order.user_id}",
            custom_username=config_name,
        )
        marzban_username = user_data.get("username", "")

        # Set exact limit and expiry
        modify_payload: dict[str, Any] = {}
        exact_bytes = int(data_gb * (1024**3)) if data_gb > 0 else 0
        modify_payload["data_limit"] = exact_bytes

        if duration > 0:
            exp_dt = datetime.now(timezone.utc) + timedelta(days=duration)
            modify_payload["expire"] = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            modify_payload["status"] = "active"

        await panel.modify_user(marzban_username, modify_payload)
        fresh_user = await panel.get_user(marzban_username, force_fresh=True)

        sub_url = fresh_user.get("subscription_url", "")
        expire_ts = parse_expire_ts(fresh_user.get("expire"))
        data_limit = fresh_user.get("data_limit", exact_bytes)

        async with AsyncSessionLocal() as session:
            await create_subscription(
                session,
                user_id=order.user_id,
                order_id=order.id,
                marzban_username=marzban_username,
                subscription_url=sub_url,
                expire_timestamp=expire_ts,
                data_limit_bytes=data_limit,
            )

        qr_bytes = make_qr_bytes(sub_url)
        caption = build_delivery_caption(
            amount_toman=final_price,
            service_code=marzban_username,
            duration_days=duration,
            data_gb=data_gb,
            sub_url=sub_url,
            location=location_title,
            tier_name=tier_title,
            original_amount=orig_price,
            discount_code=applied_code,
            discount_amount=discount_amount,
        )
        delivery_kb = after_delivery_kb(sub_url)

        await callback.bot.send_photo(
            chat_id=order.user_id,
            photo=BufferedInputFile(qr_bytes, filename="qrcode.png"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=delivery_kb,
        )
        try:
            await callback.message.delete()
        except Exception:
            pass

    except Exception as exc:
        logger.exception(f"Wallet/Free provision failed: {exc}")
        async with AsyncSessionLocal() as session:
            await set_order_status(session, order.id, OrderStatus.PAID_PENDING_PROVISION)
        retry_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔄 تلاش مجدد جهت دریافت کانفیگ",
                        callback_data=f"user_delivery:direct:{order.id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🔙 منوی اصلی",
                        callback_data="buy:cancel",
                    )
                ],
            ]
        )
        pay_note = (
            "🎉 <b>سفارش رایگان شما ثبت شد!</b>\n\n"
            if final_price == 0
            else (
                "🎉 <b>پرداخت شما با موفقیت انجام شد!</b>\n\n"
                f"💵 مبلغ <b>{final_price:,} تومان</b> از موجودی کیف پول شما کسر گردید.\n"
            )
        )
        try:
            await callback.message.edit_text(
                f"{pay_note}"
                f"📌 کد سفارش: <code>{order.id}</code>\n\n"
                f"⏳ مشکلی در دریافت اولیه کانفیگ رخ داد. لطفاً دکمه تلاش مجدد را بزنید:",
                parse_mode="HTML",
                reply_markup=retry_kb,
            )
        except TelegramBadRequest:
            pass


# ══════════════════════════════════════════════════════════════
# Receipt Photo Handler (CRITICAL BUG FIX: state.clear() immediately!)
# ══════════════════════════════════════════════════════════════

@router.message(BuyStates.awaiting_receipt, F.photo)
async def receive_receipt(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    order_id = data.get("order_id")
    file_id = message.photo[-1].file_id

    # CRITICAL: Clear state so user is NEVER stuck in awaiting_receipt!
    await state.clear()

    async with AsyncSessionLocal() as session:
        order = await get_order(session, order_id)
        if not order or order.status not in (OrderStatus.AWAITING_RECEIPT,):
            await message.answer("⚠️ سفارش یافت نشد یا منقضی شده است.")
            return

        await set_order_receipt(session, order_id, file_id, PaymentMethod.CARD)
        await mark_discount_receipt_submitted(session, order_id=order_id)

    discount_admin_line = ""
    if order.discount_code and order.discount_amount_toman > 0:
        orig_amt = order.original_amount_toman or (order.amount_toman + order.discount_amount_toman)
        discount_admin_line = (
            f"💵 قیمت اصلی: {orig_amt:,} تومان\n"
            f"🎁 کد تخفیف: <code>{html_escape(order.discount_code)}</code> "
            f"(-{order.discount_amount_toman:,} تومان)\n"
        )

    admin_text = (
        f"🔔 <b>سفارش جدید {order_id}</b>\n\n"
        f"👤 کاربر: @{message.from_user.username or 'بدون username'} "
        f"(ID: <code>{message.from_user.id}</code>)\n"
        f"🔑 نام درخواستی: <code>{html_escape(order.custom_config_name or 'Netmeli-auto')}</code>\n"
        f"{discount_admin_line}"
        f"💰 مبلغ قابل واریز: <b>{order.amount_toman:,} تومان</b>\n"
        f"📅 زمان: {datetime.now().strftime('%Y/%m/%d — %H:%M')}"
    )

    bot = message.bot
    sent_admin_msgs = []
    for admin_id in settings.owner_ids:
        try:
            m = await bot.send_photo(
                chat_id=admin_id,
                photo=file_id,
                caption=admin_text,
                parse_mode="HTML",
                reply_markup=admin_order_kb(order_id),
            )
            sent_admin_msgs.append(m)
        except Exception as exc:
            logger.warning(f"Could not notify admin {admin_id}: {exc}")

    if sent_admin_msgs:
        async with AsyncSessionLocal() as session:
            await save_admin_receipt_messages(session, f"order:{order_id}", sent_admin_msgs)

    await message.answer(
        f"⏳ <b>فیش واریزی شما دریافت شد</b>\n\n"
        f"پرداخت شما در حال بررسی توسط مدیریت است.\n"
        f"معمولاً در کمتر از ۱۵ دقیقه تایید می‌شود.\n\n"
        f"📌 کد سفارش: <code>{order_id}</code>",
        parse_mode="HTML",
    )


# ══════════════════════════════════════════════════════════════
# Admin: Confirm Order -> Credit Wallet -> Ask User Delivery Choice
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("admin_confirm:"))
async def admin_confirm(callback: types.CallbackQuery) -> None:
    if not is_admin_user(callback.from_user.id):
        await callback.answer("⛔️ شما اجازه این کار را ندارید.", show_alert=True)
        return

    order_id = callback.data.split(":")[1]
    admin_id = callback.from_user.id

    async with AsyncSessionLocal() as session:
        won, user_balance = await atomic_confirm_order(session, order_id, admin_id)
        if not won:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer("⚠️ این سفارش قبلاً توسط ادمین دیگری پردازش شده است.", show_alert=True)
            return

        order = await get_order(session, order_id)
        target_user_id = order.user_id
        amount_toman = order.amount_toman

        base_caption = callback.message.caption or f"سفارش {order_id}"
        confirm_caption = (
            f"{base_caption}\n\n"
            f"✅ <b>سفارش تایید شد!</b>\n"
            f"💰 مبلغ {amount_toman:,} تومان به کیف پول کاربر منظور شد."
        )
        await update_all_admin_receipt_messages(
            callback.bot,
            session,
            f"order:{order_id}",
            confirm_caption,
            callback.from_user,
        )

    await callback.answer("✅ سفارش تایید شد و برای تمام ادمین‌ها بروزرسانی گردید.")

    try:
        await callback.bot.send_message(
            chat_id=target_user_id,
            text=(
                f"🎉 <b>فیش پرداخت شما با موفقیت تایید گردید!</b>\n\n"
                f"💰 مبلغ <b>{amount_toman:,} تومان</b> به کیف پول شما منظور گردید.\n"
                f"💵 موجودی فعلی: <b>{user_balance:,} تومان</b>\n"
                f"📌 کد سفارش: <code>{order_id}</code>\n\n"
                f"آیا مایلید هم‌اکنون کانفیگ اختصاصی شما ساخته و تحویل داده شود یا مبلغ در کیف پول شما باقی بماند؟"
            ),
            parse_mode="HTML",
            reply_markup=delivery_choice_kb(order_id),
        )
    except Exception as exc:
        logger.error(f"Failed to notify user {target_user_id}: {exc}")


@router.callback_query(F.data.startswith("admin_reject:"))
async def admin_reject(callback: types.CallbackQuery) -> None:
    if not is_admin_user(callback.from_user.id):
        await callback.answer("⛔️ شما اجازه این کار را ندارید.", show_alert=True)
        return

    order_id = callback.data.split(":")[1]
    async with AsyncSessionLocal() as session:
        order = await get_order(session, order_id)
        if not order or order.status != OrderStatus.RECEIPT_SENT:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer("⚠️ این سفارش قبلاً پردازش شده یا قابل رد نیست.", show_alert=True)
            return

        moved = await atomic_transition_order_status(
            session,
            order_id,
            [OrderStatus.RECEIPT_SENT],
            OrderStatus.REJECTED,
            commit=False,
        )
        if not moved:
            await session.rollback()
            await callback.answer("⚠️ این سفارش قبلاً توسط ادمین دیگری پردازش شده است.", show_alert=True)
            return

        await release_discount_for_order(session, order_id, commit=False)
        await session.commit()

        base_caption = callback.message.caption or f"سفارش {order_id}"
        reject_caption = (
            f"{base_caption}\n\n"
            f"❌ <b>سفارش رد شد!</b>"
        )
        await update_all_admin_receipt_messages(
            callback.bot,
            session,
            f"order:{order_id}",
            reject_caption,
            callback.from_user,
        )

    await callback.answer("❌ سفارش رد شد و برای تمام ادمین‌ها بروزرسانی گردید.")

    try:
        await callback.bot.send_message(
            chat_id=order.user_id,
            text=(
                f"❌ <b>فیش پرداخت تایید نشد</b>\n\n"
                f"📌 کد سفارش: <code>{order_id}</code>\n\n"
                f"لطفاً فیش معتبر ارسال کنید یا با پشتیبانی تماس بگیرید."
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════
# User Choice: Direct Config Delivery or Save in Wallet
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data.startswith("user_delivery:wallet:"))
async def user_choose_wallet(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("💰 موجودی در کیف پول شما ذخیره شد.")
    await callback.message.edit_text(
        "💰 <b>مبلغ در کیف پول شما محفوظ ماند</b>\n\n"
        "موجودی شما با موفقیت در حسابتان ثبت شد.\n"
        "هر زمان که مایل باشید می‌توانید از منوی اصلی ربات جهت خرید سرویس یا حجم اضافه از آن استفاده کنید. ✅",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("user_delivery:direct:"))
async def user_choose_direct(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    order_id = callback.data.split(":")[2]
    user_id = callback.from_user.id

    async with AsyncSessionLocal() as session:
        order = await get_order(session, order_id)
        if not order or order.user_id != user_id:
            await callback.answer("سفارش یافت نشد.", show_alert=True)
            return

        if order.status == OrderStatus.DELIVERED:
            await callback.answer("این سرویس قبلاً تحویل داده شده است.", show_alert=True)
            return

        if order.status == OrderStatus.PROVISIONING:
            await callback.answer("⏳ سرویس شما هم‌اکنون در حال ساخت است. لطفاً چند لحظه صبر کنید.", show_alert=True)
            return

        if order.status not in (OrderStatus.CONFIRMED, OrderStatus.PAID_PENDING_PROVISION):
            await callback.answer("⚠️ این سفارش آماده تحویل نیست.", show_alert=True)
            return

        needs_wallet_deduct = (order.payment_method == PaymentMethod.CARD and order.amount_toman > 0)
        if needs_wallet_deduct:
            user = await get_user(session, user_id)
            if not user or user.balance_toman < order.amount_toman:
                await callback.answer("⚠️ موجودی کیف پول برای تحویل این سفارش کافی نیست.", show_alert=True)
                return

        locked = await atomic_transition_order_status(
            session,
            order_id,
            [OrderStatus.CONFIRMED, OrderStatus.PAID_PENDING_PROVISION],
            OrderStatus.PROVISIONING,
            commit=True,
        )
        if not locked:
            await callback.answer("⏳ درخواست شما هم‌اکنون در حال پردازش است.", show_alert=True)
            return

        amount_toman = order.amount_toman
        orig_amount = order.original_amount_toman or (order.amount_toman + order.discount_amount_toman)
        disc_code = order.discount_code
        disc_amt = order.discount_amount_toman or 0
        custom_config_name = order.custom_config_name or f"Netmeli-{user_id}"

        plan = await get_plan(session, order.plan_id)
        if plan:
            template_id = plan.pasarguard_template_id
            data_gb = plan.data_gb
            duration_days = plan.duration_days
            tier_name = "۳ کاربره" if "۳ کاربر" in plan.name else "تک‌کاربره"
        else:
            template_id = 5
            data_gb = 50.0
            duration_days = 30
            tier_name = "تک‌کاربره"

    await callback.answer("🚀 در حال صدور کانفیگ اختصاصی شما...")

    try:
        user_data = await panel.create_user_from_template(
            template_id=template_id,
            telegram_id=user_id,
            note=f"order:{order_id}|user:{user_id}",
            custom_username=custom_config_name,
        )
        marzban_username = user_data.get("username", "")

        # Set exact limits and duration
        modify_payload: dict[str, Any] = {}
        exact_bytes = int(data_gb * (1024**3)) if data_gb > 0 else 0
        modify_payload["data_limit"] = exact_bytes

        if duration_days > 0:
            exp_dt = datetime.now(timezone.utc) + timedelta(days=duration_days)
            modify_payload["expire"] = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            modify_payload["status"] = "active"

        await panel.modify_user(marzban_username, modify_payload)
        fresh_user = await panel.get_user(marzban_username, force_fresh=True)

        sub_url = fresh_user.get("subscription_url", "")
        expire_ts = parse_expire_ts(fresh_user.get("expire"))
        data_limit = fresh_user.get("data_limit", exact_bytes)

    except Exception as exc:
        logger.exception(f"User direct provision failed for order {order_id}: {exc}")
        async with AsyncSessionLocal() as session:
            await set_order_status(session, order_id, OrderStatus.PAID_PENDING_PROVISION)
        retry_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔄 تلاش مجدد جهت ساخت و دریافت کانفیگ",
                        callback_data=f"user_delivery:direct:{order_id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="💰 نگه‌داشتن در کیف پول",
                        callback_data=f"user_delivery:wallet:{order_id}",
                    )
                ],
            ]
        )
        try:
            await callback.message.edit_text(
                f"🚨 <b>خطا در ساخت اکانت در پنل!</b>\n\n"
                f"مبلغ <b>{amount_toman:,} تومان</b> در کیف پول شما کاملاً محفوظ است.\n\n"
                f"می‌توانید مجدداً تلاش نمایید یا مبلغ را در کیف پول نگه دارید:",
                parse_mode="HTML",
                reply_markup=retry_kb,
            )
        except TelegramBadRequest:
            pass
        return

    async with AsyncSessionLocal() as session:
        if needs_wallet_deduct:
            bal = await deduct_wallet_balance(
                session,
                user_id=user_id,
                amount_toman=amount_toman,
                description=f"تحویل سفارش {order_id} ({marzban_username})",
                commit=False,
            )
            if bal is None:
                logger.error(f"Insufficient balance on final delivery deduct for order {order_id}")
        await create_subscription(
            session,
            user_id=user_id,
            order_id=order_id,
            marzban_username=marzban_username,
            subscription_url=sub_url,
            expire_timestamp=expire_ts,
            data_limit_bytes=data_limit,
        )

    qr_bytes = make_qr_bytes(sub_url)
    caption = build_delivery_caption(
        amount_toman=amount_toman,
        service_code=marzban_username,
        duration_days=duration_days,
        data_gb=data_gb,
        sub_url=sub_url,
        location="نت ملی",
        tier_name=tier_name,
        original_amount=orig_amount,
        discount_code=disc_code,
        discount_amount=disc_amt,
    )
    delivery_kb = after_delivery_kb(sub_url)

    await callback.bot.send_photo(
        chat_id=user_id,
        photo=BufferedInputFile(qr_bytes, filename="qrcode.png"),
        caption=caption,
        parse_mode="HTML",
        reply_markup=delivery_kb,
    )

    try:
        await callback.message.delete()
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════
# Cancel Handler
# ══════════════════════════════════════════════════════════════

@router.callback_query(F.data == "buy:cancel")
@router.message(Command("cancel"))
async def cancel_buy(update: types.Message | types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    user_id = update.from_user.id
    from bot.config import is_admin_user
    from bot.keyboards.user_kb import main_menu_inline_kb, main_menu_kb
    is_admin = is_admin_user(user_id)
    text = "❌ عملیات لغو شد. به منوی اصلی بازگشتید."
    if isinstance(update, types.CallbackQuery):
        await update.answer()
        await update.message.edit_text(text, reply_markup=main_menu_inline_kb(is_admin=is_admin, user_id=user_id))
    else:
        await update.answer(text, reply_markup=main_menu_kb(is_admin=is_admin, user_id=user_id))
