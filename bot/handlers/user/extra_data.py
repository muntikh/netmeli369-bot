from __future__ import annotations

from datetime import datetime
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
    update_subscription_traffic,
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
    parse_digits_int,
    release_discount_usage,
    reserve_discount_in_tx,
)
from bot.services.pasarguard import panel
from bot.states.fsm import ExtraDataStates

router = Router(name="extra_data")

PRICE_PER_GB_TOMAN = 4000


@router.message(F.text.in_({"♾️ حجم اضافه", "حجم اضافه"}))
@router.callback_query(F.data == "extra:start")
async def start_extra_data(update: types.Message | types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    user_id = update.from_user.id

    async with AsyncSessionLocal() as session:
        subs = await get_user_subscriptions(session, user_id)

    if not subs:
        msg = (
            "⚠️ <b>شما در حال حاضر هیچ سرویس فعالی برای افزودن حجم ندارید.</b>\n\n"
            "ابتدا از بخش «🚀 خرید سرویس جدید» یک اشتراک تهیه فرمایید."
        )
        if isinstance(update, types.CallbackQuery):
            await update.answer()
            await update.message.edit_text(msg, parse_mode="HTML")
        else:
            await update.answer(msg, parse_mode="HTML")
        return

    if len(subs) == 1:
        # Auto-select the only service
        sub = subs[0]
        await state.update_data(sub_id=sub.id, username=sub.marzban_username)
        await show_extra_gb_options(update, sub.marzban_username, state)
        return

    # Multiple services — let user choose
    buttons = []
    for s in subs:
        buttons.append([
            types.InlineKeyboardButton(
                text=f"🔑 {s.marzban_username}",
                callback_data=f"extra_svc:{s.id}",
            )
        ])
    buttons.append([types.InlineKeyboardButton(text="❌ انصراف", callback_data="buy:cancel")])

    await state.set_state(ExtraDataStates.choosing_service)
    text = (
        "♾️ <b>افزایش حجم سرویس نت ملی³⁶⁹</b>\n\n"
        "لطفاً سرویسی که می‌خواهید به آن حجم اضافه کنید را انتخاب فرمایید:"
    )
    markup = types.InlineKeyboardMarkup(inline_keyboard=buttons)

    if isinstance(update, types.CallbackQuery):
        await update.answer()
        await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data.startswith("svc_extradata:"))
async def extra_from_service_card(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    sub_id = int(callback.data.split(":")[1])

    async with AsyncSessionLocal() as session:
        sub = await get_subscription(session, sub_id)

    if not sub or sub.user_id != callback.from_user.id:
        await callback.answer("سرویس یافت نشد.", show_alert=True)
        return

    await state.update_data(sub_id=sub.id, username=sub.marzban_username)
    await show_extra_gb_options(callback, sub.marzban_username, state)


@router.callback_query(ExtraDataStates.choosing_service, F.data.startswith("extra_svc:"))
async def choose_service_for_extra(callback: types.CallbackQuery, state: FSMContext) -> None:
    sub_id = int(callback.data.split(":")[1])

    async with AsyncSessionLocal() as session:
        sub = await get_subscription(session, sub_id)

    if not sub or sub.user_id != callback.from_user.id:
        await callback.answer("سرویس یافت نشد.", show_alert=True)
        return

    await state.update_data(sub_id=sub.id, username=sub.marzban_username)
    await show_extra_gb_options(callback, sub.marzban_username, state)


async def show_extra_gb_options(
    update: types.Message | types.CallbackQuery, username: str, state: FSMContext
) -> None:
    await state.set_state(ExtraDataStates.choosing_amount)

    text = (
        "♾️ <b>خرید حجم اضافه</b>\n\n"
        f"🔑 سرویس هدف: <code>{html_escape(username)}</code>\n"
        "💰 تعرفه هر گیگابایت: <b>۴,۰۰۰ تومان</b>\n\n"
        "میزان حجم مورد نظر را انتخاب نمایید:"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text="➕ ۵ گیگ (۲۰,۰۰۰ ت)", callback_data="extra_amt:5"),
                types.InlineKeyboardButton(text="➕ ۱۰ گیگ (۴۰,۰۰۰ ت)", callback_data="extra_amt:10"),
            ],
            [
                types.InlineKeyboardButton(text="➕ ۲۰ گیگ (۸۰,۰۰۰ ت)", callback_data="extra_amt:20"),
                types.InlineKeyboardButton(text="➕ ۵۰ گیگ (۲۰۰,۰۰۰ ت)", callback_data="extra_amt:50"),
            ],
            [
                types.InlineKeyboardButton(text="✏️ ورود حجم دلخواه", callback_data="extra_amt:custom"),
            ],
            [
                types.InlineKeyboardButton(text="❌ انصراف", callback_data="extra_cancel"),
            ],
        ]
    )

    if isinstance(update, types.CallbackQuery):
        await update.answer()
        await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(ExtraDataStates.choosing_amount, F.data == "extra_amt:custom")
async def ask_custom_gb(callback: types.CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(ExtraDataStates.entering_custom_gb)
    await callback.message.edit_text(
        "✏️ لطفاً مقدار حجم مورد نظرتان را به <b>گیگابایت</b> وارد فرمایید:\n\n"
        "<i>(مثلاً: 15 برای ۱۵ گیگابایت)</i>",
        parse_mode="HTML",
        reply_markup=cancel_kb(),
    )


@router.message(ExtraDataStates.entering_custom_gb, F.text)
async def process_custom_gb(message: types.Message, state: FSMContext) -> None:
    gb = parse_digits_int(message.text)
    if gb is None or gb <= 0 or gb > 10000:
        await message.answer("❌ لطفاً یک عدد صحیح بین ۱ تا ۱۰,۰۰۰ گیگابایت وارد کنید:")
        return

    await state.update_data(extra_gb=gb, base_price=gb * PRICE_PER_GB_TOMAN, price=gb * PRICE_PER_GB_TOMAN, discount_code=None, discount_amount=0)
    await show_extra_pre_invoice(message, state)


@router.callback_query(ExtraDataStates.choosing_amount, F.data.startswith("extra_amt:"))
async def process_fixed_gb(callback: types.CallbackQuery, state: FSMContext) -> None:
    gb = int(callback.data.split(":")[1])
    await state.update_data(extra_gb=gb, base_price=gb * PRICE_PER_GB_TOMAN, price=gb * PRICE_PER_GB_TOMAN, discount_code=None, discount_amount=0)
    await callback.answer()
    await show_extra_pre_invoice(callback, state)


async def show_extra_pre_invoice(
    update: types.Message | types.CallbackQuery,
    state: FSMContext,
    notice: Optional[str] = None,
) -> None:
    data = await state.get_data()
    gb = int(data.get("extra_gb", 0))
    orig_price = gb * PRICE_PER_GB_TOMAN
    username = data.get("username", "")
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
                scope="EXTRA",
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
        "روی دکمه زیر بزنید تا حجم اضافه به‌صورت رایگان اعمال شود:"
        if final_price == 0
        else "روش پرداخت را انتخاب نمایید:"
    )

    text = (
        f"{note_header}"
        "📋 <b>پیش‌فاکتور خرید حجم اضافه:</b>\n\n"
        f"▫️ 🔑 سرویس: <code>{html_escape(username)}</code>\n"
        f"▫️ ➕ ترافیک مازاد: <b>{gb} گیگابایت</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{price_block}\n\n"
        f"{action_prompt}"
    )

    markup = payment_kb(
        wallet_balance=user_balance,
        final_price=final_price,
        discount_code=discount_code,
        free_cb="extra_pay:free",
        card_cb="extra_pay:card",
        wallet_cb="extra_pay:wallet",
        discount_cb="extra:discount",
        remove_discount_cb="extra:discount:remove",
        cancel_cb="extra_cancel",
    )

    await state.set_state(ExtraDataStates.choosing_payment)
    if isinstance(update, types.CallbackQuery):
        try:
            await update.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            await update.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        await update.answer(text, parse_mode="HTML", reply_markup=markup)


# ══════════════════════════════════════════════════════════════
# Discount Code for Extra Traffic
# ══════════════════════════════════════════════════════════════

@router.callback_query(ExtraDataStates.choosing_payment, F.data == "extra:discount")
async def ask_extra_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.set_state(ExtraDataStates.entering_discount)
    await callback.message.edit_text(
        "🎁 <b>ثبت کد تخفیف حجم اضافه</b>\n\n"
        "لطفاً کد تخفیف خود را ارسال فرمایید:\n"
        "<i>(کد تخفیف تا لحظه نهایی‌سازی پرداخت مصرف نمی‌شود)</i>",
        parse_mode="HTML",
        reply_markup=discount_cancel_kb("extra:discount:cancel"),
    )


@router.callback_query(F.data == "extra:discount:cancel")
async def cancel_extra_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("sub_id") or not data.get("extra_gb"):
        await callback.answer("نشست خرید حجم منقضی شده است.", show_alert=True)
        await start_extra_data(callback, state)
        return
    await callback.answer("به پیش‌فاکتور بازگشتید.")
    await show_extra_pre_invoice(callback, state)


@router.callback_query(ExtraDataStates.choosing_payment, F.data == "extra:discount:remove")
async def remove_extra_discount(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    gb = int(data.get("extra_gb", 0))
    await state.update_data(discount_code=None, discount_amount=0, price=gb * PRICE_PER_GB_TOMAN)
    await callback.answer("کد تخفیف حذف شد.")
    await show_extra_pre_invoice(callback, state, notice="🗑 کد تخفیف حذف گردید.")


@router.message(ExtraDataStates.entering_discount, F.text)
async def process_extra_discount(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    gb = int(data.get("extra_gb", 0))
    if gb <= 0:
        await state.clear()
        await message.answer("⚠️ نشست خرید حجم منقضی شده است. لطفاً مجدداً اقدام کنید.")
        return

    orig_price = gb * PRICE_PER_GB_TOMAN
    async with AsyncSessionLocal() as session:
        ev = await evaluate_discount_readonly(
            session,
            raw_code=message.text,
            user_id=message.from_user.id,
            original_amount=orig_price,
            scope="EXTRA",
        )

    if not ev.ok:
        await message.answer(
            f"❌ <b>کد تخفیف اعمال نشد!</b>\n\n▫️ {ev.error_message}\n\n"
            "لطفاً کد دیگری ارسال کنید یا به پیش‌فاکتور بازگردید:",
            parse_mode="HTML",
            reply_markup=discount_cancel_kb("extra:discount:cancel"),
        )
        return

    await state.update_data(
        base_price=orig_price,
        price=ev.final_amount,
        discount_code=ev.code,
        discount_amount=ev.discount_amount,
    )
    await show_extra_pre_invoice(
        message,
        state,
        notice=(
            f"✅ کد تخفیف <code>{html_escape(ev.code)}</code> "
            f"(<b>{ev.discount_label}</b>) روی حجم اضافه اعمال شد!"
        ),
    )


# ══════════════════════════════════════════════════════════════
# Payment for Extra Traffic: Wallet or 100%-Discount Free
# ══════════════════════════════════════════════════════════════

async def _rollback_used_discount(usage_id: Optional[int]) -> None:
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


@router.callback_query(ExtraDataStates.choosing_payment, F.data == "extra_pay:wallet")
async def pay_extra_wallet(callback: types.CallbackQuery, state: FSMContext) -> None:
    await _pay_extra_instant(callback, state, is_free_expected=False)


@router.callback_query(ExtraDataStates.choosing_payment, F.data == "extra_pay:free")
async def pay_extra_free(callback: types.CallbackQuery, state: FSMContext) -> None:
    await _pay_extra_instant(callback, state, is_free_expected=True)


async def _pay_extra_instant(
    callback: types.CallbackQuery,
    state: FSMContext,
    is_free_expected: bool,
) -> None:
    data = await state.get_data()
    gb = int(data.get("extra_gb", 0))
    sub_id = data.get("sub_id")
    username = data.get("username", "")
    user_id = callback.from_user.id
    if gb <= 0 or not sub_id:
        await callback.answer("نشست خرید حجم نامعتبر است.", show_alert=True)
        return

    orig_price = gb * PRICE_PER_GB_TOMAN
    discount_code = data.get("discount_code")
    ref_id = gen_ref_id("EXT")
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
                order_type="EXTRA",
                usage_status="USED",
            )
            if not ev.ok or not usage:
                await state.update_data(discount_code=None, discount_amount=0, price=orig_price)
                await callback.answer(f"⚠️ {ev.error_message[:180]}", show_alert=True)
                await show_extra_pre_invoice(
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
            await show_extra_pre_invoice(callback, state)
            return

        if final_price > 0:
            desc = f"افزایش {gb} گیگ حجم سرویس {username}"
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
    await callback.answer("در حال اعمال افزایش حجم در سرور...")

    extra_bytes = gb * (1024**3)
    try:
        await panel.add_user_traffic(username, extra_bytes)
        async with AsyncSessionLocal() as session:
            await update_subscription_traffic(session, sub_id, extra_bytes)
    except Exception as exc:
        logger.error(f"Failed to add traffic in panel for {username}: {exc}")
        async with AsyncSessionLocal() as session:
            if final_price > 0:
                await refund_wallet_balance(
                    session,
                    user_id=user_id,
                    amount_toman=final_price,
                    description=f"بازگشت وجه خطای افزایش حجم {username} ({ref_id})",
                )
        await _rollback_used_discount(usage_id)
        refund_note = (
            f"مبلغ <b>{final_price:,} تومان</b> به کیف پول شما بازگردانده شد و کد تخفیف آزاد گردید."
            if final_price > 0
            else "کد تخفیف شما مصرف نشد و مجدداً قابل استفاده است."
        )
        await callback.message.edit_text(
            f"🚨 <b>خطا در ارتباط با پنل هنگام افزایش حجم!</b>\n\n{refund_note}\n"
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
        f"✅ <b>افزایش حجم با موفقیت انجام شد!</b>\n\n"
        f"▫️ 🔑 سرویس: <code>{html_escape(username)}</code>\n"
        f"▫️ ➕ حجم افزوده شده: <b>{gb} گیگابایت</b>"
        f"{disc_line}\n"
        f"▫️ 💰 مبلغ پرداخت‌شده: <b>{final_price:,} تومان</b>"
        + (" <i>(رایگان 🎉)</i>" if final_price == 0 else "")
        + "\n\nترافیک سرویس شما بلافاصله در سرور بروزرسانی گردید.",
        parse_mode="HTML",
        reply_markup=types.InlineKeyboardMarkup(
            inline_keyboard=[
                [types.InlineKeyboardButton(text="📱 مشاهده مشخصات سرویس", callback_data=f"svc_view:{sub_id}")]
            ]
        ),
    )


# ══════════════════════════════════════════════════════════════
# Payment for Extra Traffic: Card (Atomic Discount Reservation)
# ══════════════════════════════════════════════════════════════

@router.callback_query(ExtraDataStates.choosing_payment, F.data == "extra_pay:card")
async def pay_extra_card(callback: types.CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    gb = int(data.get("extra_gb", 0))
    username = data.get("username", "")
    if gb <= 0:
        await callback.answer("نشست خرید حجم نامعتبر است.", show_alert=True)
        return

    orig_price = gb * PRICE_PER_GB_TOMAN
    discount_code = data.get("discount_code")
    ref_id = gen_ref_id("EXT")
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
                order_type="EXTRA",
                usage_status="RESERVED",
            )
            if not ev.ok or not usage:
                await state.update_data(discount_code=None, discount_amount=0, price=orig_price)
                await callback.answer(f"⚠️ {ev.error_message[:180]}", show_alert=True)
                await show_extra_pre_invoice(
                    callback,
                    state,
                    notice=f"⚠️ کد تخفیف <code>{html_escape(discount_code)}</code> دیگر معتبر نیست: {ev.error_message}",
                )
                return
            if ev.final_amount <= 0:
                await session.rollback()
                await state.update_data(price=0, discount_code=ev.code, discount_amount=ev.discount_amount)
                await callback.answer("🎉 این سفارش رایگان است! از دکمه دریافت رایگان استفاده کنید.", show_alert=True)
                await show_extra_pre_invoice(callback, state)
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
    await state.set_state(ExtraDataStates.awaiting_receipt)

    discount_info = ""
    if applied_code and discount_amount > 0:
        discount_info = (
            f"💵 قیمت اصلی: <s>{orig_price:,} تومان</s>\n"
            f"🎁 کد تخفیف (<code>{html_escape(applied_code)}</code>): <b>-{discount_amount:,} تومان</b>\n"
        )

    await callback.answer()
    await callback.message.edit_text(
        f"💳 <b>پرداخت کارت به کارت جهت افزایش حجم</b>\n\n"
        f"🔑 سرویس هدف: <code>{html_escape(username)}</code>\n"
        f"➕ حجم درخواستی: <b>{gb} گیگابایت</b>\n"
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


@router.message(ExtraDataStates.awaiting_receipt, F.photo)
async def receive_extra_receipt(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    gb = int(data.get("extra_gb", 0))
    orig_price = int(data.get("base_price", data.get("price", 0)))
    price = int(data.get("price", 0))
    username = data.get("username", "")
    sub_id = data.get("sub_id")
    usage_id = int(data.get("usage_id", 0) or 0)
    ref_id = data.get("ref_id") or gen_ref_id("EXT")
    ref_digits = data.get("ref_digits") or ref_id.split("-")[1]
    applied_code = data.get("discount_code")
    discount_amount = int(data.get("discount_amount", 0) or 0)
    file_id = message.photo[-1].file_id

    # CRITICAL: Clear state immediately so user is not trapped!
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
        f"🔔 <b>درخواست افزایش حجم {ref_id} برای {html_escape(username)}</b>\n\n"
        f"👤 کاربر: @{message.from_user.username or 'بدون username'} "
        f"(ID: <code>{message.from_user.id}</code>)\n"
        f"➕ حجم: <b>{gb} گیگابایت</b>\n"
        f"{disc_line}"
        f"💰 مبلغ قابل واریز: <b>{price:,} تومان</b>"
    )

    markup = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text="✅ تایید و اعمال حجم",
                    callback_data=f"aex_ok:{sub_id}:{gb}:{usage_id}:{ref_digits}",
                ),
                types.InlineKeyboardButton(
                    text="❌ رد درخواست",
                    callback_data=f"aex_no:{sub_id}:{gb}:{usage_id}:{ref_digits}",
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
            await save_admin_receipt_messages(session, f"extra:{ref_digits}", sent_admin_msgs)

    await message.answer(
        "⏳ <b>فیش پرداخت دریافت شد.</b>\n\n"
        f"📌 کد پیگیری: <code>{ref_id}</code>\n"
        "پس از بررسی و تایید مدیریت، حجم به سرویس شما اضافه خواهد شد.",
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("aex_ok:"))
@router.callback_query(F.data.startswith("admin_extra_ok:"))
async def admin_confirm_extra(callback: types.CallbackQuery) -> None:
    if not is_admin_user(callback.from_user.id):
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    parts = callback.data.split(":")
    is_new_fmt = parts[0] == "aex_ok"
    if is_new_fmt:
        sub_id = int(parts[1])
        gb = int(parts[2])
        usage_id = int(parts[3]) if len(parts) > 3 else 0
        ref_digits = parts[4] if len(parts) > 4 else f"{sub_id}_{gb}"
        sync_key = f"extra:{ref_digits}"
        claim_key = f"claim_ex:{ref_digits}"
        target_user_id = 0
    else:
        target_user_id = int(parts[1])
        sub_id = int(parts[2])
        gb = int(parts[3])
        usage_id = 0
        sync_key = f"extra:{sub_id}:{gb}"
        claim_key = f"claim_ex_legacy:{sub_id}:{gb}:{callback.message.message_id}"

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

    extra_bytes = gb * (1024**3)
    try:
        await panel.add_user_traffic(username, extra_bytes)
        async with AsyncSessionLocal() as session:
            await update_subscription_traffic(session, sub_id, extra_bytes)
            if usage_id > 0:
                await finalize_discount_usage(session, usage_id)
            base_caption = callback.message.caption or "درخواست حجم اضافه"
            confirm_text = f"{base_caption}\n\n✅ <b>تایید و {gb} گیگابایت حجم اعمال شد.</b>"
            await update_all_admin_receipt_messages(
                callback.bot,
                session,
                sync_key,
                confirm_text,
                callback.from_user,
            )
    except Exception as exc:
        logger.error(f"Error applying extra traffic in panel: {exc}")
        async with AsyncSessionLocal() as session:
            await release_claim_setting_key(session, claim_key)
        await callback.answer("⚠️ خطا در ارتباط با پنل هنگام افزایش حجم! می‌توانید مجدداً تلاش کنید.", show_alert=True)
        return

    await callback.answer("✅ حجم اضافه اعمال شد و پیام برای تمام ادمین‌ها بروزرسانی گردید.")

    try:
        await callback.bot.send_message(
            chat_id=target_user_id,
            text=(
                f"🎉 <b>فیش پرداخت حجم اضافه شما تایید شد!</b>\n\n"
                f"🔑 سرویس: <code>{html_escape(username)}</code>\n"
                f"➕ مقدار <b>{gb} گیگابایت</b> ترافیک مازاد به سرویس شما اضافه گردید. ✅"
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("aex_no:"))
@router.callback_query(F.data.startswith("admin_extra_no:"))
async def admin_reject_extra(callback: types.CallbackQuery) -> None:
    if not is_admin_user(callback.from_user.id):
        await callback.answer("⛔️ دسترسی غیرمجاز.", show_alert=True)
        return

    parts = callback.data.split(":")
    is_new_fmt = parts[0] == "aex_no"
    target_user_id = 0
    if is_new_fmt:
        sub_id = int(parts[1])
        gb = int(parts[2])
        usage_id = int(parts[3]) if len(parts) > 3 else 0
        ref_digits = parts[4] if len(parts) > 4 else f"{sub_id}_{gb}"
        sync_key = f"extra:{ref_digits}"
        claim_key = f"claim_ex:{ref_digits}"
    else:
        target_user_id = int(parts[1])
        sub_id = int(parts[2]) if len(parts) > 2 else 0
        gb = int(parts[3]) if len(parts) > 3 else 0
        usage_id = 0
        sync_key = f"extra:{sub_id}:{gb}"
        claim_key = f"claim_ex_legacy:{sub_id}:{gb}:{callback.message.message_id}"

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

        base_caption = callback.message.caption or "درخواست حجم اضافه"
        reject_text = f"{base_caption}\n\n❌ <b>درخواست رد شد.</b>"
        await update_all_admin_receipt_messages(
            callback.bot,
            session,
            sync_key,
            reject_text,
            callback.from_user,
        )

    await callback.answer("❌ درخواست رد شد.")

    if target_user_id:
        try:
            await callback.bot.send_message(
                chat_id=target_user_id,
                text="❌ فیش پرداخت حجم اضافه شما تایید نشد. در صورت مغایرت با پشتیبانی تماس بگیرید.",
            )
        except Exception:
            pass


@router.callback_query(F.data == "extra_cancel")
async def cancel_extra(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    await callback.message.edit_text("❌ عملیات خرید حجم اضافه لغو شد.")
