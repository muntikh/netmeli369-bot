from __future__ import annotations

import time
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot, F, Router, types
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from loguru import logger

from bot.config import is_admin_user, settings
from bot.db.database import AsyncSessionLocal
from bot.db.models import User

router = Router(name="force_join")

# Cache verified memberships briefly to keep button clicks instant and avoid API spam
_MEMBER_CACHE_TTL = 60.0
_member_cache: dict[tuple[int, str], float] = {}

# Cache exempt flag (is_exempt_join) briefly
_exempt_cache: dict[int, tuple[float, bool]] = {}

# Backoff cache if bot is not yet admin in a configured channel (prevents lockout & log spam)
_CHANNEL_ERR_BACKOFF = 30.0
_LOG_THROTTLE_SECONDS = 600.0
_channel_error_until: dict[str, float] = {}
_channel_last_log: dict[str, float] = {}

# Remember /start deep-link payload (e.g. ref_XXXX, promo_XXXX) until user finishes joining
_pending_deep_args: dict[int, tuple[float, str]] = {}
_PENDING_ARG_TTL = 1800.0  # 30 minutes

# Active input/upload flows where we shouldn't interrupt mid-action with a join prompt
_SKIP_STATES = {
    "BuyStates:awaiting_receipt",
    "RenewStates:awaiting_receipt",
    "ExtraDataStates:awaiting_receipt",
    "WalletStates:awaiting_deposit_receipt",
    "SupportStates:writing_message",
}

_VALID_MEMBER_STATUSES = {"member", "administrator", "creator"}


def normalize_channel_ref(raw: str) -> tuple[str | int, str]:
    """
    Normalizes a channel entry into (chat_id_or_username, public_url).
    Supports '@Netmeli_369', 't.me/Netmeli_369', 'https://t.me/Netmeli_369', or '-100...'.
    """
    s = raw.strip()
    if s.startswith(("https://t.me/", "http://t.me/")):
        slug = s.split("t.me/", 1)[1].strip("/").split("?", 1)[0]
        if slug.startswith("+"):
            return s, s
        return f"@{slug}", f"https://t.me/{slug}"
    if s.startswith("t.me/"):
        slug = s.split("t.me/", 1)[1].strip("/").split("?", 1)[0]
        if slug.startswith("+"):
            return f"https://t.me/{slug}", f"https://t.me/{slug}"
        return f"@{slug}", f"https://t.me/{slug}"
    if s.startswith("@"):
        slug = s[1:].strip()
        return f"@{slug}", f"https://t.me/{slug}"
    if s.lstrip("-").isdigit():
        cid = int(s)
        return cid, ""
    return f"@{s}", f"https://t.me/{s}"


def _format_channel_label(chat_ref: str | int, idx: int, total: int) -> str:
    if isinstance(chat_ref, str) and chat_ref.startswith("@"):
        if total == 1:
            return "📢 عضویت در کانال نت ملی³⁶⁹"
        return f"📢 عضویت در کانال {chat_ref}"
    return "📢 عضویت در کانال نت ملی³⁶⁹" if total == 1 else f"📢 عضویت در کانال {idx}"


def build_force_join_markup(missing: list[tuple[str | int, str]]) -> types.InlineKeyboardMarkup:
    rows: list[list[types.InlineKeyboardButton]] = []
    total = len(missing)
    for idx, (chat_ref, url) in enumerate(missing, start=1):
        if url:
            rows.append([
                types.InlineKeyboardButton(
                    text=_format_channel_label(chat_ref, idx, total),
                    url=url,
                )
            ])
    rows.append([
        types.InlineKeyboardButton(
            text="✅ عضو شدم",
            callback_data="join_check:verify",
        )
    ])
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


def build_force_join_text(missing: list[tuple[str | int, str]]) -> str:
    channel_lines = []
    for chat_ref, _ in missing:
        if isinstance(chat_ref, str) and chat_ref.startswith("@"):
            channel_lines.append(f"▫️ {chat_ref}")
    ch_block = ("\n" + "\n".join(channel_lines) + "\n") if channel_lines else "\n"
    return (
        "📢 <b>عضویت در کانال رسمی نت ملی³⁶⁹</b>\n\n"
        "برای استفاده از ربات، لطفاً ابتدا در کانال زیر عضو شوید:\n"
        f"{ch_block}\n"
        "پس از عضویت، روی دکمه <b>«✅ عضو شدم»</b> بزنید تا ربات بلافاصله باز شود."
    )


def _save_pending_deep_arg(user_id: int, deep_arg: str) -> None:
    if deep_arg:
        _pending_deep_args[user_id] = (time.time(), deep_arg)


def _pop_pending_deep_arg(user_id: int) -> str:
    entry = _pending_deep_args.pop(user_id, None)
    if not entry:
        return ""
    ts, arg = entry
    if time.time() - ts > _PENDING_ARG_TTL:
        return ""
    return arg


async def _is_user_exempt(user_id: int) -> bool:
    if is_admin_user(user_id):
        return True
    now = time.time()
    cached = _exempt_cache.get(user_id)
    if cached and (now - cached[0]) < _MEMBER_CACHE_TTL:
        return cached[1]
    exempt = False
    try:
        async with AsyncSessionLocal() as session:
            user = await session.get(User, user_id)
            exempt = bool(user and user.is_exempt_join)
    except Exception:
        exempt = False
    _exempt_cache[user_id] = (now, exempt)
    return exempt


async def get_missing_channels(
    bot: Bot,
    user_id: int,
    force_refresh: bool = False,
) -> list[tuple[str | int, str]]:
    """
    Returns list of (chat_ref, url) channels that `user_id` has NOT joined yet.
    Fail-open per channel if Telegram reports the bot lacks admin/member-list access
    (so users are never permanently locked out if the bot hasn't been made admin yet).
    """
    channels = settings.mandatory_channels
    if not channels:
        return []

    now = time.time()
    missing: list[tuple[str | int, str]] = []

    for raw in channels:
        chat_ref, url = normalize_channel_ref(raw)
        if not isinstance(chat_ref, (str, int)):
            continue
        cache_key = (user_id, str(chat_ref))
        err_key = str(chat_ref)

        # Avoid hammering Telegram if channel lookup recently failed due to missing admin rights
        if not force_refresh and now < _channel_error_until.get(err_key, 0.0):
            continue

        if not force_refresh:
            cached_ts = _member_cache.get(cache_key)
            if cached_ts and (now - cached_ts) < _MEMBER_CACHE_TTL:
                continue

        try:
            member = await bot.get_chat_member(chat_id=chat_ref, user_id=user_id)
            _channel_error_until.pop(err_key, None)
            status = str(getattr(member, "status", "")).lower()
            is_member = status in _VALID_MEMBER_STATUSES or (
                status == "restricted" and bool(getattr(member, "is_member", False))
            )
            if is_member:
                _member_cache[cache_key] = now
            else:
                _member_cache.pop(cache_key, None)
                missing.append((chat_ref, url))
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            err_text = str(exc).lower()
            # If user simply isn't found in channel, treat as not joined ONLY when bot has access
            if any(k in err_text for k in (
                "member list is inaccessible",
                "bot is not a member",
                "bot was kicked",
                "chat not found",
                "need administrator rights",
                "not enough rights",
            )):
                _channel_error_until[err_key] = now + _CHANNEL_ERR_BACKOFF
                last_log = _channel_last_log.get(err_key, 0.0)
                if now - last_log >= _LOG_THROTTLE_SECONDS:
                    _channel_last_log[err_key] = now
                    logger.warning(
                        f"ForceJoin: ربات در کانال {chat_ref} ادمین نیست یا دسترسی بررسی عضویت ندارد ({exc}). "
                        "به‌صورت موقت قفل عضویت رد می‌شود تا کاربران مسدود نشوند."
                    )
                continue
            if "user not found" in err_text or "participant_id_invalid" in err_text:
                _member_cache.pop(cache_key, None)
                missing.append((chat_ref, url))
                continue
            logger.warning(f"ForceJoin error checking {user_id} in {chat_ref}: {exc}")
        except TelegramAPIError as exc:
            logger.warning(f"ForceJoin TelegramAPIError for {chat_ref}: {exc}")
        except Exception as exc:
            logger.warning(f"ForceJoin unexpected error for {chat_ref}: {exc}")

    return missing


class MandatoryJoinMiddleware(BaseMiddleware):
    """
    Enforces Telegram-standard mandatory channel join cleanly without annoying UX:
    - Admins and exempt users bypass completely.
    - Active receipt/ticket uploads are never interrupted mid-flow.
    - Verified members are cached for 60s for instant navigation.
    - /start deep-links (ref_ / promo_ / shortcuts) are preserved until verified.
    - Fail-open if bot is not yet admin in the target channel.
    """

    async def __call__(
        self,
        handler: Callable[[types.TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: types.TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        if not settings.mandatory_channels:
            return await handler(event, data)

        user = data.get("event_from_user")
        if not user or user.is_bot:
            return await handler(event, data)

        # Always let the verify button reach its own handler
        if isinstance(event, types.CallbackQuery) and event.data == "join_check:verify":
            return await handler(event, data)

        # Never enforce inside groups/channels (only private chat with the bot)
        chat = None
        if isinstance(event, types.Message):
            chat = event.chat
        elif isinstance(event, types.CallbackQuery) and event.message:
            chat = event.message.chat
        if chat and chat.type != "private":
            return await handler(event, data)

        if await _is_user_exempt(user.id):
            return await handler(event, data)

        # Don't interrupt an active receipt upload or support ticket message
        state: Optional[FSMContext] = data.get("state")
        if state:
            current_state = await state.get_state()
            if current_state in _SKIP_STATES:
                return await handler(event, data)

        bot: Optional[Bot] = data.get("bot")
        if not bot:
            return await handler(event, data)

        missing = await get_missing_channels(bot, user.id, force_refresh=False)
        if not missing:
            return await handler(event, data)

        # Preserve /start deep-link payload so referrals & promos work seamlessly after joining
        if isinstance(event, types.Message) and event.text and event.text.strip().startswith("/start"):
            parts = event.text.strip().split(maxsplit=1)
            if len(parts) > 1 and parts[1].strip():
                _save_pending_deep_arg(user.id, parts[1].strip())

        text = build_force_join_text(missing)
        markup = build_force_join_markup(missing)

        if isinstance(event, types.Message):
            await event.answer(text, parse_mode="HTML", reply_markup=markup)
        elif isinstance(event, types.CallbackQuery):
            await event.answer("لطفاً ابتدا در کانال رسمی ربات عضو شوید.", show_alert=False)
            if event.message:
                try:
                    await event.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
                except Exception:
                    await event.message.answer(text, parse_mode="HTML", reply_markup=markup)
        return None


@router.callback_query(F.data == "join_check:verify")
async def verify_join_callback(callback: types.CallbackQuery, state: FSMContext) -> None:
    user_id = callback.from_user.id
    missing = await get_missing_channels(callback.bot, user_id, force_refresh=True)

    if missing:
        channel_names = "، ".join(
            str(ch) for ch, _ in missing if isinstance(ch, str) and ch.startswith("@")
        ) or "کانال رسمی ربات"
        await callback.answer(
            f"هنوز عضویت شما در {channel_names} تأیید نشد.\nلطفاً ابتدا عضو شوید و دوباره «✅ عضو شدم» را بزنید.",
            show_alert=True,
        )
        return

    await callback.answer("✅ عضویت شما تأیید شد! خوش آمدید 🎉", show_alert=False)

    if callback.message:
        try:
            await callback.message.delete()
        except Exception:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass

    deep_arg = _pop_pending_deep_arg(user_id)
    target_chat_id = callback.message.chat.id if callback.message else user_id

    from bot.handlers.user.start import send_start_flow  # noqa: PLC0415

    await send_start_flow(
        bot=callback.bot,
        from_user=callback.from_user,
        chat_id=target_chat_id,
        deep_arg=deep_arg,
        state=state,
    )
