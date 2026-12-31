from aiogram import F, Router, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import LabeledPrice, Message, PreCheckoutQuery, CallbackQuery, InlineKeyboardMarkup
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.models import Plan, UserBot
from core.models.billing import PaymentEvent, Payment
from core.models.enums import PlanCode, PaymentProvider
from financial_bot.filters import I18nTextFilter
from financial_bot.handlers.utils import to_local_time, notify
from financial_bot.keyboards.inline import  get_plans, offer_trial, confirmation_refund, refund_completed
from financial_bot.middlewares import LazyUser
from aiogram.utils.i18n import gettext as _

from services.billing.repositories import get_active_subscription, \
    store_event, process_event, apply_refund, get_trial_offer, grant_trial, get_sale_plans, \
    latest_refundable_payment, refund_eligibility, create_refund_request  # store_event, process_event
from services.billing.utils import parse_payload, make_payload, GrantResult, RefundGatewayError, CreateResult
from services.metrics import Metrics

billing_router = Router()

STARS = "XTR"
PAID_PLANS = (PlanCode.PRO,)


async def telegram_refund(bot: Bot, tg_id: int, charge_id: str) -> None:
    try:
        await bot.refund_star_payment(user_id=tg_id, telegram_payment_charge_id=charge_id)
    except TelegramAPIError as exc:
        raise RefundGatewayError(
            str(exc), already_refunded="CHARGE_ALREADY_REFUNDED" in str(exc)) from exc


@billing_router.message(I18nTextFilter("Subscription"))
async def show_plans(message: Message, session: AsyncSession, user: LazyUser) -> None:
    db_user = await user.get()
    if db_user is None:
        return

    plans = await get_sale_plans(session)
    refund = False
    sub = await get_active_subscription(session, db_user.id)
    if sub:
        header = (_("Active until {d:%d.%m.%Y}. Buying extends it.").format(
            d=to_local_time(sub.expires_at, db_user.timezone)))
        payment = await latest_refundable_payment(session, db_user.id)
        if payment and (await refund_eligibility(session, payment)).ok:
            refund = True
    else:
        header = _("You have no active subscription.")
        offer = await get_trial_offer(session, db_user.id)
        if offer is not None:
            text = _("Try AI features free for {days} days.").format(days=offer.duration_days)
            await message.answer(text, reply_markup=offer_trial(True))


    await message.answer(header, reply_markup=get_plans(plans, refund))


# 1. Выставить счёт
@billing_router.callback_query(F.data.startswith("buy:"))
async def send_invoice(callback: CallbackQuery, session: AsyncSession, user: LazyUser) -> None:
    await callback.answer()
    db_user = await user.get()
    if db_user is None or not callback.data or not isinstance(callback.message, Message):
        return

    try:
        code = PlanCode(callback.data.split(":", 1)[1])
    except ValueError:
        return
    plan = await session.scalar(select(Plan).where(
        Plan.code == code, Plan.is_active.is_(True), Plan.currency == STARS))
    if plan is None or code not in PAID_PLANS or plan.price_amount <= 0:
        await callback.message.answer(_("This plan is not available."))
        return

    await callback.message.answer_invoice(
        title=plan.name,
        description=_("Subscription for {days} days").format(days=plan.duration_days),
        payload=make_payload(plan.code.value, db_user.id),
        provider_token="",
        currency=STARS,
        prices=[LabeledPrice(label=plan.name, amount=int(plan.price_amount))],
    )


@billing_router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery, session: AsyncSession, user: LazyUser) -> None:
    """Нужно ответить за ~10 секунд. Никаких тяжёлых операций."""
    error: str | None = None
    try:
        plan_code, payload_user_id = parse_payload(query.invoice_payload)
        db_user = await user.get()
        plan = await session.scalar(select(Plan).where(
            Plan.code == PlanCode(plan_code), Plan.is_active.is_(True)))

        if db_user is None or db_user.id != payload_user_id:
            error = _("This invoice belongs to another account.")
        elif plan is None:
            error = _("This plan is no longer available.")
        elif query.currency != STARS or query.total_amount != int(plan.price_amount):
            error = _("The price has changed. Please request a new invoice.")
    except (ValueError, TypeError):
        error = _("Invalid order.")

    if error:
        logger.warning("pre_checkout rejected user={u}: {e}", u=query.from_user.id, e=error)
    await query.answer(ok=error is None, error_message=error)



@billing_router.message(F.successful_payment)
async def on_paid(
    message: Message,
    session: AsyncSession,
    session_maker: async_sessionmaker,
    user: LazyUser,
    metrics: Metrics
) -> None:
    sp = message.successful_payment
    if sp is None:
        return
    charge_id = sp.telegram_payment_charge_id

    try:
        await store_event(
            session_maker, PaymentProvider.TELEGRAM_STARS, charge_id, sp.model_dump(mode="json"))
        await metrics.incr("payment", outcome="stored")
    except Exception:  # noqa: PIE786 - последняя надежда: хотя бы залогировать идентификаторы
        logger.critical("PAID BUT NOT STORED charge={c} user_tg={u} payload={p}",
                        c=charge_id, u=message.from_user.id if message.from_user else None,
                        p=sp.invoice_payload)
        await metrics.incr("payment", outcome="store_failed") # new Metrics
        await message.answer(_("Payment received. If access does not appear, contact support."))
        return

    try:
        event = await session.scalar(
            select(PaymentEvent)
            .where(PaymentEvent.provider == PaymentProvider.TELEGRAM_STARS,
                   PaymentEvent.external_id == charge_id)
            .with_for_update()
        )
        if event is None or event.processed_at is not None:
            return
        await process_event(session, event)
        await session.commit()
    except Exception:  # noqa: PIE786 - событие сохранено, доберёт сверка
        await session.rollback()
        await metrics.incr("payment", outcome="stored_not_applied")
        logger.exception("Payment stored, not applied yet: charge={c}", c=charge_id)
        await message.answer(_("Payment received. Activation may take a few minutes."))
        return

    await metrics.incr("payment", outcome="applied")
    await message.answer(_("✅ Subscription activated. Thank you!"))


@billing_router.message(Command("paysupport"))
async def pay_support(message: Message) -> None:

    await message.answer(_("Payment issues: write to @your_support. Please include the date of payment."))


@billing_router.callback_query(F.data.startswith("refund_ok:"))
async def approve_refund(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    if callback.from_user.id != admin_id:
        await callback.answer()
        return
    payment = await session.get(Payment, int(callback.data.split(":")[1]))
    if not await apply_refund(session, payment.provider, payment.external_payment_id):
        await callback.answer("Already refunded", show_alert=True)
        return
    # сначала БД (без коммита), потом Telegram: при сбое Telegram откатываем
    tg_id = await session.scalar(select(UserBot.tg_id).where(UserBot.id == payment.user_id))
    try:
        await callback.bot.refund_star_payment(user_id=tg_id, telegram_payment_charge_id=payment.external_payment_id)
    except TelegramAPIError:
        await session.rollback()
        await callback.answer("Telegram refund failed", show_alert=True)
        return
    await session.commit()
    await callback.message.edit_text("✅ Refunded")


@billing_router.callback_query(F.data == "trial:start")
async def start_trial(callback: CallbackQuery, session: AsyncSession, user: LazyUser, metrics: Metrics) -> None:
    await callback.answer()
    db_user = await user.get()
    if db_user is None or not isinstance(callback.message, Message):
        return
    result = await grant_trial(session, db_user.id)
    await session.commit()
    await metrics.incr("trial", result=result.value) # new Metrics
    text = {
        GrantResult.GRANTED: _("✅ Trial activated. Please repeat your request."),
        GrantResult.ALREADY_USED: _("The trial period was already used."),
        GrantResult.HAS_ACTIVE: _("You already have an active subscription."),
        GrantResult.PLAN_MISSING: _("The trial is temporarily unavailable."),
    }[result]
    await callback.message.edit_text(text) # заодно убирает кнопку: двойной клик невозможен


@billing_router.callback_query(F.data == "plans:show")
async def not_trial(callback: CallbackQuery, session: AsyncSession) -> None:

    await callback.answer()
    if not isinstance(callback.message, Message):
        return

    plans = await get_sale_plans(session)

    await  callback.message.answer("Choose a plan:", reply_markup=get_plans(plans, False))


@billing_router.callback_query(F.data == "refund:ask")
async def refund_ask(callback: CallbackQuery, session: AsyncSession, user: LazyUser) -> None:
    await callback.answer()
    db_user = await user.get()
    if db_user is None or not isinstance(callback.message, Message):
        return
    payment = await latest_refundable_payment(session, db_user.id)
    if payment is None:
        await callback.message.edit_text(_("No payment can be refunded."))
        return
    elig = await refund_eligibility(session, payment)
    if not elig.ok:
        reasons = {
            "window_expired": _("The refund period has expired."),
            "too_much_used": _("Too much of the plan has been used for an automatic refund."),
        }
        await callback.message.edit_text(
            reasons.get(elig.reason, _("This payment cannot be refunded. Use /paysupport.")))
        return
    payment_id = payment.id
    await callback.message.edit_text(
        _("Request a refund of {a} ⭐? The subscription will be closed after approval.")
        .format(a=int(payment.amount)), reply_markup=confirmation_refund(payment_id))



@billing_router.callback_query(F.data.startswith("refund:send:"))
async def refund_send(callback: CallbackQuery, session: AsyncSession, user: LazyUser,
                      admin_id: int) -> None:
    await callback.answer()
    db_user = await user.get()
    if db_user is None or not isinstance(callback.message, Message) or not callback.data:
        return
    try:
        payment_id = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        return

    out = await create_refund_request(session, db_user.id, payment_id)
    await session.commit()

    texts = {
        CreateResult.CREATED: _("✅ Request sent. We will answer soon."),
        CreateResult.ALREADY_REQUESTED: _("A request for this payment already exists."),
        CreateResult.NOT_ELIGIBLE: _("This payment cannot be refunded automatically."),
        CreateResult.PAYMENT_NOT_FOUND: _("Payment not found."),
    }
    await callback.message.edit_text(texts[out.result])

    if out.result == CreateResult.CREATED and out.request is not None:
        request_id = out.request.id

        await notify(callback.bot, admin_id,
                     f"💸 Refund request #{out.request.id} from user #{db_user.id}",
                     refund_completed(request_id))


@billing_router.message(F.refunded_payment)
async def on_refunded_payment(message: Message) -> None:
    # Telegram service message regarding a refund: no response required
    return