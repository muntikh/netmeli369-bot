from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from typing import Any, Optional

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.models import (
    Discount,
    DiscountUsage,
    Order,
    OrderStatus,
    Subscription,
)

# Iran Standard Time (permanent UTC+03:30 since 2022)
IRAN_TZ = timezone(timedelta(hours=3, minutes=30))

# Promo code charset & validation (matches Telegram deep-link payload charset too!)
_CODE_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,31}$")
_SAFE_GEN_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # excludes confusing 0, O, 1, I

_PERSIAN_ARABIC_DIGITS = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)
_ZW_CHARS = "\u200c\u200d\u200e\u200f\ufeff"

VALID_TYPES = ("PERCENT", "FIXED")
VALID_SCOPES = ("ALL", "BUY", "RENEW", "EXTRA")
VALID_TARGET_OS = ("ALL", "android", "ios")

PAID_ORDER_STATUSES = (
    OrderStatus.CONFIRMED,
    OrderStatus.PROVISIONING,
    OrderStatus.DELIVERED,
    OrderStatus.PAID_PENDING_PROVISION,
)


@dataclass(slots=True)
class DiscountEvaluation:
    ok: bool
    error_code: str = ""
    error_message: str = ""
    code: str = ""
    original_amount: int = 0
    discount_amount: int = 0
    final_amount: int = 0
    effective_percent: int = 0
    discount_label: str = ""
    discount: Optional[Discount] = None


# ─────────────────────────────────────────────────────────────
# Normalization & Parsing Helpers
# ─────────────────────────────────────────────────────────────

def to_ascii_digits(raw: str) -> str:
    if not raw:
        return ""
    return raw.translate(_PERSIAN_ARABIC_DIGITS)


def normalize_promo_code(raw: str) -> str:
    """Normalizes Persian/Arabic digits, trims zero-width/whitespace, and uppercases."""
    if not raw:
        return ""
    cleaned = to_ascii_digits(raw)
    for ch in _ZW_CHARS:
        cleaned = cleaned.replace(ch, "")
    return cleaned.strip().upper()


def is_valid_promo_code_format(code: str) -> bool:
    return bool(code and _CODE_PATTERN.match(code))


def generate_promo_code(prefix: str = "NM", length: int = 6) -> str:
    clean_prefix = re.sub(r"[^A-Z0-9]", "", normalize_promo_code(prefix))[:10]
    suffix = "".join(random.choices(_SAFE_GEN_CHARS, k=max(4, min(16, length))))
    if clean_prefix:
        return f"{clean_prefix}-{suffix}"
    return suffix


def parse_digits_int(raw: str) -> Optional[int]:
    """Parses integer from Persian/Arabic/ASCII digits, allowing commas/spaces/underscores."""
    if raw is None:
        return None
    s = to_ascii_digits(str(raw))
    for ch in _ZW_CHARS + ",، _تومان":
        s = s.replace(ch, "")
    s = s.strip()
    if not s or not s.isdigit():
        return None
    return int(s)


def parse_expiry_input(raw: str) -> tuple[bool, Optional[datetime], str]:
    """
    Parses admin date/duration input in Iran time into naive UTC datetime.
    Accepted forms:
      - '0', 'none', 'ندارد', 'بدون' -> (True, None, 'بدون انقضا')
      - '30m' -> now + 30 minutes
      - '24h' / '24س' -> now + 24 hours
      - '7d' / '7' -> now + 7 days
      - 'YYYY-MM-DD' -> end of that day (23:59:59) in Iran time -> UTC
      - 'YYYY-MM-DD HH:MM' or 'YYYY/MM/DD HH:MM' -> exact Iran time -> UTC
    """
    s = to_ascii_digits(raw or "").strip().lower()
    for ch in _ZW_CHARS:
        s = s.replace(ch, "")
    if not s:
        return False, None, "مقدار واردشده خالی است."

    if s in ("0", "none", "null", "unlimited", "off", "ندارد", "بدون", "نامحدود"):
        return True, None, "بدون محدودیت زمانی"

    now_utc = datetime.utcnow()

    m_rel = re.match(r"^(\d+)\s*(m|min|mins|h|hr|hrs|d|day|days|w|week|weeks)$", s)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        if val <= 0 or val > 3650:
            return False, None, "بازه زمانی باید بین ۱ تا ۳۶۵۰ باشد."
        if unit.startswith("m"):
            dt_utc = now_utc + timedelta(minutes=val)
        elif unit.startswith("h"):
            dt_utc = now_utc + timedelta(hours=val)
        elif unit.startswith("w"):
            dt_utc = now_utc + timedelta(weeks=val)
        else:
            dt_utc = now_utc + timedelta(days=val)
        return True, dt_utc, format_iran_dt(dt_utc)

    # Plain integer -> treat as days
    if s.isdigit():
        days = int(s)
        if days <= 0 or days > 3650:
            return False, None, "تعداد روز باید بین ۱ تا ۳۶۵۰ باشد."
        dt_utc = now_utc + timedelta(days=days)
        return True, dt_utc, format_iran_dt(dt_utc)

    # Explicit Gregorian date or datetime (Iran TZ)
    norm_dt = s.replace("/", "-").replace("t", " ").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(norm_dt, fmt)
            if fmt == "%Y-%m-%d":
                parsed = parsed.replace(hour=23, minute=59, second=59)
            iran_aware = parsed.replace(tzinfo=IRAN_TZ)
            dt_utc = iran_aware.astimezone(timezone.utc).replace(tzinfo=None)
            return True, dt_utc, format_iran_dt(dt_utc)
        except ValueError:
            continue

    return (
        False,
        None,
        "فرمت تاریخ نامعتبر است. نمونه مجاز:\n"
        "• <code>7</code> یا <code>7d</code> (۷ روز آینده)\n"
        "• <code>24h</code> (۲۴ ساعت آینده)\n"
        "• <code>2026-12-31 23:59</code> (ساعت ایران)\n"
        "• <code>0</code> (بدون محدودیت زمانی)",
    )


# ─────────────────────────────────────────────────────────────
# Formatting Helpers (Persian / Iran TZ)
# ─────────────────────────────────────────────────────────────

def format_iran_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return "بدون محدودیت"
    utc_aware = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    iran_dt = utc_aware.astimezone(IRAN_TZ)
    return iran_dt.strftime("%Y/%m/%d — %H:%M")


def format_remaining_time(expire_at: Optional[datetime]) -> str:
    if not expire_at:
        return "نامحدود"
    now = datetime.utcnow()
    if expire_at <= now:
        return "منقضی‌شده"
    delta = expire_at - now
    days = delta.days
    hours, rem = divmod(delta.seconds, 3600)
    minutes = rem // 60
    parts = []
    if days > 0:
        parts.append(f"{days} روز")
    if hours > 0:
        parts.append(f"{hours} ساعت")
    if days == 0 and minutes > 0:
        parts.append(f"{minutes} دقیقه")
    return " و ".join(parts) if parts else "کمتر از ۱ دقیقه"


def format_scope_fa(scope: str) -> str:
    return {
        "ALL": "همه بخش‌ها (خرید، تمدید، حجم اضافه)",
        "BUY": "فقط خرید سرویس جدید",
        "RENEW": "فقط تمدید سرویس",
        "EXTRA": "فقط خرید حجم اضافه",
    }.get((scope or "ALL").upper(), "همه بخش‌ها")


def format_scope_short_fa(scope: str) -> str:
    return {
        "ALL": "همه بخش‌ها",
        "BUY": "خرید جدید",
        "RENEW": "تمدید",
        "EXTRA": "حجم اضافه",
    }.get((scope or "ALL").upper(), "همه بخش‌ها")


def format_os_fa(target_os: str) -> str:
    return {
        "ALL": "همه سیستم‌عامل‌ها",
        "android": "فقط اندروید",
        "ios": "فقط آیفون (iOS)",
    }.get(target_os or "ALL", "همه سیستم‌عامل‌ها")


def format_discount_value(discount: Discount) -> str:
    dtype = (discount.discount_type or "PERCENT").upper()
    if dtype == "FIXED":
        return f"{int(discount.fixed_amount_toman):,} تومان تخفیف ثابت"
    base = f"{int(discount.percent)}٪ تخفیف"
    if discount.max_discount_toman and discount.max_discount_toman > 0:
        return f"{base} (سقف {int(discount.max_discount_toman):,} تومان)"
    return base


def format_discount_value_short(discount: Discount) -> str:
    dtype = (discount.discount_type or "PERCENT").upper()
    if dtype == "FIXED":
        return f"{int(discount.fixed_amount_toman):,} ت"
    return f"{int(discount.percent)}٪"


def get_discount_status_badge(discount: Discount) -> tuple[str, str]:
    """Returns (emoji, Persian status label)."""
    now = datetime.utcnow()
    if not discount.is_active:
        return "🔴", "غیرفعال"
    if discount.starts_at and discount.starts_at > now:
        return "⏳", "زمان‌بندی‌شده"
    if discount.expire_at and discount.expire_at <= now:
        return "⏰", "منقضی‌شده"
    if discount.max_usage > 0 and discount.used_count >= discount.max_usage:
        return "🚫", "تکمیل ظرفیت"
    return "🟢", "فعال"


def format_discount_breakdown_lines(
    original_amount: int,
    discount_code: Optional[str],
    discount_amount: int,
    final_amount: int,
) -> str:
    """Reusable HTML snippet for pre-invoices, receipts, delivery, and tracking."""
    if not discount_code or discount_amount <= 0:
        return f"▫️ 💰 <b>مبلغ نهایی قابل پرداخت: {final_amount:,} تومان</b>"

    safe_code = html_escape(discount_code)
    free_tag = " (رایگان 🎉)" if final_amount == 0 else ""
    return (
        f"▫️ 💵 مبلغ اصلی: <s>{original_amount:,} تومان</s>\n"
        f"▫️ 🎁 تخفیف (<code>{safe_code}</code>): <b>-{discount_amount:,} تومان</b>\n"
        f"▫️ 💰 <b>مبلغ نهایی قابل پرداخت: {final_amount:,} تومان{free_tag}</b>"
    )


# ─────────────────────────────────────────────────────────────
# Pure Calculation Engine (Exact Integer Arithmetic)
# ─────────────────────────────────────────────────────────────

def calculate_discount_amounts(
    discount: Discount, original_amount: int
) -> tuple[int, int, int]:
    """
    Calculates exact integer (discount_amount, final_amount, effective_percent).
    Guarantees:
      - 0 <= discount_amount <= original_amount
      - discount_amount + final_amount == original_amount
      - No floating-point precision drift
    """
    orig = max(0, int(original_amount))
    if orig == 0:
        return 0, 0, 0

    dtype = (discount.discount_type or "PERCENT").upper()
    if dtype == "FIXED":
        raw_disc = max(0, int(discount.fixed_amount_toman or 0))
    else:
        pct = max(0, min(100, int(discount.percent or 0)))
        raw_disc = (orig * pct) // 100
        cap = int(discount.max_discount_toman or 0)
        if cap > 0:
            raw_disc = min(raw_disc, cap)

    discount_amount = max(0, min(orig, raw_disc))
    final_amount = orig - discount_amount
    effective_percent = int(round((discount_amount * 100) / orig)) if orig > 0 else 0
    return discount_amount, final_amount, effective_percent


# ─────────────────────────────────────────────────────────────
# Shared Rule Checker (Single Source of Truth)
# ─────────────────────────────────────────────────────────────

async def _check_common_rules(
    session: AsyncSession,
    discount: Discount,
    user_id: int,
    original_amount: int,
    scope: str,
    target_os: Optional[str],
    now: datetime,
    check_global_quota: bool = True,
) -> Optional[tuple[str, str]]:
    """Returns (error_code, persian_error_message) if ineligible, else None."""
    norm_scope = (scope or "BUY").upper()

    if not discount.is_active:
        return "inactive", "این کد تخفیف در حال حاضر غیرفعال است."

    if discount.starts_at and discount.starts_at > now:
        return (
            "not_started",
            f"این کد تخفیف هنوز فعال نشده است.\n"
            f"⏰ زمان شروع: <b>{format_iran_dt(discount.starts_at)}</b>",
        )

    if discount.expire_at and discount.expire_at <= now:
        return "expired", "مهلت استفاده از این کد تخفیف به پایان رسیده است."

    if check_global_quota and discount.max_usage > 0 and discount.used_count >= discount.max_usage:
        return "quota_exhausted", "ظرفیت استفاده از این کد تخفیف تکمیل شده است."

    # Private personal coupon check (generic message avoids leaking target user ID)
    if discount.target_user_id and int(discount.target_user_id) != int(user_id):
        return "user_not_allowed", "این کد تخفیف برای حساب کاربری شما مجاز نیست."

    # Scope check
    allowed_scope = (discount.applies_to or "ALL").upper()
    if allowed_scope != "ALL" and allowed_scope != norm_scope:
        return (
            "wrong_scope",
            f"این کد تخفیف فقط برای بخش <b>«{format_scope_short_fa(allowed_scope)}»</b> معتبر است.",
        )

    # OS targeting check (only relevant on BUY flow)
    allowed_os = discount.target_os or "ALL"
    if norm_scope == "BUY" and allowed_os != "ALL" and target_os and target_os != allowed_os:
        return (
            "wrong_os",
            f"این کد تخفیف فقط برای پلن‌های <b>{format_os_fa(allowed_os)}</b> معتبر است.",
        )

    # Minimum order check
    if discount.min_order_toman and discount.min_order_toman > 0 and original_amount < discount.min_order_toman:
        return (
            "below_min",
            f"حداقل مبلغ سفارش برای استفاده از این کد تخفیف "
            f"<b>{int(discount.min_order_toman):,} تومان</b> است.\n"
            f"مبلغ فعلی سفارش شما: <b>{original_amount:,} تومان</b>",
        )

    # First-purchase-only check
    if discount.first_purchase_only:
        paid_orders = await session.scalar(
            select(func.count(Order.id)).where(
                Order.user_id == user_id,
                Order.status.in_(PAID_ORDER_STATUSES),
            )
        ) or 0
        existing_subs = await session.scalar(
            select(func.count(Subscription.id)).where(Subscription.user_id == user_id)
        ) or 0
        if paid_orders > 0 or existing_subs > 0:
            return "not_first_purchase", "این کد تخفیف فقط ویژه <b>خرید اول</b> کاربران جدید است."

    # Per-user usage limit (counts both RESERVED and USED to prevent parallel abuse)
    if discount.per_user_limit and discount.per_user_limit > 0:
        user_used = await session.scalar(
            select(func.count(DiscountUsage.id)).where(
                DiscountUsage.discount_code == discount.code,
                DiscountUsage.user_id == user_id,
                DiscountUsage.status.in_(("RESERVED", "USED")),
            )
        ) or 0
        if user_used >= discount.per_user_limit:
            if discount.per_user_limit == 1:
                return "per_user_limit", "شما قبلاً از این کد تخفیف استفاده کرده‌اید."
            return (
                "per_user_limit",
                f"شما به سقف مجاز استفاده از این کد تخفیف ({discount.per_user_limit} بار) رسیده‌اید.",
            )

    return None


# ─────────────────────────────────────────────────────────────
# Read-Only Evaluation (Preview — Never Consumes Quota!)
# ─────────────────────────────────────────────────────────────

async def evaluate_discount_readonly(
    session: AsyncSession,
    raw_code: str,
    user_id: int,
    original_amount: int,
    scope: str = "BUY",
    target_os: Optional[str] = None,
) -> DiscountEvaluation:
    code = normalize_promo_code(raw_code)
    if not is_valid_promo_code_format(code):
        return DiscountEvaluation(
            ok=False,
            error_code="invalid_format",
            error_message="فرمت کد تخفیف نامعتبر است. فقط از حروف انگلیسی، اعداد، <code>-</code> و <code>_</code> استفاده کنید.",
            code=code,
            original_amount=original_amount,
            final_amount=original_amount,
        )

    if original_amount <= 0:
        return DiscountEvaluation(
            ok=False,
            error_code="zero_order",
            error_message="مبلغ سفارش نامعتبر است و امکان اعمال تخفیف وجود ندارد.",
            code=code,
            original_amount=original_amount,
            final_amount=original_amount,
        )

    discount = await session.get(Discount, code)
    if not discount:
        return DiscountEvaluation(
            ok=False,
            error_code="not_found",
            error_message="کد تخفیف واردشده وجود ندارد. لطفاً املای آن را بررسی فرمایید.",
            code=code,
            original_amount=original_amount,
            final_amount=original_amount,
        )

    err = await _check_common_rules(
        session=session,
        discount=discount,
        user_id=user_id,
        original_amount=original_amount,
        scope=scope,
        target_os=target_os,
        now=datetime.utcnow(),
        check_global_quota=True,
    )
    if err:
        return DiscountEvaluation(
            ok=False,
            error_code=err[0],
            error_message=err[1],
            code=code,
            original_amount=original_amount,
            final_amount=original_amount,
            discount=discount,
        )

    disc_amt, final_amt, eff_pct = calculate_discount_amounts(discount, original_amount)
    if disc_amt <= 0:
        return DiscountEvaluation(
            ok=False,
            error_code="no_benefit",
            error_message="این کد تخفیف تاثیری روی مبلغ این سفارش ندارد.",
            code=code,
            original_amount=original_amount,
            final_amount=original_amount,
            discount=discount,
        )

    return DiscountEvaluation(
        ok=True,
        code=discount.code,
        original_amount=original_amount,
        discount_amount=disc_amt,
        final_amount=final_amt,
        effective_percent=eff_pct,
        discount_label=format_discount_value(discount),
        discount=discount,
    )


async def preview_discount_for_deeplink(
    session: AsyncSession,
    raw_code: str,
    user_id: int,
) -> tuple[bool, Optional[Discount], str]:
    """Read-only preview for /start promo_CODE deep-links."""
    code = normalize_promo_code(raw_code)
    if not is_valid_promo_code_format(code):
        return False, None, "کد تخفیف موجود در لینک نامعتبر است."

    discount = await session.get(Discount, code)
    if not discount:
        return False, None, "این کد تخفیف یافت نشد یا حذف شده است."

    now = datetime.utcnow()
    if not discount.is_active:
        return False, discount, "این کد تخفیف در حال حاضر غیرفعال است."
    if discount.starts_at and discount.starts_at > now:
        return False, discount, f"این کد تخفیف از تاریخ <b>{format_iran_dt(discount.starts_at)}</b> فعال می‌شود."
    if discount.expire_at and discount.expire_at <= now:
        return False, discount, "مهلت استفاده از این کد تخفیف به پایان رسیده است."
    if discount.max_usage > 0 and discount.used_count >= discount.max_usage:
        return False, discount, "ظرفیت استفاده از این کد تخفیف تکمیل شده است."
    if discount.target_user_id and int(discount.target_user_id) != int(user_id):
        return False, None, "این کد تخفیف برای حساب کاربری شما مجاز نیست."
    if discount.per_user_limit and discount.per_user_limit > 0:
        used_cnt = await session.scalar(
            select(func.count(DiscountUsage.id)).where(
                DiscountUsage.discount_code == discount.code,
                DiscountUsage.user_id == user_id,
                DiscountUsage.status.in_(("RESERVED", "USED")),
            )
        ) or 0
        if used_cnt >= discount.per_user_limit:
            return False, discount, "شما قبلاً از این کد تخفیف استفاده کرده‌اید."

    if discount.first_purchase_only:
        paid_orders = await session.scalar(
            select(func.count(Order.id)).where(
                Order.user_id == user_id,
                Order.status.in_(PAID_ORDER_STATUSES),
            )
        ) or 0
        existing_subs = await session.scalar(
            select(func.count(Subscription.id)).where(Subscription.user_id == user_id)
        ) or 0
        if paid_orders > 0 or existing_subs > 0:
            return False, discount, "این کد تخفیف فقط ویژه خرید اول کاربران جدید است."

    return True, discount, ""


# ─────────────────────────────────────────────────────────────
# Atomic Reservation / Consumption / Finalize / Release
# ─────────────────────────────────────────────────────────────

async def reserve_discount_in_tx(
    session: AsyncSession,
    raw_code: str,
    user_id: int,
    original_amount: int,
    order_id: Optional[str],
    order_type: str = "BUY",
    target_os: Optional[str] = None,
    usage_status: str = "RESERVED",
) -> tuple[DiscountEvaluation, Optional[DiscountUsage]]:
    """
    Atomically validates AND reserves/consumes 1 quota slot inside the caller's DB transaction.
    DOES NOT call commit() — caller must commit() after creating Order / deducting wallet,
    or rollback() on any failure so quota is NEVER leaked!

    Concurrency safety:
      Step 1 runs a conditional SQL UPDATE on `discounts` which immediately acquires SQLite's
      writer lock and enforces active / window / max_usage atomically across all coroutines
      and processes.
      Step 2 re-checks per-user limit, scope, OS, min_order, first-purchase under that lock.
      Step 3 inserts the `DiscountUsage` row and flushes (caller commits or rolls back).
    """
    code = normalize_promo_code(raw_code)
    if not is_valid_promo_code_format(code):
        return (
            DiscountEvaluation(
                ok=False,
                error_code="invalid_format",
                error_message="فرمت کد تخفیف نامعتبر است.",
                code=code,
                original_amount=original_amount,
                final_amount=original_amount,
            ),
            None,
        )

    if original_amount <= 0:
        return (
            DiscountEvaluation(
                ok=False,
                error_code="zero_order",
                error_message="مبلغ سفارش نامعتبر است.",
                code=code,
                original_amount=original_amount,
                final_amount=original_amount,
            ),
            None,
        )

    now = datetime.utcnow()

    # Step 1: Atomic Compare-And-Swap increment (acquires SQLite write lock immediately!)
    upd = await session.execute(
        update(Discount)
        .where(
            Discount.code == code,
            Discount.is_active.is_(True),
            ((Discount.starts_at.is_(None)) | (Discount.starts_at <= now)),
            ((Discount.expire_at.is_(None)) | (Discount.expire_at > now)),
            ((Discount.max_usage == 0) | (Discount.used_count < Discount.max_usage)),
        )
        .values(used_count=Discount.used_count + 1, updated_at=now)
    )

    if upd.rowcount != 1:
        # Determine accurate error reason without leaking private info
        discount = await session.get(Discount, code)
        if not discount:
            msg = "کد تخفیف واردشده وجود ندارد."
            ec = "not_found"
        elif not discount.is_active:
            msg = "این کد تخفیف غیرفعال شده است."
            ec = "inactive"
        elif discount.starts_at and discount.starts_at > now:
            msg = f"این کد تخفیف هنوز فعال نشده است (شروع: {format_iran_dt(discount.starts_at)})."
            ec = "not_started"
        elif discount.expire_at and discount.expire_at <= now:
            msg = "مهلت استفاده از این کد تخفیف به پایان رسیده است."
            ec = "expired"
        else:
            msg = "ظرفیت استفاده از این کد تخفیف تکمیل شده است."
            ec = "quota_exhausted"
        await session.rollback()
        return (
            DiscountEvaluation(
                ok=False,
                error_code=ec,
                error_message=msg,
                code=code,
                original_amount=original_amount,
                final_amount=original_amount,
            ),
            None,
        )

    # Fetch fresh row inside the write-locked transaction
    discount = (
        await session.execute(
            select(Discount).where(Discount.code == code).execution_options(populate_existing=True)
        )
    ).scalar_one()

    # Step 2: Enforce remaining eligibility rules under the write lock
    err = await _check_common_rules(
        session=session,
        discount=discount,
        user_id=user_id,
        original_amount=original_amount,
        scope=order_type,
        target_os=target_os,
        now=now,
        check_global_quota=False,  # already atomically checked & reserved in Step 1!
    )
    if err:
        await session.rollback()
        return (
            DiscountEvaluation(
                ok=False,
                error_code=err[0],
                error_message=err[1],
                code=code,
                original_amount=original_amount,
                final_amount=original_amount,
                discount=discount,
            ),
            None,
        )

    disc_amt, final_amt, eff_pct = calculate_discount_amounts(discount, original_amount)
    if disc_amt <= 0:
        await session.rollback()
        return (
            DiscountEvaluation(
                ok=False,
                error_code="no_benefit",
                error_message="این کد تخفیف تاثیری روی مبلغ این سفارش ندارد.",
                code=code,
                original_amount=original_amount,
                final_amount=original_amount,
                discount=discount,
            ),
            None,
        )

    # Step 3: Create auditable DiscountUsage record
    usage = DiscountUsage(
        discount_code=discount.code,
        user_id=user_id,
        order_id=order_id,
        order_type=(order_type or "BUY").upper(),
        original_amount_toman=original_amount,
        discount_amount_toman=disc_amt,
        final_amount_toman=final_amt,
        status=usage_status,
        receipt_submitted=False,
        created_at=now,
        used_at=now if usage_status == "USED" else None,
    )
    session.add(usage)
    await session.flush()

    ev = DiscountEvaluation(
        ok=True,
        code=discount.code,
        original_amount=original_amount,
        discount_amount=disc_amt,
        final_amount=final_amt,
        effective_percent=eff_pct,
        discount_label=format_discount_value(discount),
        discount=discount,
    )
    return ev, usage


async def mark_discount_receipt_submitted(
    session: AsyncSession,
    usage_id: Optional[int] = None,
    order_id: Optional[str] = None,
) -> bool:
    """Marks receipt_submitted=True so auto-expiry won't release a reservation awaiting admin review."""
    if usage_id and usage_id > 0:
        upd = await session.execute(
            update(DiscountUsage)
            .where(DiscountUsage.id == usage_id, DiscountUsage.status == "RESERVED")
            .values(receipt_submitted=True)
        )
        await session.commit()
        return upd.rowcount > 0
    if order_id:
        upd = await session.execute(
            update(DiscountUsage)
            .where(DiscountUsage.order_id == order_id, DiscountUsage.status == "RESERVED")
            .values(receipt_submitted=True)
        )
        await session.commit()
        return upd.rowcount > 0
    return False


async def finalize_discount_usage(session: AsyncSession, usage_id: Optional[int]) -> bool:
    """Atomically transitions RESERVED -> USED (idempotent)."""
    if not usage_id or usage_id <= 0:
        return False
    now = datetime.utcnow()
    upd = await session.execute(
        update(DiscountUsage)
        .where(DiscountUsage.id == usage_id, DiscountUsage.status == "RESERVED")
        .values(status="USED", used_at=now)
    )
    await session.commit()
    return upd.rowcount == 1


async def finalize_discount_for_order(session: AsyncSession, order_id: str, commit: bool = True) -> bool:
    if not order_id:
        return False
    now = datetime.utcnow()
    upd = await session.execute(
        update(DiscountUsage)
        .where(DiscountUsage.order_id == order_id, DiscountUsage.status == "RESERVED")
        .values(status="USED", used_at=now)
    )
    if commit:
        await session.commit()
    return upd.rowcount > 0


async def release_discount_usage(session: AsyncSession, usage_id: Optional[int], commit: bool = True) -> bool:
    """
    Atomically transitions RESERVED -> RELEASED and decrements discounts.used_count.
    Double-release is strictly impossible because only the caller winning rowcount == 1 decrements!
    """
    if not usage_id or usage_id <= 0:
        return False
    usage = await session.get(DiscountUsage, usage_id)
    if not usage:
        return False
    now = datetime.utcnow()
    upd = await session.execute(
        update(DiscountUsage)
        .where(DiscountUsage.id == usage_id, DiscountUsage.status == "RESERVED")
        .values(status="RELEASED", released_at=now)
    )
    if upd.rowcount != 1:
        if commit:
            await session.rollback()
        return False

    await session.execute(
        update(Discount)
        .where(Discount.code == usage.discount_code)
        .values(
            used_count=case((Discount.used_count > 0, Discount.used_count - 1), else_=0),
            updated_at=now,
        )
    )
    if commit:
        await session.commit()
    return True


async def release_discount_for_order(session: AsyncSession, order_id: str, commit: bool = True) -> int:
    """Atomically releases any RESERVED DiscountUsage records tied to an order_id."""
    if not order_id:
        return 0
    rows = (
        await session.execute(
            select(DiscountUsage.id).where(
                DiscountUsage.order_id == order_id,
                DiscountUsage.status == "RESERVED",
            )
        )
    ).scalars().all()
    released = 0
    for uid in rows:
        if await release_discount_usage(session, uid, commit=False):
            released += 1
    if commit:
        await session.commit()
    return released


async def release_expired_unsubmitted_reservations(
    session: AsyncSession, cutoff: datetime
) -> int:
    """
    Releases abandoned RESERVED discount slots where no payment receipt was submitted
    before `cutoff` (for example abandoned card checkouts in BUY/RENEW/EXTRA).
    Never touches reservations where receipt_submitted is True!
    """
    rows = (
        await session.execute(
            select(DiscountUsage.id).where(
                DiscountUsage.status == "RESERVED",
                DiscountUsage.receipt_submitted.is_(False),
                DiscountUsage.created_at < cutoff,
            )
        )
    ).scalars().all()
    released = 0
    for uid in rows:
        if await release_discount_usage(session, uid, commit=False):
            released += 1
    await session.commit()
    return released


# ─────────────────────────────────────────────────────────────
# Admin Analytics & Management Helpers
# ─────────────────────────────────────────────────────────────

async def get_global_discount_stats(session: AsyncSession) -> dict[str, Any]:
    now = datetime.utcnow()
    total_codes = await session.scalar(select(func.count(Discount.code))) or 0
    active_codes = await session.scalar(
        select(func.count(Discount.code)).where(
            Discount.is_active.is_(True),
            ((Discount.starts_at.is_(None)) | (Discount.starts_at <= now)),
            ((Discount.expire_at.is_(None)) | (Discount.expire_at > now)),
            ((Discount.max_usage == 0) | (Discount.used_count < Discount.max_usage)),
        )
    ) or 0
    total_used = await session.scalar(
        select(func.count(DiscountUsage.id)).where(DiscountUsage.status == "USED")
    ) or 0
    total_reserved = await session.scalar(
        select(func.count(DiscountUsage.id)).where(DiscountUsage.status == "RESERVED")
    ) or 0
    total_discount_given = await session.scalar(
        select(func.coalesce(func.sum(DiscountUsage.discount_amount_toman), 0)).where(
            DiscountUsage.status == "USED"
        )
    ) or 0
    total_revenue = await session.scalar(
        select(func.coalesce(func.sum(DiscountUsage.final_amount_toman), 0)).where(
            DiscountUsage.status == "USED"
        )
    ) or 0

    return {
        "total_codes": int(total_codes),
        "active_codes": int(active_codes),
        "inactive_or_expired": max(0, int(total_codes) - int(active_codes)),
        "total_used": int(total_used),
        "total_reserved": int(total_reserved),
        "total_discount_given": int(total_discount_given),
        "total_revenue": int(total_revenue),
    }


async def get_discount_detailed_stats(session: AsyncSession, code: str) -> dict[str, Any]:
    norm_code = normalize_promo_code(code)
    used_count = await session.scalar(
        select(func.count(DiscountUsage.id)).where(
            DiscountUsage.discount_code == norm_code, DiscountUsage.status == "USED"
        )
    ) or 0
    reserved_count = await session.scalar(
        select(func.count(DiscountUsage.id)).where(
            DiscountUsage.discount_code == norm_code, DiscountUsage.status == "RESERVED"
        )
    ) or 0
    released_count = await session.scalar(
        select(func.count(DiscountUsage.id)).where(
            DiscountUsage.discount_code == norm_code, DiscountUsage.status == "RELEASED"
        )
    ) or 0
    total_any = used_count + reserved_count + released_count
    unique_users = await session.scalar(
        select(func.count(func.distinct(DiscountUsage.user_id))).where(
            DiscountUsage.discount_code == norm_code,
            DiscountUsage.status.in_(("USED", "RESERVED")),
        )
    ) or 0
    total_discount_given = await session.scalar(
        select(func.coalesce(func.sum(DiscountUsage.discount_amount_toman), 0)).where(
            DiscountUsage.discount_code == norm_code,
            DiscountUsage.status == "USED",
        )
    ) or 0
    total_revenue = await session.scalar(
        select(func.coalesce(func.sum(DiscountUsage.final_amount_toman), 0)).where(
            DiscountUsage.discount_code == norm_code,
            DiscountUsage.status == "USED",
        )
    ) or 0

    return {
        "used_count": int(used_count),
        "reserved_count": int(reserved_count),
        "released_count": int(released_count),
        "total_history": int(total_any),
        "unique_users": int(unique_users),
        "total_discount_given": int(total_discount_given),
        "total_revenue": int(total_revenue),
    }


def gen_ref_id(prefix: str) -> str:
    """Generates short unique reference IDs like REN-49201 or EXT-78312."""
    digits = "".join(random.choices("0123456789", k=6))
    return f"{prefix}-{digits}"
