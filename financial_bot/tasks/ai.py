import os
from typing import Any, Dict

import openai
from dotenv import load_dotenv
from loguru import logger

from services.billing.run_state import RunState, should_refund, refund_run
from services.celery_app import app
from services.pipelines import (
    async_process_receipt,
    notify_user_analysis_final_failure,
    notify_user_final_failure,
    process_analysis_financial,
)
from services.worker_loop import run_in_worker_loop
from services.billing.repositories import refund_unused_quota

load_dotenv()

celery_app = app


@celery_app.task(name="financial_bot.ai.process_expense_task", bind=True, max_retries=3)
def process_expense_task(
    self: Any,
    chat_id: int,
    db_user_id: int,
    locale: str,
    voice_file_path: str,
    currency: str,
    status_message_id: int,
    metric: str = "voice"
) -> Dict[str, str] | None:

    state = RunState(user_id=db_user_id, metric=metric, task_id=self.request.id) # test
    should_cleanup = True

    task_id = self.request.id
    try:
        result = run_in_worker_loop(
            async_process_receipt(
                chat_id,
                db_user_id,
                locale,
                voice_file_path,
                currency,
                status_message_id,
                state=state # test
            )
        )

        logger.info(
            "Successfully finished process_expense_task for user_id={user_id}",
            user_id=db_user_id,
        )
        return result

    except openai.OpenAIError as exc:

        current_retry = self.request.retries + 1

        if self.request.retries < self.max_retries:
            should_cleanup = False
            logger.warning(
                "OpenAI API failure. Retry attempt {retry}/{max}. Error: {error_msg}",
                retry=current_retry,
                max=self.max_retries,
                error_msg=str(exc),
            )

            countdown = 2**self.request.retries
            raise self.retry(exc=exc, countdown=countdown)

        logger.error(
            "Max retries exceeded for user_id={user_id}, chat_id={chat_id}. Giving up.",
            user_id=db_user_id,
            chat_id=chat_id,
        )
        run_in_worker_loop(
            notify_user_final_failure(chat_id, status_message_id, locale, db_user_id)
        )
        #run_in_worker_loop(refund_unused_quota(db_user_id, "voice", task_id))
        run_in_worker_loop(refund_run(state)) # test
        raise

    except Exception as exc:
        if should_refund(exc, state):
            run_in_worker_loop(refund_run(state))

        logger.exception(
            "Critical unhandled error in the task for user_id={user_id}",
            user_id=db_user_id,
        )
        raise

    finally:
        if should_cleanup and voice_file_path is not None:
            try:
                if os.path.exists(voice_file_path):
                    os.remove(voice_file_path)
            except OSError as cleanup_err:
                logger.warning(
                    "Failed to remove temp audio file {path}: {error}",
                    path=voice_file_path,
                    error=cleanup_err,
                )


@celery_app.task(
    name="financial_bot.ai.process_analysis_expense_task", bind=True, max_retries=3
)

def process_analysis_expense_task(
    self, tg_id: int, chat_id: int, days: int, locale: str, metric: str, user_id: int
) -> Dict[str, str] | None:
    task_id = self.request.id
    state = RunState(user_id=user_id, metric=metric, task_id=self.request.id)
    try:
        result = run_in_worker_loop(process_analysis_financial(tg_id, chat_id, days, metric, user_id, task_id))

        logger.info(
            "Successfully finished process_expense_analysis_task for user_id={user_id}",
            user_id=tg_id,
        )
        return result

    except openai.OpenAIError as exc:
        if self.request.retries < self.max_retries:
            current_retry = self.request.retries + 1
            logger.warning(
                "OpenAI API failure. Retry attempt {retry}/{max}. Error: {error_msg}",
                retry=current_retry,
                max=self.max_retries,
                error_msg=str(exc),
            )
            countdown = 2**self.request.retries
            raise self.retry(exc=exc, countdown=countdown)

        logger.error(
            "Max retries exceeded for user_id={user_id}, chat_id={chat_id}. Giving up.",
            user_id=tg_id,
            chat_id=chat_id,
        )
        run_in_worker_loop(notify_user_analysis_final_failure(chat_id, tg_id, locale))
        #run_in_worker_loop(refund_unused_quota(user_id, metric, task_id))
        run_in_worker_loop(refund_run(state))
        raise

    except Exception as exc:

        if should_refund(exc, state):
            run_in_worker_loop(refund_run(state))
        logger.exception(
            "Critical unhandled error in the task for user_id={user_id}", user_id=tg_id
        )
        raise
