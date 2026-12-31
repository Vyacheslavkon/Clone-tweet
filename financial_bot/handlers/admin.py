from functools import partial
from html import escape

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message
from loguru import logger
from redis import Redis
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.models.billing import PaymentEvent
from financial_bot.filters import IsAdmin
from financial_bot.general_utils import REOPEN_REASONS
from financial_bot.handlers.billing import telegram_refund
from financial_bot.handlers.utils import format_refund, notify, REFUND_FILTERS
from financial_bot.keyboards.inline import (card_kb, return_user_for_admin,
                                            block_user, admin_rf_kb,
                                            get_list_open_refund, get_conf_ref_by_admin,
                                            get_stuck_events, get_retry_event, get_reason_reopen)
from financial_bot.tasks.ai import celery_app
from services.admin.repositories import get_user_card, find_users, set_user_blocked, get_refund_view, list_open_refunds, \
    list_stuck_events, retry_event, list_refunds
from services.admin.utils import format_card, RetryResult
from services.analysis_cache import FinancialCacheService
from services.billing.repositories import log_admin_action, approve_refund, reject_refund, reopen_refund
from services.billing.utils import DecisionResult
from services.health import collect_health, format_health
from services.metrics import Metrics
from services.utils_pipelines import get_translator

admin_router = Router(name="admin")
admin_router.message.filter(IsAdmin(), F.chat.type == "private")
admin_router.callback_query.filter(IsAdmin())


async def _render(session: AsyncSession, user_id: int, admin_tg_id: int):
    card = await get_user_card(session, user_id)
    if card is None:
        return None
    await log_admin_action(session, admin_tg_id, "user_view", card.user)
    await session.commit()
    return format_card(card), card_kb(card.user)


def _uid(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":")[2])
    except (IndexError, ValueError):
        return None



async def _show_refund(callback: CallbackQuery, session: AsyncSession, rid: int) -> None:
    view = await get_refund_view(session, rid)
    if view is None or not isinstance(callback.message, Message):
        await callback.answer("Not found", show_alert=True)
        return
    try:
        await callback.message.edit_text(format_refund(view), reply_markup=admin_rf_kb(view.request))
    except TelegramBadRequest:           # "message is not modified"
        pass
    await callback.answer()


def _arg(callback: CallbackQuery) -> int | None:
    try:
        return int((callback.data or "").split(":")[2])
    except (IndexError, ValueError):
        return None


@admin_router.message(Command("user"))
async def cmd_user(message: Message, command: CommandObject, session: AsyncSession, admin_id: int):
    users = await find_users(session, command.args or "")
    if not users:
        await message.answer("Not found. Use /user tg_id, #id or @username")
        return
    if len(users) > 1:

        await message.answer("Several matches:", reply_markup=return_user_for_admin(users))
        return
    view = await _render(session, users[0].id, admin_id)
    if view:
        await message.answer(view[0], reply_markup=view[1])


@admin_router.callback_query(F.data.startswith("adm:card:"))
async def cb_card(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    uid = _uid(callback)
    view = await _render(session, uid, admin_id) if uid else None
    if view is None or not isinstance(callback.message, Message):
        await callback.answer("Not found", show_alert=True)
        return
    try:
        await callback.message.edit_text(view[0], reply_markup=view[1])
    except TelegramBadRequest:
        pass
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:block:"))
async def cb_block_ask(callback: CallbackQuery):
    uid = _uid(callback)
    if uid is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    await callback.message.edit_text(f"Block user #{uid}? All their updates will be ignored.",
                                     reply_markup=block_user(uid))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:blockok:"))
async def cb_block_do(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    uid = _uid(callback)
    if uid is None:
        await callback.answer()
        return
    changed = await set_user_blocked(session, admin_id, uid, True, "manual")
    await session.commit()
    await callback.answer("Blocked" if changed else "Already blocked")
    view = await _render(session, uid, admin_id)
    if view and isinstance(callback.message, Message):
        await callback.message.edit_text(view[0], reply_markup=view[1])



@admin_router.callback_query(F.data.startswith("adm:unblock:"))
async def cb_unblock(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    uid = _uid(callback)
    if uid is None:
        await callback.answer()
        return
    changed = await set_user_blocked(session, admin_id, uid, False)
    await session.commit()
    await callback.answer("Unblocked" if changed else "Not blocked")
    view = await _render(session, uid, admin_id)
    if view and isinstance(callback.message, Message):
        await callback.message.edit_text(view[0], reply_markup=view[1])



@admin_router.message(Command("refunds"))
async def cmd_refunds(message: Message, command: CommandObject, session: AsyncSession):
    key = (command.args or "open").strip().lower()
    statuses = REFUND_FILTERS.get(key)
    if statuses is None:
        await message.answer("Usage: /refunds open|rejected|approved|all")
        return
    # Closed requests are of interest in reverse order: the most recent ones first.
    items = await list_refunds(session, statuses, newest_first=key != "open")
    if not items:
        await message.answer(f"No refund requests ({key}).")
        return

    await message.answer(f"Refund requests ({key}):", reply_markup=get_list_open_refund(items))


# ?
@admin_router.callback_query(F.data == "adm:rflist")
async def cb_rf_list(callback: CallbackQuery, session: AsyncSession):
    items = await list_open_refunds(session)
    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    await callback.message.edit_text("Open refund requests:" if items else "No open refund requests.",
                                     reply_markup=get_list_open_refund(items))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:rf:"))
async def cb_rf(callback: CallbackQuery, session: AsyncSession):
    rid = _arg(callback)
    if rid is None:
        await callback.answer()
        return
    await _show_refund(callback, session, rid)


@admin_router.callback_query(F.data.startswith("adm:rfok:"))          # подтверждение
async def cb_rf_confirm(callback: CallbackQuery):
    rid = _arg(callback)
    if rid is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    await callback.message.edit_text(
        f"Refund request #{rid}? Money is returned immediately and cannot be undone.",
        reply_markup=get_conf_ref_by_admin(rid))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:rfgo:"))
async def cb_rf_go(callback: CallbackQuery, session: AsyncSession, admin_id: int, metrics: Metrics):
    rid = _arg(callback)
    if rid is None or callback.bot is None:
        await callback.answer()
        return
    try:
        result = await approve_refund(
            session, admin_id, rid, partial(telegram_refund, callback.bot))
        await metrics.incr("refund", action="approve", result=result.value) # new Metrics
    except SQLAlchemyError:
        await session.rollback()

        await metrics.incr("refund", result="db_error") # new Metrics
        logger.exception("Refund {id}: money may be returned but DB not finalized", id=rid)
        await callback.answer("Not recorded. Press again in 2 minutes.", show_alert=True)
        return

    labels = {
        DecisionResult.DONE: "Refunded",
        DecisionResult.NOT_FOUND: "Not found",
        DecisionResult.WRONG_STATE: "Already decided",
        DecisionResult.BUSY: "Another approval is in progress",
        DecisionResult.GATEWAY_FAILED: "Telegram refused, see note",
    }
    await callback.answer(labels[result], show_alert=result != DecisionResult.DONE)

    if result == DecisionResult.DONE:
        view = await get_refund_view(session, rid)
        if view:
            tr = get_translator(view.user.language_code)  # ?
            await notify(callback.bot, view.user.tg_id,
                         tr("✅ Your refund was approved. The subscription is closed."))
    await _show_refund(callback, session, rid)


@admin_router.callback_query(F.data.startswith("adm:rfno:"))
async def cb_rf_reject(callback: CallbackQuery, session: AsyncSession, admin_id: int, metrics: Metrics):
    rid = _arg(callback)
    if rid is None or callback.bot is None:
        await callback.answer()
        return
    result = await reject_refund(session, admin_id, rid, "rejected by admin")
    await metrics.incr("refund", action="reject", result=result.value) # new Metrics
    await callback.answer("Rejected" if result == DecisionResult.DONE else "Already decided")
    if result == DecisionResult.DONE:
        view = await get_refund_view(session, rid)
        if view:
            tr = get_translator(view.user.language_code) # ?
            await notify(callback.bot, view.user.tg_id,
                         tr("Your refund request was declined. Use /paysupport for questions."))
    await _show_refund(callback, session, rid)


@admin_router.callback_query(F.data.startswith("adm:rfre:"))
async def cb_rf_reopen_ask(callback: CallbackQuery):
    rid = _arg(callback)
    if rid is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    await callback.message.edit_text(
        f"Reopen refund request #{rid}? Choose a reason "
        f"(or use /reopenrefund {rid} your text):", reply_markup=get_reason_reopen(rid))
    await callback.answer()



@admin_router.callback_query(F.data.startswith("adm:rfrego:"))
async def cb_rf_reopen_do(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    parts = (callback.data or "").split(":")
    try:
        rid, reason = int(parts[2]), REOPEN_REASONS[parts[3]]
    except (IndexError, ValueError, KeyError):
        await callback.answer()
        return
    result = await reopen_refund(session, admin_id, rid, reason)
    await callback.answer(
        "Reopened" if result == DecisionResult.DONE else f"Not reopened: {result.value}",
        show_alert=result != DecisionResult.DONE)
    await _show_refund(callback, session, rid)



@admin_router.message(Command("events"))
async def cmd_events(message: Message, session: AsyncSession):
    items = await list_stuck_events(session)
    if not items:
        await message.answer("No stuck payment events.")
        return

    await message.answer("Stuck payment events:", reply_markup=get_stuck_events(items))


@admin_router.callback_query(F.data.startswith("adm:ev:"))
async def cb_event(callback: CallbackQuery, session: AsyncSession):
    eid = _arg(callback)
    ev = await session.get(PaymentEvent, eid) if eid else None
    if ev is None or not isinstance(callback.message, Message):
        await callback.answer("Not found", show_alert=True)
        return

    await callback.message.edit_text(
        f"<b>Event #{ev.id}</b> {ev.provider.value}\n"
        f"id=<code>{escape(ev.external_id)}</code>\n"
        f"attempts={ev.attempts} processed={'yes' if ev.processed_at else 'no'}\n"
        f"error: {escape(ev.last_error or '-')}", reply_markup=get_retry_event(ev))
    await callback.answer()


@admin_router.callback_query(F.data.startswith("adm:evretry:"))
async def cb_event_retry(callback: CallbackQuery, session: AsyncSession, admin_id: int):
    eid = _arg(callback)
    if eid is None:
        await callback.answer()
        return
    result = await retry_event(session, admin_id, eid)
    await callback.answer(result.value, show_alert=result == RetryResult.FAILED)


@admin_router.message(Command("reopenrefund"))
async def cmd_reopen(message: Message, command: CommandObject, session: AsyncSession, admin_id: int):
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[0].isdigit():
        await message.answer("Usage: /reopenrefund id reason")
        return
    result = await reopen_refund(session, admin_id, int(parts[0]), parts[1])
    await message.answer("Reopened" if result == DecisionResult.DONE else f"Not reopened: {result.value}")



@admin_router.message(Command("health"))
async def cmd_health(message: Message, session: AsyncSession, cache_service: FinancialCacheService,
                     metrics: Metrics, broker_redis: Redis) -> None:
    lines = await collect_health(session=session, cache_redis=cache_service.client,
                                 broker=broker_redis, metrics=metrics, bot=message.bot,
                                 celery_app=celery_app)
    await message.answer(format_health(lines))