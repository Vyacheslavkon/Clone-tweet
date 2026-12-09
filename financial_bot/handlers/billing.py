from decimal import Decimal

from aiogram import F, Router
from aiogram.types import LabeledPrice, Message, PreCheckoutQuery, CallbackQuery
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import Plan
from core.models.enums import PlanCode, PaymentProvider
from financial_bot.filters import I18nTextFilter
from financial_bot.handlers.utils import to_local_time
from financial_bot.keyboards.inline import plans_keyboard, renew_keyboard
from financial_bot.middlewares import LazyUser
from aiogram.utils.i18n import gettext as _

from services.billing.repositories import apply_payment, get_active_subscription #store_event, process_event
from services.billing.utils import parse_payload

billing_router = Router()

# 1. Выставить счёт
@billing_router.callback_query(F.data.startswith("buy:"))
async def send_invoice(callback: CallbackQuery, session: AsyncSession, user: LazyUser):
    plan = await session.scalar(select(Plan).where(
        Plan.code == PlanCode(callback.data.split(":", 1)[1]), Plan.is_active.is_(True)))
    user_r = await user.get()
    if plan is None or user is None:
        await callback.answer(_("Plan not available."), show_alert=True)
        return

    await callback.answer()
    await callback.bot.send_invoice(
        chat_id=callback.from_user.id,
        title=plan.name,
        description=_("Subscription for {days} days").format(days=plan.duration_days),
        payload=f"plan:{plan.code.value}:user:{user_r.id}",
        provider_token="",                      # для Stars пусто
        currency="XTR",
        prices=[LabeledPrice(label=plan.name, amount=int(plan.price_amount))],
    )


# 2. Предпроверка: на ответ ровно ~10 секунд
@billing_router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery, session: AsyncSession, user: LazyUser):
    try:
        _, plan_code, _, user_id = query.invoice_payload.split(":")
        plan = await session.scalar(select(Plan).where(
            Plan.code == PlanCode(plan_code), Plan.is_active.is_(True)))
        user_r = await user.get()
        valid = (
            plan is not None and user is not None and user_r.id == int(user_id)
            and query.currency == "XTR" and query.total_amount == int(plan.price_amount)
        )
    except (ValueError, TypeError):
        valid = False
    await query.answer(ok=valid, error_message=None if valid else "Order is no longer valid")


# 3. Деньги списаны
# @billing_router.message(F.successful_payment)
# async def on_paid(message: Message, session: AsyncSession, user: LazyUser):
#     sp = message.successful_payment
#     #n, plan_code, m, user_id = sp.invoice_payload.split(":")
#     plan_code, user_id = parse_payload(sp.invoice_payload)
#     plan = await session.scalar(select(Plan).where(Plan.code == PlanCode(plan_code)))
#     user_r = await user.get()
#     if plan is None or user is None or user_r.id != int(user_id):
#         logger.critical("Paid, but cannot apply: charge={c} payload={p}",
#                         c=sp.telegram_payment_charge_id, p=sp.invoice_payload)
#         return
#
#     applied = await apply_payment(
#         session, provider=PaymentProvider.TELEGRAM_STARS,
#         external_id=sp.telegram_payment_charge_id,
#         user_id=user_r.id, plan=plan,
#         amount=Decimal(sp.total_amount), currency=sp.currency,
#         raw=sp.model_dump(mode="json"),
#     )
#     await session.commit()
#     if applied:
#         await message.answer(_("✅ Subscription activated. Thank you!"))


@billing_router.message(I18nTextFilter("My subscription"))
async def my_subscription(message: Message, session: AsyncSession, user: LazyUser):
    db_user = await user.get()
    sub = await get_active_subscription(session, db_user.id)
    if sub is None:
        await message.answer(_("No active subscription."), reply_markup=plans_keyboard())
        return
    ends = to_local_time(sub.expires_at, db_user.timezone)
    await message.answer(
        _("Plan: {p}\nActive until: {d:%d.%m.%Y}").format(p=sub.plan.name, d=ends),
        reply_markup=renew_keyboard(),
    )


# @billing_router.message(F.successful_payment)
# async def on_paid(message: Message, session: AsyncSession, user: LazyUser):
#     sp = message.successful_payment
#
#     await store_event(session_maker, PaymentProvider.TELEGRAM_STARS,
#                       sp.telegram_payment_charge_id, sp.model_dump(mode="json"))
#     try:
#         event = await session.scalar(select(PaymentEvent).where(
#             PaymentEvent.external_id == sp.telegram_payment_charge_id))
#         await process_event(session, event)
#         await session.commit()
#         await message.answer(_("✅ Subscription activated. Thank you!"))
#     except Exception:  # noqa: PIE786 - событие уже сохранено, доберёт сверка
#         await session.rollback()
#         logger.exception("Payment saved but not applied: {c}", c=sp.telegram_payment_charge_id)
#         await message.answer(_("Payment received, activation takes a few minutes."))