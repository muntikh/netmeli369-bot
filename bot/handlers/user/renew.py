from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from typing import Optional

from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext
from loguru import logger
from sqlalchemy import case, update

from bot.config import is_admin_user, settings
from bot.db.crud import (
    deduct_wallet_balance,
    get_setting,
    get_subscription,
    get_user,
    get_user_subscriptions,
    refund_wallet_balance,
    release_claim_setting_key,
    try_claim_setting_key,
    update_subscription_renew,
)
from bot.db.database import AsyncSessionLocal
from bot.db.models import Discount, DiscountUsage
from bot.keyboards.user_kb import cancel_kb, discount_cancel_kb, payment_kb
from bot.services.admin_sync import (
    save_admin_receipt_messages,
    update_all_admin_receipt_messages,
)
from bot.services.discounts import (
    evaluate_discount_readonly,
    finalize_discount_usage,
    format_discount_breakdown_lines,
    gen_ref_id,
    mark_discount_receipt_submitted,
    release_discount_usage,
    reserve_discount_in_tx,
)
from bot.services.pasarguard import panel
from bot.states.fsm import RenewStates

router = Router(name="renew")

RENEW_PLANS = {
    30: [
        {"gb": 50, "price": 240000},
        {"gb": 80, "price": 380000},
        {"gb": 100, "price": 480000},
    ],
    60: [
        {"gb": 60, "price": 290000},
        {"gb": 90, "price": 430000},
    ],
    90: [
        {"gb": 70, "price": 340000},
        {"gb": 100, "price": 480000},
    ],
    180: [
        {"gb": 150, "price": 720000},
        {"gb": 200, "price": 960000},
    ],
    365: [
        {"gb": 150, "price": 600000},
        {"gb": 250, "price": 1000000},
        {"gb": 350, "price": 1400000},
    ],
}


def _lookup_renew_price(duration: int, gb: int) -> Optional[int]:
    for opt in RENEW_PLANS.get(duration, []):
        if opt["gb"] == gb:
            return int(opt["price"])
    return None


@router.message(F.text.in_({"♻️ تمدید سرویس", "⚡️ تمدید سرویس", "تمدید سرویس", "تمدید"}))
@router.callback_query(F.data == "renew:start")
async def start_renew(update: types.Message | types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    user_id = update.from_user.id

    async with AsyncSessionLocal() as session:
        subs = await get_user_subscriptions(session, user_id)

    if not subs:
        msg = (
            "⚠️ <b>شما هیچ سرویس فعالی برای تمدید ندارید.</b>\n\n"
            "جهت خرید سرویس جدید می‌توانید از دکمه «🚀 خرید سرویس جدید» استفاده فرمایید."
        )
        if isinstance(update, types.CallbackQuery):
            await update.answer()
            await update.message.edit_text(msg, parse_mode="HTML")
        else:
            await update.answer(msg, parse_mode="HTML")
        return

    if len(subs) == 1:
        sub = subs[0]
        await state.update_data(sub_id=sub.id, username=sub.marzban_username)
        await show_renew_durations(update, sub.marzban_username, state)
        return

    buttons = []
    for s in subs:
        buttons.append([
            types.InlineKeyboardButton(
                text=f"🔑 {s.marzban_username}",
                callback_data=f"renew_svc:{s.id}",
            )
        ])
    buttons.append([types.InlineKeyboardButton(text="❌ انصراف", callback_data="buy:cancel")])

    await state.set_state(RenewStates.choosing_service)
    text = (
        "♻️ <b>تمدید اشتراک نت ملی³⁶⁹</b>\n\n"
        "لطفاً سرویسی که مایل به تمدید آن هستید را انتخاب نمایید:"
    )
    markup = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    if isinstance(update, types.CallbackQuery):
        await update.answer()
        await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data.startswith("svc_renew:"))
async def renew_from_service_card(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    sub_id = int(callback.data.split(":")[1])

    async with AsyncSessionLocal() as session:
        sub = await get_subscription(session, sub_id)

    if not sub or sub.user_id != callback.from_user.id:
        await callback.answer("سرویس یافت نشد.", show_alert=True)
        return

    await state.update_data(sub_id=sub.id, username=sub.marzban_username)
    await show_renew_durations(callback, sub.marzban_username, state)


@router.callback_query(RenewStates.choosing_service, F.data.startswith("renew_svc:"))
async def choose_service_for_renew(callback: types.CallbackQuery, state: FSMContext) -> None:
    sub_id = int(callback.data.split(":")[1])

    async with AsyncSessionLocal() as session:
        sub = await get_subscription(session, sub_id)

    if not sub or sub.user_id != callback.from_user.id:
        await callback.answer("سرویس یافت نشد.", show_alert=True)
        return

    await state.update_data(sub_id=sub.id, username=sub.marzban_username)
    await show_renew_durations(callback, sub.marzban_username, state)


async def show_renew_durations(
    update: types.Message | types.CallbackQuery, username: str, state: FSMContext
) -> None:
    await state.set_state(RenewStates.choosing_duration)

    text = (
        "♻️ <b>انتخاب مدت زمان تمدید:</b>\n\n"
        f"🔑 سرویس هدف: <code>{html_escape(username)}</code>\n\n"
        "مدت زمان تمدید اشتراک خود را مشخص فرمایید:"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text="📅 ۱ ماهه (۳۰ روز)", callback_data="renew_dur:30"),
                types.InlineKeyboardButton(text="🚀 ۲ ماهه (۶۰ روز)", callback_data="renew_dur:60"),
            ],
            [
                types.InlineKeyboardButton(text="⭐️ ۳ ماهه (۹۰ روز)", callback_data="renew_dur:90"),
                types.InlineKeyboardButton(text="🗓 ۶ ماهه (۱۸۰ روز)", callback_data="renew_dur:180"),
            ],
            [
                types.InlineKeyboardButton(text="👑 ۱ ساله (۳۶۵ روز)", callback_data="renew_dur:365"),
            ],
            [
                types.InlineKeyboardButton(text="❌ انصراف", callback_data="buy:cancel"),
            ],
        ]
    )

    if isinstance(update, types.CallbackQuery):
        await update.answer()
        await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(RenewStates.choosing_duration, F.data.startswith("renew_dur:"))
async def choose_renew_duration(callback: types.CallbackQuery, state: FSMContext) -> None:
    duration = int(callback.data.split(":")[1])
    await state.update_data(duration=duration)

    options = RENEW_PLANS.get(duration, RENEW_PLANS[30])

    rows = []
    for opt in options:
        gb = opt["gb"]
        price = opt["price"]
        rows.append([
            types.InlineKeyboardButton(
                text=f"📦 {gb} گیگ — {price:,} تومان",
                callback_data=f"renew_opt:{gb}:{price}",
            )
        ])
    rows.append([types.InlineKeyboardButton(text="🔙 مرحله قبل", callback_data="renew:start")])

    await state.set_state(RenewStates.choosing_plan)
    await callback.answer()
    await callback.message.edit_text(
        f"📦 <b>انتخاب حجم تمدید ({duration} روزه):</b>\n\n"
        "💰 تعرفه هر گیگابایت: ۴,۰۰۰ تومان\n\n"
        "پلن مورد نظر را انتخاب نمایید:",
        parse_mode="HTML",
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows),
    )


async def show_renew_pre_invoice(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
    notice: Optional[str] = None,
) -> None:
    data = await state.get_data()
    username = data.get("username", "")
    duration = int(data.get("duration", 30))
    gb = int(data.get("gb", 50))
    orig_price = _lookup_renew_price(duration, gb)
    if orig_price is None:
        orig_price = int(data.get("base_price", data.get("price", 0)))

    user_id = update.from_user.id
    discount_code = data.get("discount_code")
    discount_amount = int(data.get("discount_amount", 0))
    final_price = orig_price
    promo_note = notice

    async with AsyncSessionLocal() as session:
        user = await get_user(session, user_id)
        user_balance = user.balance_toman if user else 0

        if discount_code:
            ev = await evaluate_discount_readonly(
                session,
                raw_code=discount_code,
                user_id=user_id,
                original_amount=orig_price,
                scope="RENEW",
            )
            if ev.ok:
                discount_code = ev.code
                discount_amount = ev.discount_amount
                final_price = ev.final_amount
                await state.update_data(
                    base_price=orig_price,
                    price=final_price,
                    discount_code=ev.code,
                    discount_amount=ev.discount_amount,
                )
            else:
                discount_code = None
                discount_amount = 0
                final_price = orig_price
                await state.update_data(
                    base_price=orig_price,
                    price=orig_price,
                    discount_code=None,
                    discount_amount=0,
                )
                if not promo_note:
                    promo_note = f"⚠️ کد تخفیف اعمال نشد: {ev.error_message}"
        else:
            await state.update_data(base_price=orig_price, price=orig_price)

    price_block = format_discount_breakdown_lines(
        original_amount=orig_price,
        discount_code=discount_code,
        discount_amount=discount_amount,
        final_amount=final_price,
    )
    note_header = f"{promo_note}\n\n" if promo_note else ""
    action_prompt = (
        "روی دکمه زیر بزنید تا سرویس شما به‌صورت رایگان تمدید شود:"
        if final_price == 0
        else "روش پرداخت را انتخاب نمایید:"
    )

    text = (
        f"{note_header}"
        "📋 <b>پیش‌فاکتور تمدید سرویس:</b>\n\n"
        f"▫️ 🔑 سرویس: <code>{html_escape(username)}</code>\n"
        f"▫️ 🗓 دوره تمدید: <b>{duration} روز</b>\n"
        f"▫️ 🚗 ترافیک شارژ: <b>{gb} گیگابایت</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{price_block}\n\n"
        f"{action_prompt}"
    )

    markup = payment_kb(
        wallet_balance=user_balance,
        final_price=final_price,
        discount_code=discount_code,
        free_cb="renew_pay:free",
        card_cb="renew_pay:card",
        wallet_cb="renew_pay:wallet",
        discount_cb="renew:discount",
        remove_discount_cb="renew:discount:remove",
        cancel_cb="buy:cancel",
    )

    await state.set_state(RenewStates.choosing_payment)
    if isinstance(update, types.CallbackQuery):
        try:
            await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            await update.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(RenewStates.choosing_plan, F.data.startswith("renew_opt:"))
async def choose_renew_opt(callback: types.CallbackQuery, state: FSMContext) -> None:
    parts = callback.data.split(":")
    gb = int(parts[1])
    data = await state.get_data()
    duration = int(data.get("duration", 30))
    catalog_price = _lookup_renew_price(duration, gb)
    if catalog_price is None:
        await callback.answer("پلن تمدید نامعتبر است.", show_alert=True)
        return

    await state.update_data(
        gb=gb,
        base_price=catalog_price,
        price=catalog_price,
        discount_code=None,
        discount_amount=0,
    )
    await callback.answer()
    await show_renew_pre_invoice(callback, state)


# ══════════════════════════════════════════════════════════════
# Discount Code for Renew
# ══════════════════════════════════════════════════════════════

@router.callback_query(RenewStates.choosing_payment, F.data == "renew:discount")
async def ask_renew_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(RenewStates.entering_discount)
    await callback.message.edit_text(
        "🎁 <b>ثبت کد تخفیف تمدید سرویس</b>\n\n"
        "لطفاً کد تخفیف خود را ارسال فرمایید:\n"
        "<i>(کد تخفیف تا لحظه نهایی‌سازی پرداخت مصرف نمی‌شود)</i>",
        parse_mode="HTML",
        reply_markup=discount_cancel_kb("renew:discount:cancel"),
    )


@router.callback_query(F.data == "renew:discount:cancel")
async def cancel_renew_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("sub_id"):
        await callback.answer("نشست تمدید منقضی شده است.", show_alert=True)
        await start_renew(callback, state)
        return
    await callback.answer("به پیش‌فاکتور تمدید بازگشتید.")
    await show_renew_pre_invoice(callback, state)


@router.callback_query(RenewStates.choosing_payment, F.data == "renew:discount:remove")
async def remove_renew_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    orig_price = _lookup_renew_price(int(data.get("duration", 30)), int(data.get("gb", 50))) or int(data.get("base_price", 0))
    await state.update_data(discount_code=None, discount_amount=0, price=orig_price)
    await callback.answer("کد تخفیف حذف شد.")
    await show_renew_pre_invoice(callback, state, notice="🗑 کد تخفیف حذف گردید.")


@router.message(RenewStates.entering_discount, F.text)
async def process_renew_discount(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    duration = int(data.get("duration", 30))
    gb = int(data.get("gb", 50))
    orig_price = _lookup_renew_price(duration, gb)
    if orig_price is None:
        await state.clear()
        await message.answer("⚠️ نشست تمدید منقضی شده است. لطفاً مجدداً اقدام کنید.")
        return

    async with AsyncSessionLocal() as session:
        ev = await evaluate_discount_readonly(
            session,
            raw_code=message.text,
            user_id=message.from_user.id,
            original_amount=orig_price,
            scope="RENEW",
        )

    if not ev.ok:
        await message.answer(
            f"❌ <b>کد تخفیف اعمال نشد!</b>\n\n▫️ {ev.error_message}\n\n"
            "لطفاً کد دیگری ارسال کنید یا به پیش‌فاکتور بازگردید:",
            parse_mode="HTML",
            reply_markup=discount_cancel_kb("renew:discount:cancel"),
        )
        return

    await state.update_data(
        base_price=orig_price,
        price=ev.final_amount,
        discount_code=ev.code,
        discount_amount=ev.discount_amount,
    )
    await show_renew_pre_invoice(
        message,
        state,
        notice=(
            f"✅ کد تخفیف <code>{html_escape(ev.code)}</code> "
            f"(<b>{ev.discount_label}</b>) روی تمدید اعمال شد!"
        ),
    )


# ══════════════════════════════════════════════════════════════
# Payment: Wallet or 100%-Discount Free Renew (Atomic TX)
# ══════════════════════════════════════════════════════════════

@router.callback_query(RenewStates.choosing_payment, F.data == "renew_pay:wallet")
async def pay_renew_wallet(callback: types.CallbackQuery, state: FSMContext) -> None:
    await _pay_renew_instant(callback, state, is_free_expected=False)


@router.callback_query(RenewStates.choosing_payment, F.data == "renew_pay:free")
async def pay_renew_free(callback: types.CallbackQuery, state: FSMContext) -> None:
    await _pay_renew_instant(callback, state, is_free_expected=True)


async def _rollback_used_discount(usage_id: Optional[int]) -> None:
    """Safely reverts a USED discount usage back to RELEASED when panel provisioning fails."""
    if not usage_id or usage_id <= 0:
        return
    try:
        async with AsyncSessionLocal() as session:
            usage = await session.get(DiscountUsage, usage_id)
            if not usage or usage.status != "USED":
                return
            now = datetime.utcnow()
            upd = await session.execute(
                update(DiscountUsage)
                .where(DiscountUsage.id == usage_id, DiscountUsage.status == "USED")
                .values(status="RELEASED", released_at=now)
            )
            if upd.rowcount == 1:
                await session.execute(
                    update(Discount)
                    .where(Discount.code == usage.discount_code)
                    .values(
                        used_count=case((Discount.used_count > 0, Discount.used_count - 1), else_=0),
                        updated_at=now,
                    )
                )
            await session.commit()
    except Exception as exc:
        logger.error(f"Failed to rollback used discount {usage_id}: {exc}")


async def _pay_renew_instant(
    callback: types.CallbackQuery,
    state: FSMContext,
    is_free_expected: bool,
) -> None:
    data = await state.get_data()
    sub_id = data.get("sub_id")
    username = data.get("username", "")
    duration = int(data.get("duration", 30))
    gb = int(data.get("gb", 50))
    orig_price = _lookup_renew_price(duration, gb)
    if orig_price is None or not sub_id:
        await callback.answer("نشست تمدید نامعتبر است.", show_alert=True)
        return

    discount_code = data.get("discount_code")
    user_id = callback.from_user.id
    ref_id = gen_ref_id("REN")
    usage_id: Optional[int] = None
    applied_code: Optional[str] = None
    discount_amount = 0
    final_price = orig_price

    async with AsyncSessionLocal() as session:
        if discount_code:
            ev, usage = await reserve_discount_in_tx(
                session,
                raw_code=discount_code,
                user_id=user_id,
                original_amount=orig_price,
                order_id=ref_id,
                order_type="RENEW",
                usage_status="USED",
            )
            if not ev.ok or not usage:
                await state.update_data(discount_code=None, discount_amount=0, price=orig_price)
                await callback.answer(f"⚠️ {ev.error_message[:180]}", show_alert=True)
                await show_renew_pre_invoice(
                    callback,
                    state,
                    notice=f"⚠️ کد تخفیف <code>{html_escape(discount_code)}</code> دیگر معتبر نیست: {ev.error_message}",
                )
                return
            applied_code = ev.code
            discount_amount = ev.discount_amount
            final_price = ev.final_amount
            usage_id = usage.id

        if is_free_expected and final_price > 0:
            await session.rollback()
            await state.update_data(price=final_price)
            await callback.answer("⚠️ مبلغ این سفارش صفر نیست.", show_alert=True)
            await show_renew_pre_invoice(callback, state)
            return

        if final_price > 0:
            desc = f"تمدید سرویس {username} ({duration} روز - {gb} گیگ)"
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
                await callback.answer("⚠️ موجودی کیف پول کافی نیست.", show_alert=True)
                return

        await session.commit()

    await state.clear()
    await callback.answer("در حال تمدید سرویس در سرور...")

    try:
        user_data = await panel.renew_user(username, duration)
        extra_bytes = int(gb * (1024**3))
        await panel.modify_user(username, {"data_limit": extra_bytes})

        raw_exp = user_data.get("expire")
        if raw_exp:
            new_expire = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
        else:
            new_expire = datetime.now(timezone.utc) + timedelta(days=duration)

        async with AsyncSessionLocal() as session:
            await update_subscription_renew(session, sub_id, new_expire)
    except Exception as exc:
        logger.error(f"Renewal error in panel for {username}: {exc}")
        async with AsyncSessionLocal() as session:
            if final_price > 0:
                await refund_wallet_balance(
                    session,
                    user_id=user_id,
                    amount_toman=final_price,
                    description=f"بازگشت وجه خطای تمدید {username} ({ref_id})",
                )
        await _rollback_used_discount(usage_id)
        refund_note = (
            f"مبلغ <b>{final_price:,} تومان</b> به کیف پول شما بازگردانده شد و کد تخفیف آزاد گردید."
            if final_price > 0
            else "کد تخفیف شما مصرف نشد و مجدداً قابل استفاده است."
        )
        await callback.message.edit_text(
            f"🚨 <b>خطا در ارتباط با پنل هنگام تمدید سرویس!</b>\n\n{refund_note}\n"
            "لطفاً دقایقی دیگر مجدداً تلاش فرمایید یا با پشتیبانی تماس بگیرید.",
            parse_mode="HTML",
        )
        return

    disc_line = (
        f"\n▫️ 🎁 تخفیف (<code>{html_escape(applied_code)}</code>): <b>-{discount_amount:,} تومان</b>"
        if applied_code and discount_amount > 0
        else ""
    )
    await callback.message.edit_text(
        f"✅ <b>سرویس با موفقیت تمدید شد!</b>\n\n"
        f"▫️ 🔑 سرویس: <code>{html_escape(username)}</code>\n"
        f"▫️ 🗓 تمدید به مدت: <b>{duration} روز</b>\n"
        f"▫️ 🚗 ترافیک جدید: <b>{gb} گیگابایت</b>"
        f"{disc_line}\n"
        f"▫️ 💰 مبلغ پرداخت‌شده: <b>{final_price:,} تومان</b>"
        + (" <i>(رایگان 🎉)</i>" if final_price == 0 else ""),
        parse_mode="HTML",
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [types.InlineKeyboardButton(text="📱 مشاهده مشخصات سرویس", callback_data=f"svc_view:{sub_id}")]
            ]
        ),
    )


# ══════════════════════════════════════════════════════════════
# Payment: Card (Atomic Discount Reservation)
# ══════════════════════════════════════════════════════════════

@router.callback_query(RenewStates.choosing_payment, F.data == "renew_pay:card")
async def pay_renew_card(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    duration = int(data.get("duration", 30))
    gb = int(data.get("gb", 50))
    username = data.get("username", "")
    orig_price = _lookup_renew_price(duration, gb)
    if orig_price is None:
        await callback.answer("نشست تمدید نامعتبر است.", show_alert=True)
        return

    discount_code = data.get("discount_code")
    ref_id = gen_ref_id("REN")
    ref_digits = ref_id.split("-")[1]
    usage_id = 0
    applied_code: Optional[str] = None
    discount_amount = 0
    final_price = orig_price

    async with AsyncSessionLocal() as session:
        if discount_code:
            ev, usage = await reserve_discount_in_tx(
                session,
                raw_code=discount_code,
                user_id=callback.from_user.id,
                original_amount=orig_price,
                order_id=ref_id,
                order_type="RENEW",
                usage_status="RESERVED",
            )
            if not ev.ok or not usage:
                await state.update_data(discount_code=None, discount_amount=0, price=orig_price)
                await callback.answer(f"⚠️ {ev.error_message[:180]}", show_alert=True)
                await show_renew_pre_invoice(
                    callback,
                    state,
                    notice=f"⚠️ کد تخفیف <code>{html_escape(discount_code)}</code> دیگر معتبر نیست: {ev.error_message}",
                )
                return
            if ev.final_amount <= 0:
                await session.rollback()
                await state.update_data(price=0, discount_code=ev.code, discount_amount=ev.discount_amount)
                await callback.answer("🎉 این تمدید رایگان است! از دکمه دریافت رایگان استفاده کنید.", show_alert=True)
                await show_renew_pre_invoice(callback, state)
                return
            usage_id = usage.id
            applied_code = ev.code
            discount_amount = ev.discount_amount
            final_price = ev.final_amount
            await session.commit()

        card_number = await get_setting(session, "BANK_CARD", "5047061679003620")
        bank_name = await get_setting(session, "BANK_NAME", "شهر")
        card_holder = await get_setting(session, "CARD_HOLDER", "محمد امین خالقی")

    await state.update_data(
        price=final_price,
        base_price=orig_price,
        discount_code=applied_code,
        discount_amount=discount_amount,
        usage_id=usage_id,
        ref_id=ref_id,
        ref_digits=ref_digits,
    )
    await state.set_state(RenewStates.awaiting_receipt)

    discount_info = ""
    if applied_code and discount_amount > 0:
        discount_info = (
            f"💵 قیمت اصلی: <s>{orig_price:,} تومان</s>\n"
            f"🎁 کد تخفیف (<code>{html_escape(applied_code)}</code>): <b>-{discount_amount:,} تومان</b>\n"
        )

    await callback.answer()
    await callback.message.edit_text(
        f"💳 <b>پرداخت کارت به کارت جهت تمدید سرویس</b>\n\n"
        f"🔑 سرویس هدف: <code>{html_escape(username)}</code>\n"
        f"🗓 مدت تمدید: <b>{duration} روز</b> ({gb} گیگ)\n"
        f"📌 کد پیگیری: <code>{ref_id}</code>\n\n"
        f"{discount_info}"
        f"💰 مبلغ قابل پرداخت (تومان):\n<code>{final_price}</code>\n"
        f"<i>(معادل {final_price:,} تومان)</i>\n\n"
        f"🏦 بانک: <b>{bank_name}</b>\n"
        f"💳 شماره کارت بانکی:\n<code>{card_number}</code>\n"
        f"👤 به نام: <b>{card_holder}</b>\n\n"
        f"👆 <i>(برای کپی کردن کافیست روی مبلغ یا شماره کارت لمس کنید)</i>\n\n"
        f"لطفاً پس از واریز، <b>تصویر فیش پرداخت</b> را همینجا ارسال فرمایید:",
        parse_mode="HTML",
        reply_markup=cancel_kb(),
    )


@router.message(RenewStates.awaiting_receipt, F.photo)
async def receive_renew_receipt(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    duration = int(data.get("duration", 30))
    gb = int(data.get("gb", 50))
    orig_price = int(data.get("base_price", data.get("price", 0)))
    price = int(data.get("price", 0))
    username = data.get("username", "")
    sub_id = data.get("sub_id")
    usage_id = int(data.get("usage_id", 0) or 0)
    ref_id = data.get("ref_id") or gen_ref_id("REN")
    ref_digits = data.get("ref_digits") or ref_id.split("-")[1]
    applied_code = data.get("discount_code")
    discount_amount = int(data.get("discount_amount", 0) or 0)
    file_id = message.photo[-1].file_id

    # CRITICAL: Clear state immediately so user is not stuck!
    await state.clear()

    if usage_id > 0:
        async with AsyncSessionLocal() as session:
            await mark_discount_receipt_submitted(session, usage_id=usage_id)

    disc_line = ""
    if applied_code and discount_amount > 0:
        disc_line = (
            f"💵 قیمت اصلی: {orig_price:,} تومان\n"
            f"🎁 کد تخفیف: <code>{html_escape(applied_code)}</code> (-{discount_amount:,} تومان)\n"
        )

    caption = (
        f"🔔 <b>درخواست تمدید {ref_id} برای سرویس {html_escape(username)}</b>\n\n"
        f"👤 کاربر: @{message.from_user.username or 'بدون username'} "
        f"(ID: <code>{message.from_user.id}</code>)\n"
        f"🗓 دوره: <b>{duration} روز ({gb} گیگ)</b>\n"
        f"{disc_line}"
        f"💰 مبلغ قابل واریز: <b>{price:,} تومان</b>"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text="✅ تایید و تمدید سرویس",
                    callback_data=f"arn_ok:{sub_id}:{duration}:{gb}:{usage_id}:{ref_digits}",
                ),
                types.InlineKeyboardButton(
                    text="❌ رد درخواست",
                    callback_data=f"arn_no:{sub_id}:{duration}:{gb}:{usage_id}:{ref_digits}",
                ),
            ]
        ]
    )

    bot = message.bot
    sent_admin_msgs = []
    for admin_id in settings.owner_ids:
        try:
            m = await bot.send_photo(
                chat_id=admin_id,
                photo=file_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=markup,
            )
            sent_admin_msgs.append(m)
        except Exception:
            pass

    if sent_admin_msgs:
        async with AsyncSessionLocal() as session:
            await save_admin_receipt_messages(session, f"renew:{ref_digits}", sent_admin_msgs)

    await message.answer(
        "⏳ <b>فیش پرداخت تمدید دریافت شد.</b>\n\n"
        f"📌 کد پیگیری: <code>{ref_id}</code>\n"
        "پس از بررسی و تایید مدیریت، سرویس شما تمدید خواهد شد.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("arn_ok:"))
@router.callback_query(F.data.startswith("admin_renew_ok:"))
async def admin_confirm_renew(callback: types.CallbackQuery) -> None:
    if not is_admin_user(callback.from_user.id):
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    parts = callback.data.split(":")
    is_new_fmt = parts[0] == "arn_ok"
    if is_new_fmt:
        sub_id = int(parts[1])
        duration = int(parts[2])
        gb = int(parts[3])
        usage_id = int(parts[4]) if len(parts) > 4 else 0
        ref_digits = parts[5] if len(parts) > 5 else f"{sub_id}_{duration}"
        sync_key = f"renew:{ref_digits}"
        claim_key = f"claim_rn:{ref_digits}"
        target_user_id = 0
    else:
        target_user_id = int(parts[1])
        sub_id = int(parts[2])
        duration = int(parts[3])
        gb = int(parts[4]) if len(parts) > 4 else 20
        usage_id = 0
        sync_key = f"renew:{sub_id}:{duration}"
        claim_key = f"claim_rn_legacy:{sub_id}:{duration}:{callback.message.message_id}"

    async with AsyncSessionLocal() as session:
        claimed = await try_claim_setting_key(session, claim_key, "ok")
        if not claimed:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer("⚠️ این درخواست قبلاً توسط ادمین دیگری پردازش شده است.", show_alert=True)
            return

        sub = await get_subscription(session, sub_id)
        if not sub:
            await release_discount_usage(session, usage_id)
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer("سرویس یافت نشد.", show_alert=True)
            return
        username = sub.marzban_username
        target_user_id = target_user_id or sub.user_id

    try:
        user_data = await panel.renew_user(username, duration)
        extra_bytes = int(gb * (1024**3))
        await panel.modify_user(username, {"data_limit": extra_bytes})

        raw_exp = user_data.get("expire")
        if raw_exp:
            new_expire = datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
        else:
            new_expire = datetime.now(timezone.utc) + timedelta(days=duration)

        async with AsyncSessionLocal() as session:
            await update_subscription_renew(session, sub_id, new_expire)
            if usage_id > 0:
                await finalize_discount_usage(session, usage_id)
            base_caption = callback.message.caption or "درخواست تمدید"
            confirm_text = f"{base_caption}\n\n✅ <b>سرویس تایید و به مدت {duration} روز ({gb} گیگ) تمدید شد.</b>"
            await update_all_admin_receipt_messages(
                callback.bot,
                session,
                sync_key,
                confirm_text,
                callback.from_user,
            )
    except Exception as exc:
        logger.error(f"Error renewing user in panel: {exc}")
        async with AsyncSessionLocal() as session:
            await release_claim_setting_key(session, claim_key)
        await callback.answer("⚠️ خطا در ارتباط با پنل هنگام تمدید! می‌توانید مجدداً تلاش کنید.", show_alert=True)
        return

    await callback.answer("✅ سرویس تمدید شد و پیام برای تمام ادمین‌ها بروزرسانی گردید.")

    try:
        await callback.bot.send_message(
            chat_id=target_user_id,
            text=(
                f"🎉 <b>فیش پرداخت تمدید سرویس شما تایید شد!</b>\n\n"
                f"🔑 سرویس: <code>{html_escape(username)}</code>\n"
                f"🗓 اشتراک شما به مدت <b>{duration} روز ({gb} گیگ)</b> با موفقیت تمدید گردید. ✅"
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("arn_no:"))
@router.callback_query(F.data.startswith("admin_renew_no:"))
async def admin_reject_renew(callback: types.CallbackQuery) -> None:
    if not is_admin_user(callback.from_user.id):
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    parts = callback.data.split(":")
    is_new_fmt = parts[0] == "arn_no"
    target_user_id = 0
    if is_new_fmt:
        sub_id = int(parts[1])
        duration = int(parts[2])
        usage_id = int(parts[4]) if len(parts) > 4 else 0
        ref_digits = parts[5] if len(parts) > 5 else f"{sub_id}_{duration}"
        sync_key = f"renew:{ref_digits}"
        claim_key = f"claim_rn:{ref_digits}"
    else:
        target_user_id = int(parts[1])
        sub_id = int(parts[2]) if len(parts) > 2 else 0
        duration = int(parts[3]) if len(parts) > 3 else 0
        usage_id = 0
        sync_key = f"renew:{sub_id}:{duration}"
        claim_key = f"claim_rn_legacy:{sub_id}:{duration}:{callback.message.message_id}"

    async with AsyncSessionLocal() as session:
        claimed = await try_claim_setting_key(session, claim_key, "no")
        if not claimed:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
            await callback.answer("⚠️ این درخواست قبلاً توسط ادمین دیگری پردازش شده است.", show_alert=True)
            return

        if not target_user_id and sub_id:
            sub = await get_subscription(session, sub_id)
            if sub:
                target_user_id = sub.user_id

        if usage_id > 0:
            await release_discount_usage(session, usage_id)

        base_caption = callback.message.caption or "درخواست تمدید"
        reject_text = f"{base_caption}\n\n❌ <b>درخواست تمدید رد شد.</b>"
        await update_all_admin_receipt_messages(
            callback.bot,
            session,
            sync_key,
            reject_text,
            callback.from_user,
        )

    await callback.answer("❌ درخواست تمدید رد شد.")

    if target_user_id:
        try:
            await callback.bot.send_message(
                chat_id=target_user_id,
                text="❌ فیش پرداخت تمدید سرویس شما تایید نشد. در صورت وجود سوال با پشتیبانی تماس بگیرید.",
            )
        except Exception:
            pass
