import calendar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.i18n import get_i18n
from aiogram.utils.i18n import gettext as _
from aiogram.utils.i18n import gettext as global_gettext
from loguru import logger

from core.models.enums import RefundStatus
from financial_bot.general_utils import format_amount
from financial_bot.schemas import Plan
from services.admin.utils import RefundView


REFUND_FILTERS: dict[str, tuple[RefundStatus, ...]] = {
    "open": (RefundStatus.PENDING, RefundStatus.PROCESSING),
    "rejected": (RefundStatus.REJECTED,),
    "approved": (RefundStatus.APPROVED,),
    "all": tuple(RefundStatus),
}


def check_value_budget(amount: str) -> Decimal | str:
    try:
        val = Decimal(amount.replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        return "invalid_format"

    if val > 0:
        return val

    else:
        return "too_small"


def comparison(budget: Decimal, second_value: str) -> Decimal | str:
    try:
        val = Decimal(second_value.replace(",", ".").strip())
    except (InvalidOperation, ValueError):
        return "invalid_format"

    if budget is None or budget == 0:
        return "no_budget"

    if val > budget:
        return "too_big"

    if val <= 0:
        return "too_small"

    return val


def transform(budget: Decimal, second_value: str) -> int | str:
    limit_expense = comparison(budget, second_value)

    if isinstance(limit_expense, str):
        return limit_expense

    return round(limit_expense / budget * 100)


def get_error_text(error_code: str) -> str:
    errors = {
        "invalid_format": _("Please enter a valid number."),
        "no_budget": _(
            "You don't have a monthly planned budget set! "
            "Set a basic monthly planned budget first."
        ),
        "too_big": _("This amount exceeds your planned budget."),
        "too_small": _("The amount must be greater than zero."),
    }
    return errors.get(error_code, _("An unexpected error occurred."))


def fmt_limit_expense(expense: Decimal, plan: Plan):
    if plan.monthly_budget is None or plan.budget_remind_percent is None:
        return Decimal("0"), 0

    monthly_budget = Decimal(str(plan.monthly_budget))
    remind_percent = Decimal(str(plan.budget_remind_percent))
    hundred = Decimal("100")

    limit_expense = monthly_budget / hundred * remind_percent
    balance_limit = limit_expense - expense
    diff_limit = limit_expense - balance_limit
    balance_limit_persent = round(float(diff_limit / limit_expense * hundred))

    return limit_expense, balance_limit_persent


def formatters(
    data: list,
    period_name: str,
    period_key: str,
    plan: Plan | None = None,
    translator=None,
) -> str:

    _ = translator or global_gettext

    if not data:
        report_text = _("There is no data for {period} 🤷‍♂️").format(
            period=period_name
        )
    else:
        income_total = Decimal(0)
        expense_total = Decimal(0)
        income_details = ""
        expense_details = ""

        for row in data:
            formated_amount = f"{row.total:,.2f}".replace(",", " ")

            if row.type == "income":
                translated_category = _(row.category.capitalize())
                income_total += row.total
                income_details += _("  • {category}: {formated_amount}\n").format(
                    category=translated_category, formated_amount=formated_amount
                )
            else:
                translated_category = _(row.category.capitalize())
                expense_total += row.total
                expense_details += "  • {category}: {formated_amount}\n".format(
                    category=translated_category, formated_amount=formated_amount
                )

        total_inc_str = f"{income_total:,.2f}".replace(",", " ")
        total_exp_str = f"{expense_total:,.2f}".replace(",", " ")

        report_text = _(
            "<b>Report for {period}:</b>\n\n"
            "💰 <b>Incomes: {total_inc_str}</b>\n{income_details}"
            "\n"
            "💸 <b>Expense: {total_exp_str}</b>\n{expense_details}"
        ).format(
            period=period_name,
            total_inc_str=total_inc_str,
            total_exp_str=total_exp_str,
            income_details=income_details,
            expense_details=expense_details,
        )

        if period_key == "month" and plan:

            def fmt(val):
                return f"{val:,.2f}".replace(",", " ")

            planning_lines = []

            if plan.monthly_budget:
                planning_lines.append(
                    str(_("  • Planned budget: {budget}")).format(
                        budget=fmt(plan.monthly_budget)
                    )
                )
            if plan.budget_remind_percent:
                lim_expense, balance = fmt_limit_expense(expense_total, plan)
                planning_lines.append(
                    str(_("  • Limit expense: {limit}")).format(limit=fmt(lim_expense))
                )
                planning_lines.append(
                    str(_("  • Limit spent: {balance}%")).format(balance=balance)
                )
            if plan.savings_goal:
                planning_lines.append(
                    str(_("  • Savings goal: {saving_goal}")).format(
                        saving_goal=fmt(plan.savings_goal)
                    )
                )

            if planning_lines:
                report_text += str(_("\n\n🎯 <b>Planning:</b>\n")) + "\n".join(
                    planning_lines
                )

    return report_text


def format_multi_report(reports_data: list[dict]) -> str:

    parts = []
    for el in reports_data:
        part = formatters(
            el["data"], el["period_name"], period_key=el.get("period_key", "week")
        )
        parts.append(part)

    return "\n\n" + "───────────────────\n".join(parts)


def get_arbitrary_period(start_date, end_date):

    if end_date < start_date:
        start_date, end_date = end_date, start_date

    final_start = start_date.replace(hour=0, minute=0, second=0)
    final_end = end_date.replace(hour=23, minute=59, second=59)

    return final_start, final_end


def get_week_boundaries(name_week: str | None = None):
    now = datetime.now(timezone.utc)
    if name_week is None:
        target_date = now
    else:
        target_date = now - timedelta(days=7)

    start_of_week = target_date - timedelta(days=target_date.weekday())
    start_of_week = start_of_week.replace(hour=0, minute=0, second=0, microsecond=0)

    end_of_week = start_of_week + timedelta(days=6, hours=23, minutes=59, seconds=59)

    return start_of_week, end_of_week


def get_month_boundaries():

    now = datetime.now(timezone.utc)

    start_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    _, last_day = calendar.monthrange(now.year, now.month)

    end_month = now.replace(
        day=last_day, hour=23, minute=59, second=59, microsecond=999999
    )
    current_month = now.month
    return start_month, end_month, current_month


def get_month_name(number: int, translator=None) -> str:
    _ = translator or global_gettext

    month_names = [
        "",
        _("January"),
        _("February"),
        _("March"),
        _("April"),
        _("May"),
        _("June"),
        _("July"),
        _("August"),
        _("September"),
        _("October"),
        _("November"),
        _("December"),
    ]

    return month_names[number]


def _safe_gettext(text: str) -> str:
    try:
        return get_i18n().gettext(text)
    except LookupError:
        return text


CATEGORY_EMOJI = {
    "food": "🍔",
    "transport": "🚗",
    "health": "💊",
    "entertainment": "🎉",
    "home": "🏠",
    "other": "📦",
}


def get_category_display(category: str, _) -> str:
    emoji = CATEGORY_EMOJI.get(category, "📦")
    return f"{emoji} {_(category.capitalize())}"


def _load_zone(tz_value: str) -> ZoneInfo | None:

    try:
        return ZoneInfo(tz_value)
    except (ZoneInfoNotFoundError, ValueError, OSError):

        return None


def to_local_time(dt_utc: datetime, user_timezone: str = "UTC") -> datetime:

    tz = _load_zone(user_timezone)
    return dt_utc.astimezone(tz) if tz else dt_utc


def format_transaction_card(
    tx: dict, _, currency: str, user_timezone: str = "UTC"
) -> str:
    sign = "+" if tx["type"] == "income" else "-"
    created_at = datetime.fromisoformat(tx["created_at"])
    local_time = to_local_time(created_at, user_timezone)
    category_display = get_category_display(tx["category"], _)

    lines = [
        f"<b>{category_display}</b>",
        f"{sign}{format_amount(tx['amount'], currency)}",
        f"🕐 {local_time:%H:%M}",
    ]

    if tx.get("description"):
        lines.append(f"📝 {tx['description']}")

    if tx.get("items"):
        items_text = ", ".join(item["name"] for item in tx["items"])
        lines.append(f"🛒 {items_text}")

    return "\n".join(lines)


def is_valid_timezone(tz_value: str) -> bool:

    return _load_zone(tz_value) is not None


def format_refund(v: RefundView) -> str:
    r, p, u = v.request, v.payment, v.user
    return "\n".join([
        f"<b>Refund #{r.id}</b>  status=<b>{r.status.value}</b>",
        f"User: #{u.id} tg=<code>{u.tg_id}</code>",
        f"Payment: {p.amount} {escape(p.currency)} on {p.created_at:%Y-%m-%d %H:%M} UTC",
        f"Charge: <code>{escape(p.external_payment_id)}</code>",
        f"Policy now: {'✅' if v.eligibility.ok else '⚠️'} {v.eligibility.reason}",
        f"Policy at request: {r.eligibility_reason}",
        f"Comment: {escape(r.user_comment or '-')}",
        f"Note: {escape(r.decision_note or '-')}",
    ])




async def notify(bot: Bot, chat_id: int, text: str, reply_markup=None) -> None:
    try:
        await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except TelegramAPIError as exc:
        logger.warning("Notify {c} failed: {e}", c=chat_id, e=exc)


