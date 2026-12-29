import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, func

from core.models import Plan, Payment, AdminAudit
from core.models.billing import RefundRequest
from core.models.enums import PaymentProvider, PlanCode, SubscriptionStatus, PaymentStatus, RefundStatus
from services.billing.repositories import apply_payment, get_active_subscription, apply_refund, refund_eligibility, \
    consume_quota, create_refund_request, latest_refundable_payment, approve_refund, reject_refund
from services.billing.utils import utcnow, REFUND_WINDOW_DAYS, CreateResult, DecisionResult, RefundGatewayError, \
    PROCESSING_TIMEOUT
from tests.test_bot.test_billing.conftest import status
from tests.test_bot.conftest import request

ADMIN = 777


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


async def test_eligible_fresh_payment(test_session, paid):
    assert (await refund_eligibility(test_session, paid)).ok


async def test_window_expired(test_session, paid):
    late = utcnow() + timedelta(days=REFUND_WINDOW_DAYS + 1)
    assert (await refund_eligibility(test_session, paid, late)).reason == "window_expired"



async def test_too_much_used(test_session, test_user, paid):
    for _ in range(6):                           # 6 из 27 aggregate limits > 10%
        await consume_quota(test_session, test_user.id, "voice")
    assert (await refund_eligibility(test_session, paid)).reason == "too_much_used"



async def test_other_provider_not_supported(test_session, test_user, pro_plan):
    await apply_payment(test_session, provider=PaymentProvider.STRIPE, external_id="s1",
                        user_id=test_user.id, plan=pro_plan, amount=Decimal(5), currency="USD", raw={})
    p = await test_session.scalar(select(Payment).where(Payment.external_payment_id == "s1"))
    assert (await refund_eligibility(test_session, p)).reason == "unsupported_provider"


async def test_create_request_once(test_session, test_user, paid):
    first = await create_refund_request(test_session, test_user.id, paid.id, "x" * 900)
    assert first.result == CreateResult.CREATED and len(first.request.user_comment) == 500
    second = await create_refund_request(test_session, test_user.id, paid.id)
    assert second.result == CreateResult.ALREADY_REQUESTED


async def test_cannot_request_foreign_payment(test_session, test_user, paid):
    out = await create_refund_request(test_session, test_user.id + 999, paid.id)
    assert out.result == CreateResult.PAYMENT_NOT_FOUND


async def test_not_eligible_creates_nothing(test_session, test_user, paid):
    out = await create_refund_request(test_session, test_user.id, paid.id,
                                      now=utcnow() + timedelta(days=10))
    assert out.result == CreateResult.NOT_ELIGIBLE and out.reason == "window_expired"
    assert await test_session.scalar(select(func.count()).select_from(RefundRequest)) == 0


async def test_latest_refundable_skips_requested(test_session, test_user, paid):
    assert (await latest_refundable_payment(test_session, test_user.id)).id == paid.id
    await create_refund_request(test_session, test_user.id, paid.id)
    assert await latest_refundable_payment(test_session, test_user.id) is None



async def test_approve_happy_path(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.DONE

    gateway.assert_awaited_once_with(test_user.tg_id, "charge-1")
    assert await status(test_session, rid) == RefundStatus.APPROVED
    await test_session.refresh(paid)
    assert paid.status == PaymentStatus.REFUNDED
    assert await get_active_subscription(test_session, test_user.id) is None
    actions = list((await test_session.scalars(select(AdminAudit.action).order_by(AdminAudit.id))).all())
    assert actions == ["refund_start", "refund_approved"]


async def test_gateway_failure_keeps_everything_and_allows_retry(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    gateway.side_effect = RefundGatewayError("boom")
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.GATEWAY_FAILED
    assert await status(test_session, rid) == RefundStatus.PENDING
    await test_session.refresh(paid)
    assert paid.status == PaymentStatus.SUCCEEDED
    assert await get_active_subscription(test_session, test_user.id) is not None

    gateway.side_effect = None
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.DONE


async def test_already_refunded_by_provider_is_success(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    gateway.side_effect = RefundGatewayError("CHARGE_ALREADY_REFUNDED", already_refunded=True)
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.DONE
    await test_session.refresh(paid)
    assert paid.status == PaymentStatus.REFUNDED


async def test_double_approve_calls_gateway_once(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    await approve_refund(test_session, ADMIN, rid, gateway)
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.WRONG_STATE
    gateway.assert_awaited_once()


async def test_recent_processing_is_busy_old_one_resumes(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    req = await test_session.get(RefundRequest, rid)
    req.status, req.decided_at = RefundStatus.PROCESSING, utcnow()
    await test_session.commit()
    #await test_session.flush()
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.BUSY
    gateway.assert_not_awaited()

    later = utcnow() + PROCESSING_TIMEOUT + timedelta(seconds=1)
    assert await approve_refund(test_session, ADMIN, rid, gateway, now=later) == DecisionResult.DONE


async def test_crash_after_gateway_is_recoverable(test_session, test_user, paid, gateway, monkeypatch):
    """Telegram issued a refund, but the database crashed at step 3: a retry completes the process without resulting in a double refund."""
    rid = await request(test_session, test_user, paid)

    async def boom(*a, **kw):
        raise RuntimeError("db down")
    monkeypatch.setattr("services.billing.repositories.apply_refund", boom)
    with pytest.raises(RuntimeError):
        await approve_refund(test_session, ADMIN, rid, gateway)
    assert await status(test_session, rid) == RefundStatus.PROCESSING

    monkeypatch.undo()
    gateway.side_effect = RefundGatewayError("CHARGE_ALREADY_REFUNDED", already_refunded=True)
    later = utcnow() + PROCESSING_TIMEOUT + timedelta(seconds=1)
    assert await approve_refund(test_session, ADMIN, rid, gateway, now=later) == DecisionResult.DONE
    await test_session.refresh(paid)
    assert paid.status == PaymentStatus.REFUNDED


async def test_reject_blocks_later_approve(test_session, test_user, paid, gateway):
    rid = await request(test_session, test_user, paid)
    assert await reject_refund(test_session, ADMIN, rid, "no") == DecisionResult.DONE
    assert await approve_refund(test_session, ADMIN, rid, gateway) == DecisionResult.WRONG_STATE
    gateway.assert_not_awaited()
    await test_session.refresh(paid)
    assert paid.status == PaymentStatus.SUCCEEDED





