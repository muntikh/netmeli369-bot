from __future__ import annotations

from aiogram import F, Router, types
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from loguru import logger
from sqlalchemy import select, update

from bot.config import is_admin_user, settings
from bot.db.crud import get_or_create_user
from bot.db.database import AsyncSessionLocal
from bot.db.models import Transaction, TransactionStatus, TransactionType, User
from bot.keyboards.user_kb import main_menu_inline_kb, main_menu_kb
from bot.services.pasarguard import panel

router = Router(name="start")

WELCOME_TEXT = (
    "👋 سلام <b>{name}</b> عزیز!\n\n"
    "به ربات <b>نت ملی³⁶⁹</b> خوش آمدید 🌐\n\n"
    "از منوی زیر می‌توانید سرویس تهیه کنید، اشتراک‌های خود را مدیریت کنید یا با پشتیبانی ارتباط برقرار نمایید."
)


@router.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext) -> None:
    args = message.text.split(maxsplit=1)
    deep_arg = args[1].strip() if len(args) > 1 else ""
    await send_start_flow(
        bot=message.bot,
        from_user=message.from_user,
        chat_id=message.chat.id,
        deep_arg=deep_arg,
        state=state,
        source_message=message,
    )


async def send_start_flow(
    bot: Any,
    from_user: types.User,
    chat_id: int,
    deep_arg: str,
    state: FSMContext,
    source_message: types.Message | None = None,
) -> None:
    await state.clear()
    user_id = from_user.id
    is_admin = is_admin_user(user_id)

    # Handle referral & deep-linking
    referral_code = None
    if deep_arg.startswith("ref_"):
        referral_code = deep_arg.replace("ref_", "").strip()

    async with AsyncSessionLocal() as session:
        # Check if user already exists
        existing_user = await session.get(User, user_id)
        is_new_user = existing_user is None

        ref_txn_id = f"REF_{user_id}"
        already_rewarded = await session.get(Transaction, ref_txn_id) is not None

        # Cross check with panel: if user already exists on PasarGuard, they are not a new user
        if is_new_user and not already_rewarded:
            try:
                panel_users = await panel.get_all_users()
                uid_str = str(user_id)
                for pu in panel_users:
                    if str(pu.get("telegram_id", "")) == uid_str or f"user:{uid_str}" in pu.get("note", ""):
                        is_new_user = False
                        break
            except Exception:
                pass

        user = await get_or_create_user(
            session,
            telegram_id=user_id,
            username=from_user.username,
            full_name=from_user.full_name,
        )

        # Apply 2,000 Tomans referral bonus ONLY if strictly new user, never rewarded, and has no prior referrer
        if is_new_user and referral_code and not already_rewarded and not user.referred_by:
            res = await session.execute(
                select(User).where(User.referral_code == referral_code)
            )
            referrer = res.scalar_one_or_none()
            if referrer and referrer.telegram_id != user_id:
                user.referred_by = referrer.telegram_id
                referrer.balance_toman += 2000

                txn = Transaction(
                    id=ref_txn_id,
                    user_id=referrer.telegram_id,
                    amount_toman=2000,
                    balance_after=referrer.balance_toman,
                    transaction_type=TransactionType.DEPOSIT,
                    status=TransactionStatus.SUCCESS,
                    description=f"پاداش دعوت از کاربر @{from_user.username or user_id}",
                )
                session.add(txn)
                await session.commit()

                try:
                    await bot.send_message(
                        chat_id=referrer.telegram_id,
                        text=(
                            "🎉 <b>پاداش دعوت کاربر جدید!</b>\n\n"
                            f"کاربر @{from_user.username or 'جدید'} با لینک اختصاصی شما به ربات پیوست.\n"
                            "مبلغ <b>۲,۰۰۰ تومان</b> پاداش به کیف پول شما واریز گردید! 🎁\n\n"
                            f"💰 <b>موجودی فعلی شما: {referrer.balance_toman:,} تومان</b>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception as exc:
                    logger.warning(f"Could not notify referrer {referrer.telegram_id}: {exc}")

    try:
        # 1. Set persistent keyboard under chat input
        sent_welcome = await bot.send_message(
            chat_id=chat_id,
            text=WELCOME_TEXT.format(name=from_user.first_name or "کاربر"),
            parse_mode="HTML",
            reply_markup=main_menu_kb(is_admin=is_admin, user_id=user_id),
        )

        # 2. Show rich colorful inline menu inside chat
        await bot.send_message(
            chat_id=chat_id,
            text=(
                "⚡️ <b>پنل دسترسی سریع نت ملی³⁶⁹:</b>\n"
                "یکی از گزینه‌های زیر را انتخاب نمایید:"
            ),
            parse_mode="HTML",
            reply_markup=main_menu_inline_kb(is_admin=is_admin, user_id=user_id),
        )

        target_msg = source_message or sent_welcome

        # Handle deep-linking actions (e.g. from broadcast buttons & promo links)
        if deep_arg:
            clean_arg = deep_arg.lower()
            if clean_arg.startswith(("promo_", "discount_", "code_")):
                raw_code = deep_arg.split("_", 1)[1]
                from html import escape as html_escape
                from bot.services.discounts import (
                    format_discount_value,
                    format_iran_dt,
                    format_os_fa,
                    format_scope_fa,
                    normalize_promo_code,
                    preview_discount_for_deeplink,
                )
                async with AsyncSessionLocal() as s:
                    ok, disc, err_msg = await preview_discount_for_deeplink(s, raw_code, user_id)
                norm_code = normalize_promo_code(raw_code)
                if not ok or not disc:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"⚠️ <b>کد تخفیف <code>{html_escape(norm_code)}</code> فعال نیست</b>\n\n"
                            f"▫️ {err_msg}"
                        ),
                        parse_mode="HTML",
                    )
                else:
                    rules = [f"▫️ 🎯 محدوده: <b>{format_scope_fa(disc.applies_to)}</b>"]
                    if disc.target_os and disc.target_os != "ALL":
                        rules.append(f"▫️ 📱 سیستم‌عامل: <b>{format_os_fa(disc.target_os)}</b>")
                    if disc.min_order_toman and disc.min_order_toman > 0:
                        rules.append(f"▫️ 📉 حداقل سفارش: <b>{disc.min_order_toman:,} تومان</b>")
                    if disc.expire_at:
                        rules.append(f"▫️ ⏰ اعتبار تا: <b>{format_iran_dt(disc.expire_at)}</b>")
                    if disc.max_usage > 0:
                        rem = max(0, disc.max_usage - disc.used_count)
                        rules.append(f"▫️ ⚡️ ظرفیت باقی‌مانده: <b>{rem:,} نفر</b>")
                    if disc.first_purchase_only:
                        rules.append("▫️ 🥇 ویژه: <b>خرید اول</b>")
                    rules_txt = "\n".join(rules)

                    cta_rows = []
                    if disc.applies_to in ("ALL", "BUY"):
                        cta_rows.append([
                            types.InlineKeyboardButton(
                                text=f"🚀 خرید سرویس با کد {disc.code}",
                                callback_data=f"buy:promo:{disc.code}",
                            )
                        ])
                    if disc.applies_to in ("ALL", "RENEW"):
                        cta_rows.append([
                            types.InlineKeyboardButton(text="♻️ تمدید سرویس", callback_data="renew:start")
                        ])
                    if disc.applies_to in ("ALL", "EXTRA"):
                        cta_rows.append([
                            types.InlineKeyboardButton(text="♾️ خرید حجم اضافه", callback_data="extra:start")
                        ])

                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"🎁 <b>کد تخفیف ویژه برای شما فعال است!</b>\n\n"
                            f"🔑 کد تخفیف: <code>{html_escape(disc.code)}</code>\n"
                            f"💰 مقدار هدیه: <b>{format_discount_value(disc)}</b>\n\n"
                            f"{rules_txt}\n\n"
                            "برای استفاده، روی گزینه زیر بزنید یا کد را در مرحله پرداخت وارد نمایید:"
                        ),
                        parse_mode="HTML",
                        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=cta_rows),
                    )
            elif source_message is not None:
                if clean_arg in ("buy", "shop", "order", "new"):
                    from bot.handlers.user.buy import buy_start
                    await buy_start(target_msg, state)
                elif clean_arg in ("services", "my_services", "configs", "myservices"):
                    from bot.handlers.user.services import list_services
                    await list_services(target_msg)
                elif clean_arg in ("guide", "help", "tutorial", "learn"):
                    from bot.handlers.user.guide import show_guide
                    await show_guide(target_msg)
                elif clean_arg in ("wallet", "account", "balance"):
                    from bot.handlers.user.account import show_account
                    await show_account(target_msg, state)
                elif clean_arg in ("support", "ticket"):
                    from bot.handlers.user.support import start_support
                    await start_support(target_msg, state)
    except TelegramForbiddenError:
        logger.info(f"User {user_id} blocked the bot on /start")
        try:
            async with AsyncSessionLocal() as s:
                await s.execute(update(User).where(User.telegram_id == user_id).values(is_blocked=True))
                await s.commit()
        except Exception:
            pass
    except Exception as exc:
        logger.warning(f"Failed to send start welcome to {user_id}: {exc}")


@router.message(Command("menu"))
@router.message(F.text.in_({"منو", "منوی اصلی", "🔙 منوی اصلی", "بازگشت به منوی اصلی"}))
async def cmd_menu(message: types.Message, state: FSMContext) -> None:
    await state.clear()
    user_id = message.from_user.id
    is_admin = is_admin_user(user_id)
    await message.answer(
        WELCOME_TEXT.format(name=message.from_user.first_name or "کاربر"),
        parse_mode="HTML",
        reply_markup=main_menu_kb(is_admin=is_admin, user_id=user_id),
    )
    await message.answer(
        "⚡️ <b>پنل دسترسی سریع نت ملی³⁶⁹:</b>\n"
        "یکی از گزینه‌های زیر را انتخاب نمایید:",
        parse_mode="HTML",
        reply_markup=main_menu_inline_kb(is_admin=is_admin, user_id=user_id),
    )


@router.callback_query(F.data == "menu:main")
async def show_main_inline_menu(callback: types.CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    user_id = callback.from_user.id
    is_admin = is_admin_user(user_id)
    await callback.message.edit_text(
        "به منوی اصلی بازگشتید! 🚀\n\n"
        "جهت استفاده از خدمات، یکی از گزینه‌های زیر را انتخاب فرمایید:",
        parse_mode="HTML",
        reply_markup=main_menu_inline_kb(is_admin=is_admin, user_id=user_id),
    )
    if is_admin:
        # Guarantee that the admin's bottom keyboard is refreshed with the admin button
        await callback.bot.send_message(
            chat_id=user_id,
            text="👑 <b>دسترسی مدیریت نت ملی³⁶⁹ فعال است.</b>",
            parse_mode="HTML",
            reply_markup=main_menu_kb(is_admin=True, user_id=user_id),
        )
    await callback.answer()


@router.callback_query(F.data == "admin:menu")
async def open_admin_via_menu(callback: types.CallbackQuery, state: FSMContext) -> None:
    from bot.handlers.admin.panel import admin_dashboard
    await admin_dashboard(callback, state)
