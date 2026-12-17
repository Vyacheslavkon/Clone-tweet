from datetime import timedelta
import httpx
import openai
import pytest
from sqlalchemy import update

from core.models.billing import PaymentEvent
from core.models.enums import PlanCode, PaymentProvider
from financial_bot.tasks.ai import process_expense_task
from services.billing.idempotency import claim_once
from services.billing.repositories import store_event, get_active_subscription
from services.billing.run_state import RunState, should_refund
from services.billing.utils import utcnow
from services.exceptions import TruncatedResponseError
from services.scheduled_reports import reconcile_events


async def test_reconcile_applies_stored_unprocessed_event( patch_isolated_session, real_factory, committed_user, committed_plan):
    await committed_plan(PlanCode.PRO, {"voice_limit": 5}, days=30)
    payload = {"invoice_payload": f"plan:pro:user:{committed_user}", "total_amount": 100, "currency": "XTR"}
    await store_event(real_factory, PaymentProvider.TELEGRAM_STARS, "ev-1", payload)
    await store_event(real_factory, PaymentProvider.TELEGRAM_STARS, "ev-1", payload)

    async with real_factory() as s:
        await s.execute(update(PaymentEvent).values(received_at=utcnow() - timedelta(minutes=5)))
        await s.commit()
    assert await reconcile_events() == 1
    assert await reconcile_events() == 0
    async with real_factory() as s:
        assert await get_active_subscription(s, committed_user) is not None


async def test_claim_once_allows_single_refund(test_redis):
    assert await claim_once(test_redis, "refund:t1") is True
    assert await claim_once(test_redis, "refund:t1") is False


@pytest.mark.parametrize("exc,ai,delivered,expected", [
    (FileNotFoundError(), False, False, True),
    (RuntimeError("db"), False, False, True),
    (ValueError("render"), True, False, True),
    (ValueError("late"), True, True, False),
    (TruncatedResponseError("cut"), False, False, False),
])
def test_should_refund_policy(exc, ai, delivered, expected):
    state = RunState(ai_called=ai, delivered=delivered)
    assert should_refund(exc, state) is expected


@pytest.mark.parametrize("celery_eager", [False], indirect=True)
def test_missing_file_refunds_once(mock_proc_receipt, audio_file, celery_eager, mock_refund_run):
    mock_proc_receipt.side_effect = FileNotFoundError("gone")
    process_expense_task.delay(chat_id=1, db_user_id=7, locale="en",
                                   voice_file_path=audio_file, status_message_id=1, currency="USD")
    mock_refund_run.assert_awaited_once()


@pytest.mark.parametrize("celery_eager", [False], indirect=True)
def test_retries_do_not_refund_until_exhausted(mock_proc_receipt, audio_file, celery_eager,
                                               mock_refund_run, mock_notify_user_final_failure):
    mock_proc_receipt.side_effect = openai.APIConnectionError(request=httpx.Request("POST", "https://x"))

    process_expense_task.delay(chat_id=1, db_user_id=7, locale="en",
                                   voice_file_path=audio_file, status_message_id=1, currency="USD")
    assert mock_proc_receipt.call_count == process_expense_task.max_retries + 1
    mock_refund_run.assert_awaited_once()


@pytest.mark.parametrize("celery_eager", [False], indirect=True)
def test_ai_answered_but_not_delivered_refunds(mock_proc_receipt, audio_file, celery_eager, mock_refund_run):
    async def fake(*a, state, **kw):
        state.ai_called = True
        raise ValueError("render failed")
    mock_proc_receipt.side_effect = fake
    process_expense_task.delay(chat_id=1, db_user_id=7, locale="en",
                                   voice_file_path=audio_file, status_message_id=1, currency="USD")
    mock_refund_run.assert_awaited_once()