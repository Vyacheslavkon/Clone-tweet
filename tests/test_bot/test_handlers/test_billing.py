import pytest
from sqlalchemy import select

from core.models import Payment
from core.models.enums import PlanCode, PaymentStatus
from services.billing.repositories import get_active_subscription
from tests.test_bot.conftest import pre_checkout_answer


async def test_pre_checkout_ok(test_dp, mock_bot, create_payment_updates, test_user, pro_plan):
    pre, _paid = create_payment_updates
    await test_dp.feed_update(mock_bot,  pre(f"plan:pro:user:{test_user.id}", test_user.tg_id, 1))
    assert pre_checkout_answer(mock_bot).ok is True



@pytest.mark.parametrize("amount,currency,who", [(99, "XTR", "owner"), (100, "USD", "owner"), (100, "XTR", "other")])
async def test_pre_checkout_rejects_invalid(test_dp, mock_bot, create_payment_updates, test_user, pro_plan, amount, currency, who):
    pre, _paid = create_payment_updates
    uid = test_user.tg_id if who == "owner" else test_user.tg_id + 1
    await test_dp.feed_update(mock_bot, pre(f"plan:pro:user:{test_user.id}", uid, 1, amount, currency))
    assert pre_checkout_answer(mock_bot).ok is False


async def test_pre_checkout_garbage_payload_rejected(test_dp, mock_bot, create_payment_updates, test_user):
    pre, _paid = create_payment_updates
    await test_dp.feed_update(mock_bot, pre("garbage", test_user.tg_id, 1))
    assert pre_checkout_answer(mock_bot).ok is False


async def test_successful_payment_activates_subscription(test_dp, mock_bot, create_payment_updates, test_session, shared_session_maker, test_user, pro_plan):
    _pre, paid = create_payment_updates
    await test_dp.feed_update(mock_bot, paid(f"plan:pro:user:{test_user.id}", test_user.tg_id, 1, "charge-1"))

    sub = await get_active_subscription(test_session, test_user.id)
    assert sub is not None and sub.plan.code == PlanCode.PRO
    payments = (await test_session.execute(select(Payment))).scalars().all()
    assert len(payments) == 1 and payments[0].status == PaymentStatus.SUCCEEDED


async def test_duplicate_successful_payment_is_idempotent(test_dp, mock_bot, create_payment_updates, test_session, test_user, pro_plan):
    _pre, paid = create_payment_updates
    payload = f"plan:pro:user:{test_user.id}"
    await test_dp.feed_update(mock_bot, paid(payload, test_user.tg_id, 1, "charge-1"))
    first = (await get_active_subscription(test_session, test_user.id)).expires_at
    await test_dp.feed_update(mock_bot, paid(payload, test_user.tg_id, 2, "charge-1"))

    assert (await get_active_subscription(test_session, test_user.id)).expires_at == first
    assert len((await test_session.execute(select(Payment))).scalars().all()) == 1