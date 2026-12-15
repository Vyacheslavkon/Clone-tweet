import asyncio
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from core.models import Plan, Payment
from core.models.enums import PaymentProvider, PlanCode, SubscriptionStatus
from services.billing.repositories import apply_payment, get_active_subscription, apply_refund


async def _pay(session, user_id, plan, ext):
    return await apply_payment(session, provider=PaymentProvider.TELEGRAM_STARS, external_id=ext,
                               user_id=user_id, plan=plan, amount=Decimal(100), currency="XTR", raw={})


async def test_apply_payment_returns_false_on_repeat(test_session, test_user, pro_plan):
    assert await _pay(test_session, test_user.id, pro_plan, "c1") is True
    assert await _pay(test_session, test_user.id, pro_plan, "c1") is False


async def test_renewal_extends_from_current_expiry(test_session, test_user, pro_plan):
    await _pay(test_session, test_user.id, pro_plan, "c1")
    first = (await get_active_subscription(test_session, test_user.id)).expires_at
    await _pay(test_session, test_user.id, pro_plan, "c2")
    second = (await get_active_subscription(test_session, test_user.id)).expires_at
    assert second == first + timedelta(days=pro_plan.duration_days)


async def test_paid_plan_replaces_active_trial(test_session, test_user, pro_plan, make_sub):
    trial = await make_sub(test_user.id, code=PlanCode.TRIAL, features={"voice_limit": 3})
    await _pay(test_session, test_user.id, pro_plan, "c1")
    await test_session.refresh(trial)
    #assert (await get_active_subscription(test_session, test_user.id)).plan.code == PlanCode.PRO
    sub = await get_active_subscription(test_session, test_user.id)
    assert sub is not None
    assert trial.status == SubscriptionStatus.CANCELED
    assert sub.plan.code == PlanCode.PRO


async def test_refund_closes_subscription(test_session, test_user, pro_plan):
    await _pay(test_session, test_user.id, pro_plan, "c1")
    assert await apply_refund(test_session, PaymentProvider.TELEGRAM_STARS, "c1") is True
    assert await get_active_subscription(test_session, test_user.id) is None
    assert await apply_refund(test_session, PaymentProvider.TELEGRAM_STARS, "c1") is False


async def test_parallel_same_payment_applies_once(real_factory, committed_user, committed_plan):
    plan_id = await committed_plan(PlanCode.PRO, {"voice_limit": 5}, days=30)

    async def pay():
        async with real_factory() as session:
            plan = await session.get(Plan, plan_id)
            ok = await _pay(session, committed_user, plan, "race-1")
            await session.commit()
            return ok

    results = await asyncio.gather(*[pay() for _ in range(6)])
    assert results.count(True) == 1
    async with real_factory() as s:
        assert len((await s.execute(select(Payment).where(Payment.user_id == committed_user))).scalars().all()) == 1