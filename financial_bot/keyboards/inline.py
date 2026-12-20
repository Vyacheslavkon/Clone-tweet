from typing import Callable

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.i18n import gettext as _
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import UserBot
from financial_bot.filters import DeleteTransactionCallback
from financial_bot.general_utils import (
    POPULAR_TIMEZONES,
    SUPPORTED_CURRENCIES,
    SUPPORTED_LANGUAGES,
)

from core.models.billing import Plan
from services.billing.utils import AccessDecision


def cancel() -> InlineKeyboardBuilder:
    builder = InlineKeyboardBuilder()
    builder.button(text=_("Cancel"), callback_data="cancel")
    return builder


def get_back_kb() -> InlineKeyboardBuilder:
    builder = InlineKeyboardBuilder()
    builder.button(text=_("Back"), callback_data="back")
    return builder


def get_type() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.add(InlineKeyboardButton(text=_("Income"), callback_data="type_income"))
    builder.add(InlineKeyboardButton(text=_("Expense"), callback_data="type_expense"))
    builder.adjust(2)

    back_builder = get_back_kb()
    cancel_builder = cancel()

    builder.attach(back_builder)
    builder.attach(cancel_builder)
    return builder.as_markup()


def get_category(type_transaction: str) -> InlineKeyboardMarkup:

    if type_transaction == "income":
        categories = {
            "salary": _("Salary"),
            "bonus": _("Bonus"),
            "gift": _("Gift"),
            "deal": _("Deal"),
            "other": _("Other"),
        }
    else:
        categories = {
            "food": _("Food"),
            "home": _("Home"),
            "entertainment": _("Entertainment"),
            "transport": _("Transport"),
            "health": _("Health"),
            "other": _("Other"),
        }

    builder = InlineKeyboardBuilder()

    for slug, label in categories.items():
        builder.add(InlineKeyboardButton(text=label, callback_data=f"cat_{slug}"))

    builder.adjust(2)
    builder.attach(get_back_kb())
    builder.attach(cancel())

    return builder.as_markup()


def get_description() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.add(
        InlineKeyboardButton(
            text=_("Skip description"), callback_data="skip_description"
        )
    )
    builder.adjust(2)

    back_builder = get_back_kb()
    cancel_builder = cancel()

    builder.attach(back_builder)
    builder.attach(cancel_builder)
    return builder.as_markup()


def period_report() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    builder.add(InlineKeyboardButton(text=_("day"), callback_data="day"))

    builder.add(InlineKeyboardButton(text=_("week"), callback_data="week"))

    builder.add(InlineKeyboardButton(text=_("month"), callback_data="month"))

    builder.adjust(1)
    cancel_builder = cancel()
    builder.attach(cancel_builder)

    return builder.as_markup()


def report_history() -> InlineKeyboardMarkup:

    builder = InlineKeyboardBuilder()

    builder.add(
        InlineKeyboardButton(text=_("last two weeks"), callback_data="two_week")
    )

    builder.add(
        InlineKeyboardButton(text=_("arbitrary period"), callback_data="period")
    )

    builder.adjust(2)
    cancel_builder = cancel()
    builder.attach(cancel_builder)

    return builder.as_markup()


def get_delete_keyboard(batch_id: str, button_text: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(
        text=button_text, callback_data=DeleteTransactionCallback(batch_id=batch_id)
    )
    return builder.as_markup()


def get_detailed_report(days: int, _: Callable[[str], str]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    builder.add(
        InlineKeyboardButton(
            text=_("🔎 Detailed report"), callback_data=f"show_detailed_report:{days}"
        )
    )
    return builder.as_markup()


def get_transaction_carousel_keyboard(
    transactions: list[dict], current_index: int, _
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    nav_row = []
    if current_index > 0:
        nav_row.append(
            InlineKeyboardButton(text="◀️", callback_data=f"tx_nav:{current_index - 1}")
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"{current_index + 1}/{len(transactions)}", callback_data="tx_nav:noop"
        )
    )
    if current_index < len(transactions) - 1:
        nav_row.append(
            InlineKeyboardButton(text="▶️", callback_data=f"tx_nav:{current_index + 1}")
        )
    builder.row(*nav_row)

    builder.row(
        InlineKeyboardButton(
            text=_("❌ Delete this transaction"),
            callback_data=f"tx_delete:{transactions[current_index]["id"]}:{current_index}",
        )
    )
    builder.row(InlineKeyboardButton(text=_("Close"), callback_data="tx_close"))

    return builder.as_markup()


def get_timezone_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for tz_value, tz_label in POPULAR_TIMEZONES:
        builder.row(
            InlineKeyboardButton(text=tz_label, callback_data=f"set_tz:{tz_value}")
        )

    builder.row(
        InlineKeyboardButton(
            text=_("✏️ Enter manually"), callback_data="set_tz_manual"
        )  # new
    )

    return builder.as_markup()


def get_language_keyboard() -> InlineKeyboardMarkup:

    builder = InlineKeyboardBuilder()

    for code, label in SUPPORTED_LANGUAGES:
        builder.row(InlineKeyboardButton(text=label, callback_data=f"set_lang:{code}"))

    return builder.as_markup()


def get_currency_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for code, label in SUPPORTED_CURRENCIES:
        builder.row(InlineKeyboardButton(text=label, callback_data=f"set_cur:{code}"))
    return builder.as_markup()


def plans_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    builder.add(InlineKeyboardButton(text=_("buy"), callback_data="buy"))

    builder.add(InlineKeyboardButton(text=_("choose"), callback_data="choose"))

    builder.adjust(1)
    cancel_builder = cancel()
    builder.attach(cancel_builder)

    return builder.as_markup()


def renew_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    builder.add(InlineKeyboardButton(text=_("buy"), callback_data="buy"))

    builder.add(InlineKeyboardButton(text=_("extend"), callback_data="extend"))

    builder.add(InlineKeyboardButton(text=_("cancel subscription"), callback_data="stop_sub"))

    builder.adjust(1)
    cancel_builder = cancel()
    builder.attach(cancel_builder)

    return builder.as_markup()


def get_plans(plans: list[Plan])-> InlineKeyboardMarkup :
    builder = InlineKeyboardBuilder()
    for p in plans:
        builder.button(
            text=f"{p.name} · {int(p.price_amount)} ⭐ · {p.duration_days} d",
            callback_data=f"buy:{p.code.value}",
        )
    builder.adjust(1)

    return builder.as_markup()


def offer_trial(label: bool) -> InlineKeyboardMarkup:

    builder = InlineKeyboardBuilder()
    if label:
        builder.button(text=_("🎁 Start free trial"), callback_data="trial:start")
    else:
        builder.button(text=_("⭐ Subscription"), callback_data="plans:show")

    builder.adjust(1)

    return builder.as_markup()


def card_kb(user: UserBot) -> InlineKeyboardMarkup:

    builder = InlineKeyboardBuilder()
    if user.is_blocked:
        builder.button(text="✅ Unblock", callback_data=f"adm:unblock:{user.id}")
    else:
        builder.button(text="🚫 Block", callback_data=f"adm:block:{user.id}")
    builder.button(text="🔄 Refresh", callback_data=f"adm:card:{user.id}")
    builder.adjust(2)
    return builder.as_markup()


def return_user_for_admin(users: list[UserBot]) -> InlineKeyboardMarkup:

    builder = InlineKeyboardBuilder()
    for u in users:
        builder.button(text=f"#{u.id} tg={u.tg_id}", callback_data=f"adm:card:{u.id}")
    builder.adjust(1)

    return builder.as_markup()


def block_user(uid: int) -> InlineKeyboardMarkup:

    builder = InlineKeyboardBuilder()
    builder.button(text="Yes, block", callback_data=f"adm:blockok:{uid}")
    builder.button(text="Cancel", callback_data=f"adm:card:{uid}")

    return builder.as_markup()