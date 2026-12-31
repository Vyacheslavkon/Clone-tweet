import asyncio
from datetime import timedelta

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from core.db_worker import get_isolated_session
from core.models.billing import PaymentEvent
from core.config import MAX_EVENT_ATTEMPTS

from financial_bot.handlers.utils import (
    formatters,
    get_month_boundaries,
    get_month_name,
    get_week_boundaries,
)
from financial_bot.highload_bot import get_shared_bot
from financial_bot.repositories import (
    blocked_users_bulk,
    get_all_users,
    get_plans_for_all_active_users,
    get_reports_for_all_active_users,
)
from services.billing.repositories import process_event
from services.billing.utils import utcnow
from services.utils_pipelines import get_translator
from core.config import ADMIN_ID


async def send_weekly_stats() -> None:
    session = get_isolated_session()
    try:
        start_day, end_day = get_week_boundaries()
        all_users = await get_all_users(session)
        reports_by_user = await get_reports_for_all_active_users(
            session, start_day, end_day
        )
    finally:
        await session.close()

    bot = get_shared_bot()
    users_to_block: list[int] = []

    for user in all_users:
        _ = get_translator(user.language_code or "en")
        data_week = reports_by_user.get(user.id, [])
        text = formatters(data_week, _("week"), period_key="week", translator=_)

        try:
            await bot.send_message(chat_id=user.tg_id, text=text, parse_mode="HTML")

        except TelegramRetryAfter as retry_err:
            await asyncio.sleep(retry_err.retry_after)

            try:
                await bot.send_message(chat_id=user.tg_id, text=text, parse_mode="HTML")

            except TelegramAPIError as e:
                logger.error(
                    "Retry failed for user_id={user_id}: {error}",
                    user_id=user.tg_id,
                    error=e,
                )

        except TelegramForbiddenError:
            logger.warning(
                "User {user_id} blocked the bot. Scheduling removal.",
                user_id=user.tg_id,
            )
            users_to_block.append(user.tg_id)

        except TelegramAPIError as e:
            logger.error(
                "Failed to send report to user_id={user_id}: {error}",
                user_id=user.tg_id,
                error=e,
            )

        await asyncio.sleep(0.05)

    if users_to_block:
        block_session = get_isolated_session()
        try:
            await blocked_users_bulk(block_session, users_to_block)
            await block_session.commit()
            logger.info(
                "Successfully disabled {count} blocked users in batch.",
                count=len(users_to_block),
            )
        except SQLAlchemyError as e:
            await block_session.rollback()
            logger.error("Failed to execute bulk block update: {error}", error=e)
        finally:
            await block_session.close()


async def send_monthly_stats() -> None:
    session = get_isolated_session()
    try:
        start_day, end_day, _month_num = get_month_boundaries()
        all_users = await get_all_users(session)
        reports_by_user = await get_reports_for_all_active_users(
            session, start_day, end_day
        )
        plans_by_user = await get_plans_for_all_active_users(session)
    finally:
        await session.close()

    bot = get_shared_bot()
    users_to_block: list[int] = []

    for user in all_users:
        _ = get_translator(user.language_code or "en")
        data_month = reports_by_user.get(user.id, [])
        planned_data = plans_by_user.get(user.id)
        period = get_month_name(_month_num, translator=_)
        text = formatters(
            data_month,
            period,
            period_key="month",
            plan=planned_data,
            translator=_,
        )

        try:
            await bot.send_message(chat_id=user.tg_id, text=text, parse_mode="HTML")

        except TelegramRetryAfter as retry_err:
            await asyncio.sleep(retry_err.retry_after)
            try:
                await bot.send_message(chat_id=user.tg_id, text=text, parse_mode="HTML")
            except TelegramAPIError as e:
                logger.error(
                    "Retry failed for user_id={user_id}: {error}",
                    user_id=user.tg_id,
                    error=e,
                )

        except TelegramForbiddenError:
            logger.warning(
                "User {user_id} blocked the bot. Scheduling removal.",
                user_id=user.tg_id,
            )
            users_to_block.append(user.tg_id)

        except TelegramAPIError as e:
            logger.error(
                "Failed to send report to user_id={user_id}: {error}",
                user_id=user.tg_id,
                error=e,
            )

        await asyncio.sleep(0.05)

    if users_to_block:
        block_session = get_isolated_session()
        try:
            await blocked_users_bulk(block_session, users_to_block)
            await block_session.commit()
            logger.info(
                "Successfully disabled {count} blocked users in batch.",
                count=len(users_to_block),
            )
        except SQLAlchemyError as e:
            await block_session.rollback()
            logger.error("Failed to execute bulk block update: {error}", error=e)
        finally:
            await block_session.close()


async def reconcile_events(limit: int = 20) -> None:
    done = 0
    async with get_isolated_session() as s:
        events = (await s.execute(
            select(PaymentEvent)
            .where(PaymentEvent.processed_at.is_(None),
                   PaymentEvent.received_at < utcnow() - timedelta(minutes=2),
                   PaymentEvent.attempts < MAX_EVENT_ATTEMPTS)
            .with_for_update(skip_locked=True).limit(limit)
        )).scalars().all()
        for ev in events:
            ev.attempts += 1
            try:
                async with s.begin_nested():
                    await process_event(s, ev)
                done += 1
                #await metrics.incr("payment", outcome="applied") # new Metrics
            except Exception as exc:  # noqa: PIE786 - фиксируем причину, продолжаем остальные
                ev.last_error = str(exc)[:500]
                logger.error("Payment event {id} failed: {e}", id=ev.id, e=exc)
        await s.commit()

    return done


async def alert_stuck_events( ) -> None:
    async with get_isolated_session() as s:
        stuck = (await s.execute(
            select(PaymentEvent).where(
                PaymentEvent.processed_at.is_(None),
                PaymentEvent.attempts >= 10,
                PaymentEvent.alerted_at.is_(None),     # новая колонка: не слать повторно
            )
        )).scalars().all()
        for ev in stuck:
            try:
                await get_shared_bot().send_message(
                    ADMIN_ID,
                    f"⚠️ Payment needs manual action\n"
                    f"provider={ev.provider.value} id={ev.external_id}\n"
                    f"error={ev.last_error}",
                )
                ev.alerted_at = utcnow()
            except TelegramAPIError as e:
                logger.error("Alert send failed for event {id}: {e}", id=ev.id, e=e)
        await s.commit()
        return len(stuck)
