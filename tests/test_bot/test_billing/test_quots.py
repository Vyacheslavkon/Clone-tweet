from datetime import timedelta

from sqlalchemy import update

from core.models.billing import PaymentEvent
from core.models.enums import PlanCode, PaymentProvider
from services.billing.idempotency import claim_once
from services.billing.repositories import store_event, get_active_subscription
from services.billing.utils import utcnow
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