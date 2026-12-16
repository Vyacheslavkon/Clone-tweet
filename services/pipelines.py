import os
import uuid
from typing import Dict, Type

import openai
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
)
from loguru import logger
from pydantic import BaseModel
from redis import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db_worker import get_isolated_session
from financial_bot.highload_bot import get_shared_bot
from financial_bot.keyboards.inline import get_delete_keyboard, get_detailed_report
from financial_bot.repositories import (
    get_user_by_id,
    get_user_financial_summary,
    save_receipt_to_db,
)
from services.analysis_cache import get_worker_cache_service
from services.billing.repositories import refund_unused_quota
from services.billing.run_state import RunState, refund_run
from services.client import ai_service
from services.exceptions import TruncatedResponseError
from services.schemas import (
    MonthlyAnalysisResponse,
    ReceiptListAnalysisSchema,
    WeeklyAnalysisResponse,
)
from services.utils_pipelines import (
    _reply,
    get_translator,
    merge_transactions_by_category,
    render_analysis_report,
    render_receipt_report,
)


async def process_analysis_financial(
    tg_id: int,
    chat_id: int,
    days: int,
    metric: str,
    user_id: int,
    task_id: str | int,
    state: RunState | None = None # test
) -> None:
    bot = get_shared_bot()
    session = get_isolated_session()
    state = state or RunState() # test

    try:
        user = await get_user_by_id(session, tg_id)
        if not user or user.id is None:
            logger.error("User tg_id={tg_id} not found", tg_id=tg_id)
            return
        locale = user.language_code or "en"
        data = await get_user_financial_summary(session, user.id, days, user)
    finally:
        await session.close()

    _ = get_translator(locale)

    if not data:

        msg_text = _(
            "You don't have enough transactions for analysis yet. We need more data! 🧾"
        )
        await bot.send_message(
            chat_id=chat_id, text=msg_text, parse_mode=ParseMode.HTML
        )
        #await refund_unused_quota(user_id, metric, task_id)
        await refund_run(state) # test
        return

    min_items_required = 5 if days == 7 else 12

    actual_items_count = len(data.get("top_items", []))

    if actual_items_count < min_items_required:

        msg_text = _(
            "🧾 *Not enough data for deep analysis!* \n"
            "You have too few expenses logged for this period. "
            "Keep logging your expenditures via voice, and I will prepare a smart audit soon! 🤖"
        )

        await bot.send_message(
            chat_id=chat_id, text=msg_text, parse_mode=ParseMode.HTML
        )
        #await refund_unused_quota(user_id, metric, task_id)
        await refund_run(state)  # test
        return

    actual_days = data["days_period"]

    response_schema: Type[BaseModel] = (
        WeeklyAnalysisResponse if days == 7 else MonthlyAnalysisResponse
    )
    analysis_result = None

    try:
        cache_service = get_worker_cache_service()
        analysis_result = await cache_service.get_cached_analysis(
            user.id, days, response_schema
        )

    except (RedisError, ValueError) as cache_err:
        logger.error("Failed to read analysis cache: {error}", error=cache_err)

    if analysis_result:
        logger.info(
            "🚀 [CACHE HIT] OpenAI report successfully retrieved from cache for user. {user_id}",
            user_id=user.id,
        )
        await refund_unused_quota(user_id, metric, task_id)
    else:
        logger.info(
            "⏳ [CACHE MISS] There is no cache. We are sending a heavy request to OpenAI for the user. {user_id}",
            user_id=user.id,
        )


        try:
            analysis_result = await ai_service.analysis_financial(
                summary_data=data,
                response_schema=response_schema,
                days=days,
                actual_days=actual_days,
                locale=locale,
            )
            state.ai_called = True

        except TruncatedResponseError:
            logger.warning("Analysis truncated for user_id={uid}", uid=user.id)
            await bot.send_message(
                chat_id=chat_id,
                text=_("❌ Too much data to analyze at once. Please try again later."),
            )
            state.delivered = True
            return

        try:
            cache_service = get_worker_cache_service()
            await cache_service.set_analysis_cache(user.id, days, analysis_result)
        except (RedisError, ValueError) as cache_err:
            logger.error("Failed to write analysis cache: {error}", error=cache_err)

    try:
        msg_text = render_analysis_report(data, analysis_result, days, _)
        await bot.send_message(
            chat_id=chat_id, text=msg_text, reply_markup=get_detailed_report(days, _)
        )
    except TelegramForbiddenError:
        logger.info("User blocked the bot or deleted chat, {chat_id}", chat_id=chat_id)

    except TelegramBadRequest as bad_request:
        logger.error(
            "Bad request sending analytics to chat_id {chat_id}: {bad_request}",
            chat_id=chat_id,
            bad_request=bad_request,
        )
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=_(
                    "❌ We prepared your analysis, but couldn't display it properly. Please try again."
                ),
            )
        except TelegramAPIError:
            pass

    except TelegramAPIError as tg_err:
        logger.error(
            "Telegram API error sending analytics to chat_id {chat_id}: {tg_err}",
            chat_id=chat_id,
            tg_err=tg_err,
        )
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=_(
                    "❌ We couldn't deliver your analysis right now. Please try again later."
                ),
            )
        except TelegramAPIError as notify_err:
            logger.warning(
                "Fallback notification failed for chat_id={chat_id}: {err}",
                chat_id=chat_id,
                err=notify_err,
            )

    except Exception:
        logger.exception(
            "Critical error rendering/sending AI analytics for chat_id {chat_id}",
            chat_id=chat_id,
        )

        try:
            await bot.send_message(
                chat_id=chat_id,
                text=_("❌ <b>An error occurred.</b>\nPlease try again later."),
            )
        except TelegramAPIError:
            pass
        raise


async def async_process_receipt(
    chat_id: int,
    db_user_id: int,
    locale: str,
    voice_file_path: str,
    currency: str,
    status_message_id: int | None = None,
    state: RunState | None = None # test
) -> Dict[str, str]:

    _ = get_translator(locale)
    bot = get_shared_bot()
    session: AsyncSession | None = None
    state = state or RunState()

    try:

        if voice_file_path is None or not os.path.exists(voice_file_path):
            raise FileNotFoundError("Audio file missing: {}".format(voice_file_path))

        with open(voice_file_path, "rb") as f:
            voice_bytes = f.read()

        analysis_result = await ai_service.process_voice_message(
            voice_bytes=voice_bytes,
            response_schema=ReceiptListAnalysisSchema,
            locale=locale,
        )
        state.ai_called = True # test

        if not analysis_result.is_shopping_related:
            joke_text = analysis_result.error_message or _(
                "Unable to recognize the purchase amount."
            )

            await _reply(bot, chat_id, status_message_id, f"❌ {joke_text}")

            return {"status": "cancelled", "message": joke_text}

        analysis_result.transactions = [
            t for t in analysis_result.transactions if t.amount > 0
        ]

        if not analysis_result.transactions:
            await _reply(
                bot, chat_id, status_message_id, _("❌ No transactions found to save.")
            )
            state.delivered = True
            return {"status": "cancelled", "message": "Empty transactions list"}

        final_analysis_result = merge_transactions_by_category(analysis_result)
        message_batch_id = str(uuid.uuid4())

        session = get_isolated_session()

        await save_receipt_to_db(
            session=session,
            user_id=db_user_id,
            analysis_result=final_analysis_result,
            raw_text=analysis_result.model_dump_json(),
            batch_id=message_batch_id,
        )

        await session.commit()

        try:
            cache_service = get_worker_cache_service()
            await cache_service.invalidate_user_cache(user_id=db_user_id)
        except (RedisError, ValueError) as cache_err:
            logger.error("Failed to invalidate cache: {error}", error=cache_err)

        msg_text, localized_button_label = render_receipt_report(
            analysis_result, _, currency
        )

        await _reply(
            bot,
            chat_id,
            status_message_id,
            msg_text,
            reply_markup=get_delete_keyboard(
                batch_id=message_batch_id, button_text=localized_button_label
            ),
        )
        return {"status": "success", "batch_id": message_batch_id}

    except openai.OpenAIError:
        logger.warning("OpenAI API network failure. Retrying the task in Celery.")

        raise

    except TruncatedResponseError:
        logger.warning(
            "AI response truncated for user_id={user_id}, chat_id={chat_id}",
            user_id=db_user_id,
            chat_id=chat_id,
        )
        try:
            await _reply(
                bot,
                chat_id,
                status_message_id,
                _(
                    "❌ Too many transactions in one message. Please split it into 2-3 shorter voice messages."
                ),
            )
            state.delivered = True # test
        except TelegramAPIError:
            pass

        return {"status": "cancelled", "message": "AI response truncated"}

    except Exception:
        logger.exception(
            "Error processing check for user {user_id}", user_id=db_user_id
        )
        if session:
            await session.rollback()

        try:
            await _reply(
                bot,
                chat_id,
                status_message_id,
                _(
                    "❌ Unfortunately, we couldn't recognize your receipt. Please try again."
                ),
            )
            state.delivered = True # test
        except TelegramAPIError:
            pass

        raise

    finally:
        if session:
            await session.close()


async def notify_user_final_failure(
    chat_id: int, status_message_id: int, locale: str, db_user_id: int
) -> None:

    _ = get_translator(locale)
    bot = get_shared_bot()

    text = _(
        "❌ We couldn't process your receipt after several attempts. Please try again later."
    )

    try:
        if status_message_id:
            await bot.edit_message_text(
                chat_id=chat_id, message_id=status_message_id, text=text
            )
        else:
            await bot.send_message(chat_id=chat_id, text=text)
    except TelegramAPIError as e:
        logger.error(
            "Failed to notify user {user_id} about final failure: {error}",
            user_id=db_user_id,
            error=e,
        )


async def notify_user_analysis_final_failure(
    chat_id: int, tg_id: int, locale: str
) -> None:
    bot = get_shared_bot()
    _ = get_translator(locale)
    try:
        await bot.send_message(
            chat_id=chat_id,
            text="❌ We couldn't generate your financial analysis after several attempts. Please try again later.",
        )
    except TelegramAPIError as e:
        logger.error(
            "Failed to notify user {user_id} about analysis final failure: {error}",
            user_id=tg_id,
            error=e,
        )
